"""apiserver 内置前端发布任务，仅正式实例运行。"""
import asyncio
import logging
import os
from pathlib import Path
import re
import shutil
import tarfile
import tempfile

import httpx

from .deploy_stop import ACTIVE_JOBS, DeployCancelled, is_helper_container_running, kill_node2_process_tree
from .site_verify import verify
from .task_scheduler import transaction

SITES = {'adminpage':('AdminPage','admin',80), 'hman':('hman','hman',8125), 'destiny':('destiny','nas',8080), 'apiserver':('apiservices','main',8110)}


def query(sql,args=()):
    """提交单次部署状态更新。"""
    with transaction() as cur:
        cur.execute(sql,args)


def claim():
    """按入队顺序原子领取项目，并在事务提交前登记到内存停止控制器。"""
    claimed = None
    try:
        with transaction() as cur:
            cur.execute("SELECT id,project FROM frontend_deploy_jobs WHERE state='queued' ORDER BY id LIMIT 1 FOR UPDATE")
            row = cur.fetchone()
            if row:
                cur.execute("UPDATE frontend_deploy_jobs SET state='running' WHERE id=%s", (row['id'],))
                claimed = row
                ACTIVE_JOBS.register_job(row['id'], row['project'])
            return row
    except Exception:
        if claimed is not None:
            ACTIVE_JOBS.unregister_job(claimed['id'])
        raise


async def log_line(job,line):
    """保存可供 SSE 回放的构建日志。"""
    await asyncio.to_thread(query,'INSERT INTO frontend_deploy_logs(job_id,line) VALUES(%s,%s)',(job,line[:4000]))


def source(project,work,job_id=None):
    """用 110 的 GitHub SSH 身份在一次性取源容器拉取固定分支，支持随时响应停止并强删取源容器。"""
    repo,branch,_=SITES[project]
    if work.parent != Path('/builds') or not re.fullmatch(r'\.deploy-[a-zA-Z0-9_-]+',work.name):
        raise ValueError('无效的取源工作目录')
    ACTIVE_JOBS.check_cancelled(job_id)
    script = ('git init -q /tmp/repo && cd /tmp/repo && '
              'git fetch --quiet --depth=1 "$1" "refs/heads/$2" && '
              'git archive --prefix=source/ --format=tar.gz -o /output/source.tgz FETCH_HEAD && '
              'git rev-parse FETCH_HEAD > /output/revision')
    config = {
        'Image':'node:18',
        'Entrypoint':['timeout','-k','5','120','sh','-ec'],
        'Cmd':[script,'git-source',f'git@github.com:gaara-xu/{repo}.git',branch],
        'Env':['GIT_TERMINAL_PROMPT=0','GIT_SSH_COMMAND=ssh -F /dev/null -i /identity -o BatchMode=yes -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile=/known_hosts -o ConnectTimeout=15 -o ServerAliveInterval=15 -o ServerAliveCountMax=3'],
        'HostConfig':{'NetworkMode':'host','ReadonlyRootfs':True,'Tmpfs':{'/tmp':'rw,nosuid,nodev'},
                      'Binds':['/root/.ssh/id_rsa:/identity:ro','/root/.ssh/known_hosts:/known_hosts:ro',
                               f'/gaara/Code/staticPage/{work.name}:/output:rw'],
                      'LogConfig':{'Type':'json-file','Config':{'max-size':'19m','max-file':'1'}}}}
    transport=httpx.HTTPTransport(uds='/var/run/docker.sock')
    last_code=1
    with httpx.Client(transport=transport,base_url='http://docker',trust_env=False,timeout=150) as docker:
        for attempt in range(1,4):
            ACTIVE_JOBS.check_cancelled(job_id)
            created=docker.post('/containers/create',json=config)
            created.raise_for_status()
            cid=created.json()['Id']
            path='/containers/'+cid
            try:
                ACTIVE_JOBS.add_container(job_id,cid)
                try:
                    docker.post(path+'/start').raise_for_status()
                    waited=docker.post(path+'/wait')
                    waited.raise_for_status()
                except httpx.HTTPError:
                    ACTIVE_JOBS.check_cancelled(job_id)
                    raise
                last_code=waited.json()['StatusCode']
                if last_code==0:
                    break
                ACTIVE_JOBS.check_cancelled(job_id)
            finally:
                ACTIVE_JOBS.remove_container(job_id,cid)
                removed=docker.delete(path,params={'force':'1','v':'1'})
                if removed.status_code != 404:
                    removed.raise_for_status()
            if attempt==3:
                raise RuntimeError('SSH 获取 '+repo+'/'+branch+' 失败')
    ACTIVE_JOBS.check_cancelled(job_id)
    revision=(work/'revision').read_text().strip()
    if not re.fullmatch('[0-9a-f]{40}',revision):
        raise ValueError('无效提交号')
    archive=work/'source.tgz'
    dest=work/'src'
    dest.mkdir()
    with tarfile.open(archive) as bundle:
        for item in bundle:
            ACTIVE_JOBS.check_cancelled(job_id)
            parts=Path(item.name).parts
            if not parts or '..' in parts or Path(item.name).is_absolute():
                raise ValueError('归档路径异常')
            if item.isdir() or item.issym() or item.islnk():
                continue
            if not item.isfile() or len(parts)<2:
                raise ValueError('仅支持普通源码文件')
            path=dest.joinpath(*parts[1:])
            path.parent.mkdir(parents=True,exist_ok=True)
            with bundle.extractfile(item) as inp,path.open('wb') as out:
                shutil.copyfileobj(inp,out)
            path.chmod(item.mode & 0o755)
    return revision


def own_build(work):
    """仅将临时构建目录交给非特权构建用户。"""
    for path in [work,*work.rglob('*')]:
        os.chown(path,65534,65534)


async def npm(work,job,args):
    """在已有 node2 中执行固定构建命令，持续读取共享目录日志并支持精准终止进程树。"""
    if args not in (['ci'], ['install'], ['run','build']):
        raise ValueError('不支持的构建命令')
    ACTIVE_JOBS.check_cancelled(job)
    folder='/app/'+work.name
    pid_file=work/'npm.pid'
    pid_file.unlink(missing_ok=True)
    container_pid_file=folder+'/npm.pid'
    output=work/'npm.log'
    output.touch(mode=0o600)
    os.chown(output,65534,65534)
    with output.open('wb'):
        pass
    ACTIVE_JOBS.set_node2_pid_file(job,container_pid_file)
    transport=httpx.AsyncHTTPTransport(uds='/var/run/docker.sock')
    try:
        async with httpx.AsyncClient(transport=transport,base_url='http://docker',trust_env=False) as client:
            ACTIVE_JOBS.check_cancelled(job)
            config={'WorkingDir':folder+'/src','User':'65534:65534','Env':['HOME='+folder,'TMPDIR='+folder],
                    'Cmd':['sh','-c','echo $$ > ../npm.pid; exec timeout -k 10 900 npm "$@" > ../npm.log 2>&1','npm',*args]}
            response=await client.post('/containers/node2/exec',json=config)
            response.raise_for_status()
            url='/exec/'+response.json()['Id']
            response=await client.post(url+'/start',json={'Detach':True,'Tty':False})
            response.raise_for_status()
            cancel_ticks=0
            with output.open('rb') as stream:
                while True:
                    response=await client.get(url+'/json')
                    response.raise_for_status()
                    state=response.json()
                    while chunk:=stream.read(4000):
                        await log_line(job,chunk.decode('utf8','replace').rstrip())
                    if not state['Running']:
                        ACTIVE_JOBS.check_cancelled(job)
                        if state['ExitCode']!=0:
                            raise RuntimeError('node2 npm '+args[0]+' 执行失败')
                        return
                    if ACTIVE_JOBS.is_cancelled(job):
                        if cancel_ticks in (0, 2, 6):
                            await asyncio.to_thread(kill_node2_process_tree, container_pid_file)
                        cancel_ticks += 1
                        if cancel_ticks >= 20:
                            raise DeployCancelled('部署任务已停止')
                    await asyncio.sleep(0.5)
    finally:
        ACTIVE_JOBS.set_node2_pid_file(job,None)
        pid_file.unlink(missing_ok=True)


def replace_file(src,dst):
    """通过同目录临时文件原子替换静态资源。"""
    dst.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=dst.parent,delete=False) as tmp:
        temp=Path(tmp.name)
    try:
        shutil.copyfile(src,temp)
        temp.chmod(0o644)
        os.replace(temp,dst)
    finally:
        temp.unlink(missing_ok=True)


def publish(dist,target,origin,backup):
    """校验构建后先更新资源再更新入口；失败时恢复本次覆盖的文件。"""
    if dist.is_symlink() or any(p.is_symlink() for p in dist.rglob('*')):
        raise ValueError('构建结果包含符号链接')
    verify(str(dist))
    changed=[]
    try:
        files=sorted((p for p in dist.rglob('*') if p.is_file()),key=lambda p:p==dist/'index.html')
        for src in files:
            rel=src.relative_to(dist)
            dst=target/rel
            dst.resolve().relative_to(target.resolve())
            saved=None
            if dst.exists():
                saved=backup/rel
                saved.parent.mkdir(parents=True,exist_ok=True)
                shutil.copyfile(dst,saved)
            replace_file(src,dst)
            changed.append((dst,saved))
        verify(str(target),origin)
    except BaseException:
        for dst,saved in reversed(changed):
            if saved is None:
                dst.unlink(missing_ok=True)
            else:
                replace_file(saved,dst)
        raise


async def run(row):
    """取固定分支后按项目交给 Java 容器或前端静态目录发布流程，各阶段检查停止信号。"""
    project,job=row['project'],row['id']
    ACTIVE_JOBS.check_cancelled(job)
    with tempfile.TemporaryDirectory(dir="/builds",prefix=".deploy-") as tmp,tempfile.TemporaryDirectory() as backup:
        work=Path(tmp)
        await log_line(job,'获取分支源码')
        revision=await asyncio.to_thread(source,project,work,job)
        ACTIVE_JOBS.check_cancelled(job)
        await asyncio.to_thread(query,'UPDATE frontend_deploy_jobs SET revision=%s WHERE id=%s',(revision,job))
        await log_line(job,f'源码已获取（{revision[:7]}），开始后续构建')
        if project == 'apiserver':
            from .self_release import spawn_self_release
            version = await asyncio.to_thread(spawn_self_release, work, job, revision)
            await log_line(job, f'已移交独立辅助容器构建切换 apiserver:{version}')
            return 'handed_off'
        if project == 'destiny':
            from .java_release import release
            await asyncio.to_thread(release, work, job, revision)
            return
        ACTIVE_JOBS.check_cancelled(job)
        await asyncio.to_thread(own_build,work)
        await npm(work,job,['ci' if (work/'src/package-lock.json').exists() else 'install'])
        ACTIVE_JOBS.check_cancelled(job)
        await npm(work,job,['run','build'])
        ACTIVE_JOBS.check_cancelled(job)
        await log_line(job,'发布并通过 Nginx 验收')
        await asyncio.to_thread(publish,work/'src/dist',Path('/sites')/project,'http://127.0.0.1:'+str(SITES[project][2]),Path(backup))


KEEP_RECENT_JOBS = 3


def trim_history(cur,project):
    """按项目保留最新三条任务，在同一事务先删除超额终态任务的日志再删除任务。"""
    cur.execute("SELECT id FROM frontend_deploy_jobs WHERE project=%s ORDER BY id DESC LIMIT 1 OFFSET %s",
                (project,KEEP_RECENT_JOBS-1))
    oldest=cur.fetchone()
    if oldest:
        cur.execute("DELETE FROM frontend_deploy_logs WHERE job_id IN "
                    "(SELECT id FROM frontend_deploy_jobs WHERE project=%s AND id<%s AND state IN ('succeeded','failed','stopped'))",
                    (project,oldest['id']))
        cur.execute("DELETE FROM frontend_deploy_jobs WHERE project=%s AND id<%s AND state IN ('succeeded','failed','stopped')",
                    (project,oldest['id']))


def recover_jobs():
    """恢复中断任务的终态（含遗留 stopping 与已退出的自部署任务），并应用历史保留上限。"""
    with transaction() as cur:
        cur.execute("UPDATE frontend_deploy_jobs SET state='failed',active_project=NULL,finished_at=NOW() WHERE state='running' AND project!='apiserver'")
        cur.execute("UPDATE frontend_deploy_jobs SET state='stopped',active_project=NULL,finished_at=NOW() WHERE state='stopping' AND project!='apiserver'")
        cur.execute("SELECT id,state FROM frontend_deploy_jobs WHERE project='apiserver' AND state IN ('running','stopping')")
        for row in cur.fetchall():
            running = is_helper_container_running(row['id'])
            if running is False:
                final_state = 'stopped' if row['state'] == 'stopping' else 'failed'
                cur.execute(
                    'UPDATE frontend_deploy_jobs SET state=%s,active_project=NULL,finished_at=NOW() WHERE id=%s',
                    (final_state, row['id']),
                )
        cur.execute('SELECT DISTINCT project FROM frontend_deploy_jobs')
        for row in cur.fetchall():
            trim_history(cur,row['project'])


def finish_job(job_id, project, state):
    """更新部署终态并释放项目占用。"""
    with transaction() as cur:
        cur.execute(
            'UPDATE frontend_deploy_jobs SET state=%s,active_project=NULL,finished_at=NOW() WHERE id=%s',
            (state, job_id),
        )


async def cleanup_old_apiserver_images():
    """新容器启动后等待旧自部署辅助容器退出，自动清理所有非当前版本的旧 apiserver 镜像。"""
    await asyncio.sleep(10)
    try:
        transport = httpx.AsyncHTTPTransport(uds='/var/run/docker.sock')
        async with httpx.AsyncClient(transport=transport, base_url='http://docker', trust_env=False, timeout=30) as client:
            info = await client.get('/containers/apiserver/json')
            if info.status_code != 200:
                return
            current_image = info.json().get('Config', {}).get('Image', '')
            imgs = await client.get('/images/json')
            if imgs.status_code != 200:
                return
            for item in imgs.json():
                for tag in (item.get('RepoTags') or []):
                    if tag.startswith('apiserver:') and tag != current_image:
                        await client.delete(f'/images/{tag}')
    except Exception:
        logging.exception('清理旧 apiserver 镜像失败')


async def consume():
    """串行处理任务，启动时释放因进程中断而遗留的运行状态并清理旧镜像。"""
    await asyncio.to_thread(recover_jobs)
    asyncio.create_task(cleanup_old_apiserver_images())
    while True:
        try:
            row=await asyncio.to_thread(claim)
            if not row:
                await asyncio.sleep(2)
                continue
            ACTIVE_JOBS.register_job(row['id'], row['project'])
            state='succeeded'
            handed_off=False
            try:
                result = await run(row)
                handed_off = (result == 'handed_off')
            except DeployCancelled as exc:
                state='stopped'
                await log_line(row['id'],str(exc) or '部署任务已停止')
            except Exception as exc:
                if ACTIVE_JOBS.is_cancelled(row['id']):
                    state='stopped'
                    await log_line(row['id'],'部署任务已停止')
                else:
                    state='failed'
                    await log_line(row['id'],str(exc))
            finally:
                ACTIVE_JOBS.unregister_job(row['id'])
            if handed_off:
                continue
            await asyncio.to_thread(finish_job, row['id'], row['project'], state)
            if state in ('succeeded', 'failed'):
                try:
                    from .voice_maintenance import dispatch_voice_alert
                    project = row['project']
                    suffix = 'ok' if state == 'succeeded' else 'fail'
                    fallback = f'{project} 部署已经完成' if state == 'succeeded' else f'{project} 部署失败，请检查日志'
                    await asyncio.to_thread(
                        dispatch_voice_alert,
                        [f'deploy.{project}.{state}', f'{project}_deploy_{suffix}'],
                        fallback,
                    )
                except Exception:
                    logging.exception('触发部署语音提醒失败')
        except Exception:
            logging.exception('发布队列异常')
            await asyncio.sleep(3)
