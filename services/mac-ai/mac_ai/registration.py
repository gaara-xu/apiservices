"""启动时向110登记当前可达局域网地址。"""
import socket
from urllib.parse import urlsplit
import httpx


def register_address(config):
    """按到 API 服务的路由取本机 IPv4，每次启动都登记当前地址和监听端口。"""
    base = config['callback_base'].rstrip('/')
    target = urlsplit(base)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.connect((target.hostname, target.port or 80))
        address = probe.getsockname()[0]
    url = f"http://{address}:{int(config['port'])}"
    with httpx.Client(trust_env=False, timeout=10) as client:
        response = client.put(base + '/api/v1/service-addresses/mac-ai',
                              json={'ip': address, 'port': int(config['port'])})
        response.raise_for_status()
    return url
