"""保存正式 API 实例和 Mac AI 最近一次启动登记的内网地址。"""
import os
import socket
from ipaddress import IPv4Address
from fastapi import APIRouter
from pydantic import BaseModel, Field
from .db import connect

router = APIRouter(prefix='/api/v1/service-addresses')


class MacAddress(BaseModel):
    ip: IPv4Address
    port: int = Field(ge=1, le=65535)


def save_address(cur, name, address):
    """按服务覆盖地址，相同地址重复注册也刷新数据库时间。"""
    cur.execute('INSERT INTO service_ip_config(service_name,ip_address) VALUES(%s,%s) '
                'ON DUPLICATE KEY UPDATE ip_address=VALUES(ip_address),registered_at=CURRENT_TIMESTAMP(6)',
                (name, address))


def register_server():
    """优先选取通向数据库的网卡；数据库在本机时用默认路由选择宿主机 IPv4。"""
    for target in (os.getenv('DB_HOST', '192.168.3.110'), '192.0.2.1'):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect((target, 3306))
            address = IPv4Address(probe.getsockname()[0])
        if not address.is_loopback and not address.is_unspecified:
            with connect() as conn, conn.cursor() as cur:
                save_address(cur, 'apiserver', str(address))
                conn.commit()
            return
    raise RuntimeError('无法确定 apiserver 内网 IPv4 地址')


@router.put('/mac-ai')
def register_mac(body: MacAddress):
    """登记 Mac AI 启动地址，同时更新图片服务调用地址，保留其余 AI 配置。"""
    address = str(body.ip)
    url = f'http://{address}:{body.port}'
    with connect() as conn, conn.cursor() as cur:
        cur.execute("""INSERT INTO service_settings(service,setting_key,value)
                       VALUES('image-preference','ai',JSON_OBJECT('mac_url',%s))
                       ON DUPLICATE KEY UPDATE value=JSON_SET(value,'$.mac_url',%s)""", (url, url))
        save_address(cur, 'mac-ai', address)
        conn.commit()
    return {'mac_url': url}


@router.get('')
def list_addresses():
    """返回各服务最近登记的 IP 和登记时间，时间为 UTC。"""
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SET time_zone='+00:00'")
        cur.execute('SELECT service_name,ip_address,registered_at FROM service_ip_config ORDER BY service_name')
        rows = cur.fetchall()
    for row in rows:
        row['registered_at'] = row['registered_at'].isoformat() + 'Z'
    return rows
