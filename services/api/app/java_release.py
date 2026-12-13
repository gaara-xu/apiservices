"""在 110 使用宿主机 Maven 编译 Destiny，再切换 manhua 容器。"""
import json
import tarfile
import time
import httpx
from .deploy_stop import ACTIVE_JOBS
from .site_release import query

LOG = {'Type': 'json-file', 'Config': {'max-size': '19m', 'max-file': '1'}}
PROXY = ['http_proxy=http://127.0.0.1:1087', 'https_proxy=http://127.0.0.1:1087',
         'no_proxy=localhost,127.0.0.1']


def request(client, method, path, **kwargs):
    """检查 Docker 响应，错误时保留守护进程给出的原因。"""
    response = client.request(method, path, **kwargs)
    if response.is_error:
        raise RuntimeError(f'{path}: {response.text[:500]}')
    return response


def compile_jar(client, work, log, job_id=None):
    """挂载宿主机 Java 8、Maven 与缓存，在专用目录完成测试及打包，并支持随时停止并强删构建容器。"""
    ACTIVE_JOBS.check_cancelled(job_id)
    binds = [f'{p}:{p}:ro' for p in ('/usr/bin', '/usr/share', '/usr/lib', '/usr/lib64',
                                      '/etc/m2.conf', '/etc/alternatives', '/etc/maven', '/etc/java',
                                      '/etc/pki/java')]
    binds += ['/usr/lib64:/lib64:ro', '/usr/lib:/lib:ro', '/root/.m2/repository:/root/.m2/repository',
              f'/gaara/Code/staticPage/{work.name}/src:/work']
    config = {'Image': 'openjdk:11-jdk', 'WorkingDir': '/work', 'Entrypoint': ['/usr/bin/mvn'],
              'Cmd': ['-B', 'clean', 'package', '-Dmaven.test.skip=true'], 'Tty': True,
              'Env': PROXY + ['LANG=zh_CN.UTF-8', 'LC_ALL=zh_CN.UTF-8', 'JAVA_HOME=/usr/lib/jvm/java-1.8.0-openjdk'],
              'HostConfig': {'NetworkMode': 'host', 'Binds': binds, 'LogConfig': LOG}}
    cid = request(client, 'POST', '/containers/create', json=config).json()['Id']
    path = '/containers/' + cid
    try:
        ACTIVE_JOBS.add_container(job_id, cid)
        try:
            request(client, 'POST', path + '/start')
            with client.stream('GET', path + '/logs', params={'stdout':1,'stderr':1,'follow':1}) as res:
                res.raise_for_status()
                for line in res.iter_lines():
                    ACTIVE_JOBS.check_cancelled(job_id)
                    log(line)
            ACTIVE_JOBS.check_cancelled(job_id)
            if request(client, 'POST', path + '/wait').json()['StatusCode']:
                ACTIVE_JOBS.check_cancelled(job_id)
                raise RuntimeError('Maven 构建失败')
        except (httpx.HTTPError, RuntimeError):
            ACTIVE_JOBS.check_cancelled(job_id)
            raise
    finally:
        ACTIVE_JOBS.remove_container(job_id, cid)
        removed = client.delete(path, params={'force':1,'v':1})
        if removed.status_code != 404 and removed.is_error:
            raise RuntimeError(f'{path}: {removed.text[:500]}')


def build_image(client, work, tag, log, job_id=None):
    """仅发送项目 Dockerfile 与成功构建的 JAR，支持在构建流中响应停止并检查错误。"""
    ACTIVE_JOBS.check_cancelled(job_id)
    context = work / 'image.tar'
    with tarfile.open(context, 'w') as archive:
        archive.add(work/'src/Dockerfile', arcname='Dockerfile')
        archive.add(work/'src/target/Destiny-1.0.jar', arcname='Destiny-1.0.jar')
    with context.open('rb') as body, client.stream('POST', '/build', params={'t':tag,'rm':1,'forcerm':1},
            headers={'Content-Type':'application/x-tar'}, content=body) as res:
        res.raise_for_status()
        for line in res.iter_lines():
            ACTIVE_JOBS.check_cancelled(job_id)
            if line:
                item = json.loads(line)
                if item.get('error'):
                    raise RuntimeError(item['error'])
                if item.get('stream'):
                    log(item['stream'].rstrip())
    ACTIVE_JOBS.check_cancelled(job_id)


def ready(client, cid, job_id=None):
    """等待新容器持续运行并以 Java 只读接口返回成功作为验收条件，等待期间持续检查停止信号。"""
    with httpx.Client(trust_env=False, timeout=2) as probe:
        for _ in range(90):
            ACTIVE_JOBS.check_cancelled(job_id)
            if not request(client, 'GET', f'/containers/{cid}/json').json()['State']['Running']:
                break
            try:
                if probe.get('http://127.0.0.1:8080/heartrate/current').is_success:
                    return
            except httpx.TransportError:
                pass
            ACTIVE_JOBS.check_cancelled(job_id)
            time.sleep(1)
    ACTIVE_JOBS.check_cancelled(job_id)
    raise RuntimeError('Java 8080 就绪检查失败')


def release(work, job, revision):
    """先构建候选镜像，再切换同名容器；验收失败或被停止时恢复旧容器，并清理临时镜像。"""
    def log(line):
        """将本次编译和发布日志写入既有任务日志表。"""
        query('INSERT INTO frontend_deploy_logs(job_id,line) VALUES(%s,%s)', (job,line[:4000]))

    tag = f'manhua:deploy-{job}'
    with httpx.Client(transport=httpx.HTTPTransport(uds='/var/run/docker.sock'),
                      base_url='http://docker', trust_env=False, timeout=1800) as client:
        compile_jar(client, work, log, job_id=job)
        try:
            build_image(client, work, tag, log, job_id=job)
            ACTIVE_JOBS.check_cancelled(job)
            old = request(client,'GET','/containers/manhua/json').json()
            old_id = old['Id']
            if request(client,'GET','/images/manhua:latest/json').json()['Id'] != old['Image']:
                raise RuntimeError('manhua:latest 与当前容器镜像不一致')
            ACTIVE_JOBS.check_cancelled(job)
            config = {'Image':tag, 'Tty':True, 'OpenStdin':True, 'Env':PROXY,
                      'HostConfig':{'NetworkMode':'host','Binds':['/gaara/spider:/gaara/spider'],
                                    'RestartPolicy':{'Name':'always'},'LogConfig':LOG}}
            cid = request(client,'POST','/containers/create',params={'name':f'manhua-candidate-{job}'},json=config).json()['Id']
            renamed = False
            old_stopped = False
            try:
                ACTIVE_JOBS.check_cancelled(job)
                log(f'切换 manhua 至 {revision}')
                request(client,'POST',f'/containers/{old_id}/stop')
                old_stopped = True
                request(client,'POST',f'/containers/{old_id}/rename',params={'name':f'manhua-previous-{job}'})
                renamed = True
                request(client,'POST',f'/containers/{cid}/rename',params={'name':'manhua'})
                request(client,'POST',f'/containers/{cid}/start')
                ready(client, cid, job_id=job)
                request(client,'POST',f'/images/{tag}/tag',params={'repo':'manhua','tag':'latest'})
            except Exception:
                removed = client.delete(f'/containers/{cid}',params={'force':1})
                if removed.status_code != 404 and removed.is_error:
                    raise RuntimeError(f'/containers/{cid}: {removed.text[:500]}')
                if renamed:
                    request(client,'POST',f'/containers/{old_id}/rename',params={'name':'manhua'})
                if old_stopped and old['State']['Running']:
                    request(client,'POST',f'/containers/{old_id}/start')
                raise
            request(client,'DELETE',f'/containers/{old_id}')
            previous = client.get(f"/images/{old['Image']}/json")
            if previous.is_success and not previous.json().get('RepoTags'):
                cleanup = client.delete(f"/images/{old['Image']}")
                if cleanup.is_error:
                    log('旧镜像仍被引用，已保留')
        finally:
            client.delete(f'/images/{tag}')
            client.post('/images/prune', params={'filters': json.dumps({'dangling': ['true']})})
