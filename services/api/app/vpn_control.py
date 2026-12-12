"""控制固定 v2ray 单元，独立探测订阅节点。"""
import asyncio
import copy
import hashlib
import json
import os
import socket
import tempfile
import time
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import anyio
import httpx
from fastapi import HTTPException, Response
from fastapi.responses import StreamingResponse
from . import vpn

router = vpn.router
PREFIX = '/api/v1/system/vpn'
XRAY = '/usr/local/bin/xray'
control_lock = asyncio.Lock()


def host_control(action):
    """通过本机固定 Unix 套接字读取或重启 v2ray 单元。"""
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(45)
        sock.connect('/resources/maintenance/vpn-control.sock')
        sock.sendall((action+'\n').encode())
        return sock.makefile('rb').readline(64).decode().strip()


def outbound(line):
    """将订阅节点转换为单独的 Xray 出站，支持 TCP、WS、gRPC 和 Reality。"""
    scheme = line.split('://',1)[0]
    if scheme == 'vmess':
        d = json.loads(vpn.decode_b64_loose(line[8:]))
        host, port = d['add'], int(d['port'])
        user = {'id':d['id'], 'alterId':int(d.get('aid') or 0), 'security':d.get('scy') or 'auto'}
        q = dict(d, type=d.get('net') or 'tcp', security=d.get('tls') or 'none')
    else:
        u = urlsplit(line)
        host, port = u.hostname, u.port or 443
        q = {k:v[0] for k,v in parse_qs(u.query).items()}
        user = {'id':unquote(u.username or ''), 'encryption':q.get('encryption','none')}
        if q.get('flow'):
            user['flow'] = q['flow']
    network = q.get('type','tcp')
    security = q.get('security','tls' if scheme=='trojan' else 'none')
    stream = {'network':network,'security':security}
    if network == 'ws':
        stream['wsSettings'] = {'path':q.get('path') or '/', 'headers':{'Host':q.get('host') or host}}
    elif network == 'grpc':
        stream['grpcSettings'] = {'serviceName':q.get('serviceName') or q.get('path','')}
    elif network not in ('tcp','raw'):
        raise ValueError('不支持该传输方式')
    if security in ('tls','reality'):
        tls = {'serverName':q.get('sni') or q.get('host') or host}
        if q.get('fp'):
            tls['fingerprint'] = q['fp']
        if q.get('alpn'):
            tls['alpn'] = q['alpn'].split(',')
        if security=='reality':
            tls.update(publicKey=q['pbk'],shortId=q.get('sid',''),spiderX=q.get('spx',''))
        stream[security+'Settings'] = tls
    settings = {'vnext':[{'address':host,'port':port,'users':[user]}]}
    if scheme=='trojan':
        settings = {'servers':[{'address':host,'port':port,'password':user['id']}]}
    return {'protocol':scheme,'settings':settings,'streamSettings':stream}


async def node_catalog():
    """读取订阅，用节点内容摘要关联列表、测试结果与切换请求。"""
    try:
        raw = await vpn.fetch_vpn_subscription(os.getenv('VPN_ADMIN_URL') or vpn.DEFAULT_VPN_ADMIN_URL)
    except httpx.HTTPError:
        raise HTTPException(502,'无法获取 VPN 订阅') from None
    if '://' not in raw:
        raw = vpn.decode_b64_loose(raw)
    return {hashlib.sha256(line.encode()).hexdigest():line for line in map(str.strip,raw.splitlines())
            if line.startswith(('vmess://','vless://','trojan://'))}


def save_config(path, data):
    """以原子替换写入配置，临时文件仅当前用户可读。"""
    with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as f:
        name = f.name
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
            os.replace(name,path)
        finally:
            Path(name).unlink(missing_ok=True)


async def change(action, node=None):
    """串行校验、切换、检查入口及远端出口，失败恢复先前配置。"""
    if control_lock.locked():
        raise HTTPException(409,'另一个 VPN 操作正在进行')
    async with control_lock:
        path = Path(os.getenv('VPN_CONFIG_FILE') or vpn.DEFAULT_VPN_CONFIG_FILE)
        original = path.read_bytes()
        cfg = json.loads(original)
        before = path.with_name(path.name+'.before-direct')
        direct = cfg['outbounds'][0]['protocol']=='freedom'
        if action=='off' and direct:
            return {'mode':'direct','changed':False}
        if action=='off':
            cfg['outbounds'] = [{'tag':'direct','protocol':'freedom','settings':{}}]
            cfg.pop('dns',None)
            cfg['routing'] = {'domainStrategy':'AsIs','rules':[]}
        elif action=='switch':
            if direct:
                if not before.exists():
                    raise HTTPException(409,'缺少切换直连前的配置')
                cfg = json.loads(before.read_bytes())
            node['tag'] = cfg['outbounds'][0].get('tag','proxy')
            cfg['outbounds'][0] = node
        if not {'1080','1087'}.issubset({str(i.get('port','')).strip() for i in cfg.get('inbounds',[])}):
            raise HTTPException(409,'原配置缺少 1080 或 1087 入口')
        data = json.dumps(cfg).encode()
        with tempfile.NamedTemporaryFile(suffix='.json') as f:
            f.write(data)
            f.flush()
            proc = await asyncio.create_subprocess_exec(XRAY,'run','-test','-config',f.name,
                stdout=asyncio.subprocess.DEVNULL,stderr=asyncio.subprocess.DEVNULL)
            if await proc.wait():
                raise HTTPException(422,'Xray 配置校验失败')
        if action=='off':
            save_config(before,original)
        if action!='restart':
            save_config(path,data)
        try:
            if await asyncio.to_thread(host_control,'restart')!='active':
                raise RuntimeError()
            for port in (1080,1087):
                for attempt in range(50):
                    try:
                        _, writer = await asyncio.open_connection('127.0.0.1',port)
                        writer.close()
                        await writer.wait_closed()
                        break
                    except OSError:
                        if attempt==49:
                            raise
                        await asyncio.sleep(.1)
            if action=='switch':
                _,_,ok = await vpn.probe_vpn_proxy(os.getenv('VPN_TEST_URL') or vpn.DEFAULT_VPN_TEST_URL,vpn.DEFAULT_VPN_PROXY_URL)
                if not ok:
                    raise RuntimeError()
        except Exception:
            if action!='restart':
                save_config(path,original)
                if await asyncio.to_thread(host_control,'restart')!='active':
                    raise HTTPException(503,'已恢复配置，但代理重启失败')
            raise HTTPException(503,'代理操作未通过验收') from None
        return {'mode':'direct' if cfg['outbounds'][0]['protocol']=='freedom' else 'vpn','service':'active'}


@router.post(PREFIX+'/restart')
async def restart():
    """按当前配置重启宿主机 v2ray，验证 HTTP 和 SOCKS 入口。"""
    return await change('restart')


@router.post(PREFIX+'/off')
async def off():
    """关闭远端出口，1087 和 1080 继续提供直连代理。"""
    return await change('off')


@router.post(PREFIX+'/nodes/{node_key}/switch')
async def switch(node_key:str):
    """按列表 node_key 切换节点，验收失败回滚。"""
    catalog = await node_catalog()
    if node_key not in catalog:
        raise HTTPException(404,'节点已变更，请刷新列表')
    try:
        node = outbound(catalog[node_key])
    except (ValueError,TypeError,KeyError):
        raise HTTPException(422,'节点配置不支持') from None
    return await change('switch',node)


async def test_node(line):
    """在独立回环端口启动临时 Xray，验证代理请求，退出或取消时回收进程。"""
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0))
        port = sock.getsockname()[1]
    cfg = {'inbounds':[{'port':port,'listen':'127.0.0.1','protocol':'http','settings':{}}],
           'outbounds':[outbound(line)]}
    with tempfile.NamedTemporaryFile(suffix='.json') as f:
        f.write(json.dumps(cfg).encode())
        f.flush()
        with anyio.CancelScope(shield=True):
            proc = await asyncio.create_subprocess_exec(XRAY,'run','-config',f.name,
                stdout=asyncio.subprocess.DEVNULL,stderr=asyncio.subprocess.DEVNULL)
        try:
            for _ in range(30):
                if proc.returncode is not None:
                    raise ValueError('节点配置无法启动')
                try:
                    _,w = await asyncio.open_connection('127.0.0.1',port)
                    w.close()
                    await w.wait_closed()
                    break
                except OSError:
                    await asyncio.sleep(.05)
            return await vpn.probe_vpn_proxy(os.getenv('VPN_TEST_URL') or vpn.DEFAULT_VPN_TEST_URL,
                                              f'http://127.0.0.1:{port}',5)
        finally:
            with anyio.CancelScope(shield=True):
                if proc.returncode is None:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                await proc.wait()


class TestRound:
    """多个页面共享一轮探测，最后一个订阅者断开后取消。"""
    def __init__(self):
        """初始化订阅者及本轮已完成的结果。"""
        self.listeners = set()
        self.history = []
        self.task = None

    def send(self,event,data):
        """向全部订阅者广播并缓存本轮事件供中途加入者回放。"""
        frame = f'event: {event}\ndata: {json.dumps(data)}\n\n'
        self.history.append(frame)
        for q in self.listeners:
            q.put_nowait(frame)

    async def run(self):
        """并发上限四个节点，单节点错误独立返回。"""
        try:
            nodes = await node_catalog()
            pending = iter(nodes.items())
            async def worker():
                """依次领取节点并推送连通性及耗时。"""
                for key,line in pending:
                    try:
                        code,elapsed,ok = await test_node(line)
                        result = {'reachable':ok,'http_code':code,'elapsed_ms':round(elapsed*1000)}
                    except (ValueError,TypeError,KeyError,OSError):
                        result = {'reachable':False,'http_code':None,'elapsed_ms':None}
                    self.send('node',dict(node_key=key,**result))
            async with anyio.create_task_group() as group:
                for _ in range(4):
                    group.start_soon(worker)
        except Exception:
            self.send('failure',{'message':'节点测试未完成'})
        self.send('done',{})


current_round = None


@router.get(PREFIX+'/nodes/test-stream')
async def stream_tests():
    """打开 SSE 后异步并发测试，推送 node、done；关闭最后一个页面时取消。"""
    async def frames():
        """订阅共享任务，断开时等待本轮探测清理。"""
        global current_round
        if current_round is None:
            current_round = TestRound()
            current_round.task = asyncio.create_task(current_round.run())
        state = current_round
        queue = asyncio.Queue()
        for frame in state.history:
            queue.put_nowait(frame)
        state.listeners.add(queue)
        try:
            yield ': connected\n\n'
            while True:
                try:
                    frame = await asyncio.wait_for(queue.get(),2)
                except asyncio.TimeoutError:
                    yield ': ping\n\n'
                    continue
                yield frame
                if frame.startswith('event: done'):
                    return
        finally:
            state.listeners.discard(queue)
            if not state.listeners:
                current_round = None
                if not state.task.done():
                    state.task.cancel()
                with anyio.CancelScope(shield=True):
                    await asyncio.gather(state.task,return_exceptions=True)
    return StreamingResponse(frames(),media_type='text/event-stream',
                             headers={'Cache-Control':'no-store','X-Accel-Buffering':'no'})
