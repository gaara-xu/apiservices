"""通过宿主机 Docker socket 提供容器与镜像管理接口。"""
import codecs
import json
from urllib.parse import quote

from anyio import CancelScope
from fastapi.responses import StreamingResponse

import httpx
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

router = APIRouter(prefix='/docker', tags=['Docker 管理'])

DOCKER_SOCKET = '/var/run/docker.sock'
PROTECTED_IMAGE = 'python:3.10-slim-bullseye'
PROTECTED_CONTAINER = 'apiserver'


class ImageRenameRequest(BaseModel):
    """镜像重命名请求体。"""
    source: str = Field(min_length=1, description='原镜像 ID 或名称:标签')
    repo: str = Field(min_length=1, description='目标仓库名')
    tag: str = Field(default='latest', min_length=1, description='目标标签，默认 latest')
    remove_old_tag: bool = Field(default=True, description='打标后是否移除原标签（仅当 source 为名称:标签且非受保护镜像时生效）')


def docker_client(timeout: float | httpx.Timeout | None = 30.0) -> httpx.AsyncClient:
    """创建直连本地 Docker Unix Socket 的异步客户端。"""
    transport = httpx.AsyncHTTPTransport(uds=DOCKER_SOCKET)
    return httpx.AsyncClient(transport=transport, base_url='http://docker', trust_env=False, timeout=timeout)


def extract_error(response: httpx.Response) -> str:
    """从 Docker Engine 错误响应中提取可读错误信息。"""
    try:
        data = response.json()
        if isinstance(data, dict) and data.get('message'):
            return str(data['message'])
    except ValueError:
        pass
    return response.text.strip() or f'Docker 返回状态码 {response.status_code}'


def short_id(value: str) -> str:
    """去掉 sha256 前缀并截取 12 位短 ID。"""
    raw = value.removeprefix('sha256:')
    return raw[:12]


@router.get('/containers')
async def list_containers():
    """查看 110 宿主机当前全部 Docker 容器（含已停止容器）。"""
    try:
        async with docker_client() as client:
            resp = await client.get('/containers/json', params={'all': 1})
    except httpx.HTTPError as exc:
        raise HTTPException(503, f'无法连接 Docker 服务: {exc}') from None
    if resp.status_code != 200:
        raise HTTPException(resp.status_code, extract_error(resp))
    items = []
    for row in resp.json():
        items.append({
            'id': short_id(row.get('Id', '')),
            'full_id': row.get('Id', ''),
            'names': [name.lstrip('/') for name in (row.get('Names') or [])],
            'image': row.get('Image', ''),
            'image_id': short_id(row.get('ImageID', '')),
            'state': row.get('State', ''),
            'status': row.get('Status', ''),
            'created': row.get('Created'),
            'ports': row.get('Ports') or [],
        })
    return {'containers': items}


@router.post('/containers/{container_id}/start')
async def start_container(container_id: str):
    """启动指定的 Docker 容器；若已在运行则幂等返回。"""
    target = quote(container_id, safe='')
    try:
        async with docker_client() as client:
            resp = await client.post(f'/containers/{target}/start')
    except httpx.HTTPError as exc:
        raise HTTPException(503, f'无法连接 Docker 服务: {exc}') from None
    if resp.status_code == 204:
        return {'container_id': container_id, 'status': 'started', 'already_running': False}
    if resp.status_code == 304:
        return {'container_id': container_id, 'status': 'started', 'already_running': True}
    raise HTTPException(resp.status_code, extract_error(resp))


@router.post('/containers/{container_id}/stop')
async def stop_container(container_id: str, timeout: int = Query(10, ge=1, le=120)):
    """停止指定的 Docker 容器（禁止停止 apiserver 自身）；若已停止则幂等返回。"""
    target = quote(container_id, safe='')
    try:
        async with docker_client(timeout=timeout + 15.0) as client:
            inspect = await client.get(f'/containers/{target}/json')
            if inspect.status_code == 200:
                name = str(inspect.json().get('Name') or '').lstrip('/')
                if name == PROTECTED_CONTAINER:
                    raise HTTPException(409, '禁止通过接口停止 apiserver 自身')
            elif inspect.status_code == 404:
                raise HTTPException(404, extract_error(inspect))
            resp = await client.post(f'/containers/{target}/stop', params={'t': timeout})
    except HTTPException:
        raise
    except httpx.HTTPError as exc:
        raise HTTPException(503, f'无法连接 Docker 服务: {exc}') from None
    if resp.status_code == 204:
        return {'container_id': container_id, 'status': 'stopped', 'already_stopped': False}
    if resp.status_code == 304:
        return {'container_id': container_id, 'status': 'stopped', 'already_stopped': True}
    raise HTTPException(resp.status_code, extract_error(resp))


@router.delete('/containers/{container_id}')
async def delete_container(container_id: str, force: bool = Query(False)):
    """按名称或 ID 删除容器，保留卷和镜像；运行中的容器需 force=true，apiserver 自身禁止删除。"""
    try:
        async with docker_client() as client:
            info = await client.get(f"/containers/{quote(container_id, safe='')}/json")
            if info.status_code != 200:
                raise HTTPException(info.status_code, extract_error(info))
            container = info.json()
            if container['Name'].lstrip('/') == PROTECTED_CONTAINER:
                raise HTTPException(409, '禁止通过接口删除 apiserver 自身')
            resp = await client.delete(f"/containers/{container['Id']}", params={'force': str(force).lower()})
    except httpx.HTTPError as exc:
        raise HTTPException(503, f'无法连接 Docker 服务: {exc}') from None
    if resp.status_code != 204:
        raise HTTPException(resp.status_code, extract_error(resp))
    return {'container_id': container_id, 'status': 'deleted'}


@router.get('/images')
async def list_images():
    """查看 110 宿主机当前全部 Docker 镜像。"""
    try:
        async with docker_client() as client:
            resp = await client.get('/images/json')
    except httpx.HTTPError as exc:
        raise HTTPException(503, f'无法连接 Docker 服务: {exc}') from None
    if resp.status_code != 200:
        raise HTTPException(resp.status_code, extract_error(resp))
    items = []
    for row in resp.json():
        items.append({
            'id': short_id(row.get('Id', '')),
            'full_id': row.get('Id', ''),
            'repo_tags': row.get('RepoTags') or [],
            'size': row.get('Size', 0),
            'created': row.get('Created'),
        })
    return {'images': items}


@router.post('/images/rename')
async def rename_image(body: ImageRenameRequest):
    """为镜像打上新标签，按需移除原标签以实现镜像重命名。"""
    source = body.source.strip()
    repo = body.repo.strip()
    tag = body.tag.strip()
    target = quote(source, safe='')
    new_tag = f'{repo}:{tag}'
    removed_old = False
    try:
        async with docker_client() as client:
            resp = await client.post(f'/images/{target}/tag', params={'repo': repo, 'tag': tag})
            if resp.status_code != 201:
                raise HTTPException(resp.status_code, extract_error(resp))
            if body.remove_old_tag and ':' in source and not source.startswith('sha256:') and source != new_tag and source != PROTECTED_IMAGE:
                del_resp = await client.delete(f'/images/{target}')
                if del_resp.status_code == 200:
                    removed_old = True
    except HTTPException:
        raise
    except httpx.HTTPError as exc:
        raise HTTPException(503, f'无法连接 Docker 服务: {exc}') from None
    return {'source': source, 'new_tag': new_tag, 'removed_old_tag': removed_old}


@router.delete('/images/{image_id:path}')
async def delete_image(image_id: str, force: bool = Query(False)):
    """删除指定的 Docker 镜像；受保护的基础镜像禁止删除。"""
    target = quote(image_id, safe='')
    try:
        async with docker_client() as client:
            inspect = await client.get(f'/images/{target}/json')
            if inspect.status_code == 200:
                tags = inspect.json().get('RepoTags') or []
                if PROTECTED_IMAGE in tags and (image_id == PROTECTED_IMAGE or len(tags) <= 1):
                    raise HTTPException(409, f'基础镜像 {PROTECTED_IMAGE} 受保护，禁止删除')
            elif inspect.status_code == 404:
                raise HTTPException(404, extract_error(inspect))
            resp = await client.delete(f'/images/{target}', params={'force': 'true' if force else 'false'})
    except HTTPException:
        raise
    except httpx.HTTPError as exc:
        raise HTTPException(503, f'无法连接 Docker 服务: {exc}') from None
    if resp.status_code != 200:
        raise HTTPException(resp.status_code, extract_error(resp))
    return {'image_id': image_id, 'result': resp.json()}


async def log_chunks(response, tty):
    """解码 Docker 的复用帧或 TTY 字节流，保留跨块的 UTF-8 字符。"""
    decoders = {key: codecs.getincrementaldecoder('utf8')('replace') for key in ('stdout','stderr','tty')}
    header = bytearray()
    remaining = 0
    channel = 'tty'
    async for chunk in response.aiter_bytes():
        offset = 0
        while offset < len(chunk):
            if not tty and remaining == 0:
                take = min(8-len(header), len(chunk)-offset)
                header.extend(chunk[offset:offset+take])
                offset += take
                if len(header) < 8:
                    continue
                channel = 'stderr' if header[0] == 2 else 'stdout'
                remaining = int.from_bytes(header[4:8], 'big')
                header.clear()
            size = len(chunk)-offset if tty else min(remaining,len(chunk)-offset)
            text = decoders[channel].decode(chunk[offset:offset+size])
            offset += size
            if not tty:
                remaining -= size
            if text:
                yield channel,text
    for channel,decoder in decoders.items():
        text = decoder.decode(b'', final=True)
        if text:
            yield channel,text


@router.get('/containers/{container_id}/logs/stream')
async def stream_container_logs(container_id: str, tail: int = Query(100, ge=0, le=1000)):
    """实时跟踪容器 stdout/stderr。tail 指定初始历史行数，0 仅跟踪新增。SSE log 事件返回 stream 和含时间戳的 text 片段，done 后关闭。"""
    client = docker_client()
    target = '/containers/'+quote(container_id,safe='')
    try:
        info = await client.get(target+'/json')
        if info.status_code != 200:
            raise HTTPException(info.status_code,extract_error(info))
        tty = info.json()['Config']['Tty']
        request = client.build_request('GET',target+'/logs',params={
            'stdout':1,'stderr':1,'follow':1,'timestamps':1,'tail':tail},
            timeout=httpx.Timeout(15, read=None))
        response = await client.send(request,stream=True)
        if response.status_code != 200:
            await response.aread()
            raise HTTPException(response.status_code,extract_error(response))
    except BaseException as exc:
        with CancelScope(shield=True):
            await client.aclose()
        if isinstance(exc,httpx.HTTPError):
            raise HTTPException(503,'Docker 日志连接失败') from None
        raise

    async def frames():
        """浏览器离开时释放上游订阅，正常读完时发送结束事件。"""
        try:
            yield ': connected\n\n'
            async for channel,text in log_chunks(response,tty):
                yield 'event: log\ndata: '+json.dumps({'stream':channel,'text':text})+'\n\n'
            yield 'event: done\ndata: {}\n\n'
        finally:
            with CancelScope(shield=True):
                await response.aclose()
                await client.aclose()
    return StreamingResponse(frames(),media_type='text/event-stream',
                             headers={'Cache-Control':'no-store','X-Accel-Buffering':'no'})
