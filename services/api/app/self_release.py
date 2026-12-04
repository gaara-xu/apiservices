"""apiserver 自部署模块：通过一次性独立辅助容器在外部执行构建、预检与容器切换。"""
import os
from pathlib import Path
import shutil
import subprocess
import sys

import httpx

from .site_release import finish_job, query

RESOURCE_SOURCE = Path('/resources/source')
HOST_SOURCE = '/gaara/APIservicesResource/source'


def sync_source_tree(src: Path, dst: Path = RESOURCE_SOURCE) -> None:
    """将拉取的最新源码同步到 110 持久化源码目录，保留 .env 与已有 wheelhouse。"""
    dst.mkdir(parents=True, exist_ok=True)
    for filename in ('VERSION', 'build.sh'):
        target = src / filename
        if target.is_file():
            shutil.copy2(target, dst / filename)
    for folder in ('services/api', 'scripts'):
        src_dir = src / folder
        if src_dir.is_dir():
            dst_dir = dst / folder
            if dst_dir.exists():
                shutil.rmtree(dst_dir)
            dst_dir.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(src_dir, dst_dir)
    src_wheels = src / 'wheelhouse'
    if src_wheels.is_dir():
        dst_wheels = dst / 'wheelhouse'
        dst_wheels.mkdir(parents=True, exist_ok=True)
        for item in src_wheels.iterdir():
            if item.is_file():
                shutil.copy2(item, dst_wheels / item.name)


def resolve_target_version(src: Path, revision: str, docker: httpx.Client) -> str:
    """读取 VERSION 并确保目标镜像标签未被占用，重复部署同一版本时自动附加短提交号。"""
    raw = (src / 'VERSION').read_text(encoding='utf-8').strip()
    if not raw:
        raise ValueError('VERSION 文件为空')
    resp = docker.get(f'/images/apiserver:{raw}/json')
    if resp.status_code == 404:
        return raw
    return f'{raw}-{revision[:7]}'


def spawn_self_release(work: Path, job_id: int, revision: str) -> str:
    """同步源码并启动一次性独立辅助容器执行 build.sh，避免在 apiserver 内自停中断。"""
    src = work / 'src'
    sync_source_tree(src)
    transport = httpx.HTTPTransport(uds='/var/run/docker.sock')
    with httpx.Client(transport=transport, base_url='http://docker', trust_env=False, timeout=60) as docker:
        info = docker.get('/containers/apiserver/json')
        info.raise_for_status()
        image = info.json()['Image']
        version = resolve_target_version(src, revision, docker)
        env = [
            f'{k}={os.environ[k]}'
            for k in ('DB_HOST', 'DB_PORT', 'DB_USER', 'DB_PASSWORD', 'DB_NAME', 'TZ')
            if k in os.environ
        ]
        env += [
            f'SELF_JOB_ID={job_id}',
            f'SELF_VERSION={version}',
            f'SELF_REVISION={revision}',
            'RESOURCE_DIR=/gaara/APIservicesResource',
        ]
        binds = [
            '/var/run/docker.sock:/var/run/docker.sock',
            '/usr/bin/docker:/usr/bin/docker:ro',
            '/usr/bin/flock:/usr/bin/flock:ro',
            '/gaara/APIservicesResource:/gaara/APIservicesResource',
        ]
        config = {
            'Image': image,
            'Cmd': ['python', '-m', 'app.self_release'],
            'Env': env,
            'HostConfig': {
                'NetworkMode': 'host',
                'AutoRemove': True,
                'Binds': binds,
                'LogConfig': {'Type': 'json-file', 'Config': {'max-size': '19m', 'max-file': '1'}},
            },
        }
        created = docker.post('/containers/create', params={'name': f'apiserver-self-deploy-{job_id}'}, json=config)
        created.raise_for_status()
        cid = created.json()['Id']
        docker.post(f'/containers/{cid}/start').raise_for_status()
        return version


def _log(job_id: int, line: str) -> None:
    """将辅助容器中的构建输出写入部署日志表。"""
    text = line.rstrip()
    if text:
        query('INSERT INTO frontend_deploy_logs(job_id,line) VALUES(%s,%s)', (job_id, text[:4000]))


def _run_helper() -> int:
    """辅助容器入口：执行 build.sh 并将日志与终态写回 MySQL。"""
    job_id = int(os.environ['SELF_JOB_ID'])
    version = os.environ['SELF_VERSION']
    state = 'failed'
    try:
        _log(job_id, f'独立辅助容器启动，开始构建切换 apiserver:{version}')
        proc = subprocess.Popen(
            ['bash', f'{HOST_SOURCE}/build.sh', version],
            cwd=HOST_SOURCE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors='replace',
        )
        assert proc.stdout is not None
        for line in proc.stdout:
            _log(job_id, line)
        code = proc.wait()
        if code == 0:
            state = 'succeeded'
            _log(job_id, f'apiserver:{version} 自部署完成')
        else:
            _log(job_id, f'build.sh 退出码 {code}')
    except Exception as exc:
        _log(job_id, f'自部署异常: {exc}')
    finally:
        finish_job(job_id, 'apiserver', state)
    return 0 if state == 'succeeded' else 1


if __name__ == '__main__':
    sys.exit(_run_helper())
