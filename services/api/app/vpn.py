"""提供 110 宿主机 VPN 配置信息、节点列表与代理连通性探测接口。"""
import asyncio
import hashlib
import base64
import json
import os
import time
from pathlib import Path
from urllib.parse import unquote, urlsplit

import httpx
from fastapi import APIRouter, HTTPException, Response

router = APIRouter(tags=['Linux 监控'])

DEFAULT_VPN_CONFIG_FILE = '/etc/v2ray/config.json'
DEFAULT_VPN_ADMIN_URL = 'https://eeee.thismiao.xyz/link/TwiMBQKBDZbbOsww?sub=3&extend=1'
DEFAULT_VPN_TEST_URL = 'https://www.gstatic.com/generate_204'
DEFAULT_VPN_PROXY_URL = 'http://127.0.0.1:1087'


def read_vnext_address_port(content: bytes) -> tuple[str, int]:
    """从 v2ray 配置 JSON 中提取首个出站 vnext 的地址与端口。"""
    try:
        root = json.loads(content.decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError('解析配置失败') from exc
    if not isinstance(root, dict):
        raise ValueError('解析配置失败')
    outbounds = root.get('outbounds')
    if not isinstance(outbounds, list) or not outbounds:
        raise ValueError('outbounds 为空')
    ob0 = outbounds[0]
    if not isinstance(ob0, dict):
        raise ValueError('outbounds[0] 非对象')
    settings = ob0.get('settings')
    if not isinstance(settings, dict):
        raise ValueError('settings 为空')
    vnext = settings.get('vnext') or settings.get('servers')
    if not isinstance(vnext, list) or not vnext:
        raise ValueError('vnext 为空')
    v0 = vnext[0]
    if not isinstance(v0, dict):
        raise ValueError('vnext[0] 非对象')
    address = str(v0.get('address') or v0.get('add') or '').strip()
    try:
        port = int(float(v0.get('port') or 0))
    except (TypeError, ValueError):
        port = 0
    if not address or port <= 0:
        raise ValueError('未找到 address/port')
    return address, port


async def probe_vpn_proxy(test_url: str, proxy_url: str, timeout: float = 10.0) -> tuple[int, float, bool]:
    """通过本地 HTTP 代理探测目标地址连通性与耗时。"""
    start = time.monotonic()
    try:
        async with httpx.AsyncClient(proxy=proxy_url, timeout=timeout, trust_env=False) as client:
            resp = await client.get(test_url)
            elapsed = time.monotonic() - start
            return resp.status_code, elapsed, 200 <= resp.status_code < 300
    except httpx.HTTPError:
        return -1, time.monotonic() - start, False


@router.get('/api/v1/system/vpn')
async def vpn_info(response: Response):
    """GET 查询 110 当前 VPN 出站地址、端口，以及经本地 HTTP 代理探测目标地址的连通性与耗时。"""
    response.headers['Cache-Control'] = 'no-store'
    config_file = os.getenv('VPN_CONFIG_FILE', DEFAULT_VPN_CONFIG_FILE).strip() or DEFAULT_VPN_CONFIG_FILE
    try:
        content = Path(config_file).read_bytes()
    except OSError as exc:
        raise HTTPException(503, f'读取 VPN 配置失败: {exc}') from None
    try:
        direct = json.loads(content)["outbounds"][0].get("protocol") == "freedom"
        address, port = (None,None) if direct else read_vnext_address_port(content)
    except (ValueError, KeyError, TypeError, IndexError, AttributeError) as exc:
        raise HTTPException(404, str(exc)) from None

    test_url = os.getenv('VPN_TEST_URL', DEFAULT_VPN_TEST_URL).strip() or DEFAULT_VPN_TEST_URL
    proxy_url = os.getenv('VPN_PROXY_URL', DEFAULT_VPN_PROXY_URL).strip() or DEFAULT_VPN_PROXY_URL
    http_code, elapsed, reachable = await probe_vpn_proxy(test_url, proxy_url)
    from .vpn_control import host_control
    try:
        service = await asyncio.to_thread(host_control,'status')
    except OSError:
        service = 'unknown'
    return {
        'service': service, 'mode': 'direct' if direct else 'vpn',
        'address': address,
        'port': port,
        'test_url': test_url,
        'vpn_http_code': http_code,
        'time_total_sec': round(elapsed, 3),
        'reachable': reachable,
    }


def decode_b64_loose(raw: str) -> str:
    """宽松解码 Base64 字符串，自动忽略空白并补齐填充。"""
    clean = ''.join(ch for ch in raw if ch not in '\r\n\t ')
    if not clean:
        raise ValueError('empty')
    padding = (-len(clean)) % 4
    return base64.b64decode(clean + '=' * padding).decode('utf-8')


def node_name_by_index(index: int) -> str:
    """按 1->node-a、27->node-aa 规则生成节点短名。"""
    if index <= 0:
        return 'node-1'
    n = index
    out = ''
    while n > 0:
        n -= 1
        out = chr(ord('a') + (n % 26)) + out
        n //= 26
    return f'node-{out}'


def same_host_port(node_host: str, node_port: str, current_host: str, current_port: int) -> bool:
    """比较节点与当前配置的主机和端口是否一致。"""
    if not current_host or current_port <= 0:
        return False
    host = node_host.strip().lower()
    if not host or host != current_host:
        return False
    try:
        return int(node_port.strip()) == current_port
    except ValueError:
        return False


def parse_subscription_nodes(raw: str) -> list[dict]:
    """解析订阅文本中的 vmess/vless/trojan 节点列表。"""
    text = raw.strip()
    if text and '://' not in text:
        try:
            text = decode_b64_loose(text)
        except Exception:
            pass
    nodes = []
    for line in text.replace('\r\n', '\n').split('\n'):
        line = line.strip()
        if not line:
            continue
        if line.startswith('vmess://'):
            try:
                data = json.loads(decode_b64_loose(line[len('vmess://'):]))
                if isinstance(data, dict):
                    nodes.append({
                        'node_key': hashlib.sha256(line.encode()).hexdigest(),
                        'alias': str(data.get('ps') or '').strip(),
                        'host': str(data.get('add') or '').strip(),
                        'port': str(data.get('port') or '').strip(),
                    })
            except Exception:
                continue
        elif line.startswith(('vless://', 'trojan://')):
            try:
                parsed = urlsplit(line.replace(' ', '%20'))
                port = parsed.port or 443
                nodes.append({
                    'node_key': hashlib.sha256(line.encode()).hexdigest(),
                    'alias': unquote(parsed.fragment or '').strip(),
                    'host': (parsed.hostname or '').strip(),
                    'port': str(port),
                })
            except ValueError:
                continue
    return nodes


async def fetch_vpn_subscription(admin_url: str, timeout: float = 12.0) -> str:
    """拉取 VPN 订阅原始内容。"""
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.get(admin_url, headers={'User-Agent': 'curl/8'})
        resp.raise_for_status()
        return resp.text.strip()


@router.get('/api/v1/system/vpn/nodes')
async def list_vpn_nodes(response: Response):
    """GET 拉取 VPN 订阅节点列表，并与 110 当前生效配置匹配标记 current。"""
    response.headers['Cache-Control'] = 'no-store'
    admin_url = os.getenv('VPN_ADMIN_URL', DEFAULT_VPN_ADMIN_URL).strip() or DEFAULT_VPN_ADMIN_URL
    try:
        raw = await fetch_vpn_subscription(admin_url)
    except httpx.HTTPError as exc:
        raise HTTPException(502, '获取订阅节点失败') from None

    parsed_nodes = parse_subscription_nodes(raw)
    config_file = os.getenv('VPN_CONFIG_FILE', DEFAULT_VPN_CONFIG_FILE).strip() or DEFAULT_VPN_CONFIG_FILE
    current_host, current_port = '', 0
    try:
        host, port = read_vnext_address_port(Path(config_file).read_bytes())
        current_host, current_port = host.strip().lower(), port
    except (OSError, ValueError):
        pass

    matched = False
    items = []
    for idx, node in enumerate(parsed_nodes, start=1):
        is_current = same_host_port(node['host'], node['port'], current_host, current_port)
        if is_current:
            matched = True
        items.append({
            'id': idx,
            'name': node_name_by_index(idx),
            'node_key': node['node_key'],
            'alias': node['alias'],
            'host': node['host'],
            'port': node['port'],
            'current': is_current,
        })
    if not matched and current_host and current_port > 0:
        items.append({
            'id': len(items) + 1,
            'name': 'node-current',
            'alias': '当前生效节点（不在订阅列表）',
            'host': current_host,
            'port': str(current_port),
            'current': True,
        })
    return {
        'nodes': items,
        'current': {
            'host': current_host,
            'port': current_port,
            'matched': matched,
        },
    }
