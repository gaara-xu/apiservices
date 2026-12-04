"""验证宿主机指标磁盘字段与 VPN 信息接口。"""
import io
import json
import os
import sys
import tempfile
import unittest
from collections import namedtuple
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'services/api'))

from app import host_metrics, vpn
from app.main import app


DiskUsage = namedtuple('DiskUsage', ['total', 'used', 'free'])


class SystemMetricsAndVpnTests(unittest.TestCase):
    """覆盖磁盘指标采样、VPN 配置解析与接口响应。"""

    def test_metrics_snapshot_includes_disk_fields(self):
        """指标快照应包含 CPU、内存以及磁盘占用字段。"""
        meminfo = 'MemTotal:       1000000 kB\nMemAvailable:    250000 kB\n'
        with mock.patch('builtins.open', return_value=io.StringIO(meminfo)), \
             mock.patch('app.host_metrics.os.path.isdir', return_value=True), \
             mock.patch('app.host_metrics.shutil.disk_usage', return_value=DiskUsage(1000, 423, 577)):
            snap = host_metrics.metrics_snapshot((100, 50), (200, 75))
        self.assertEqual(snap['cpu_percent'], 75.0)
        self.assertEqual(snap['memory_percent'], 75.0)
        self.assertEqual(snap['disk_mount'], '/home')
        self.assertEqual(snap['disk_total_bytes'], 1000)
        self.assertEqual(snap['disk_used_bytes'], 423)
        self.assertEqual(snap['disk_available_bytes'], 577)
        self.assertEqual(snap['disk_percent'], 42.3)
        self.assertIn('sampled_at', snap)

    def test_read_vnext_address_port(self):
        """应正确解析 v2ray 配置中的 address/add 与 port。"""
        cfg = {'outbounds': [{'settings': {'vnext': [{'address': 'vpn.example.com', 'port': 443}]}}]}
        addr, port = vpn.read_vnext_address_port(json.dumps(cfg).encode('utf-8'))
        self.assertEqual((addr, port), ('vpn.example.com', 443))

        cfg_add = {'outbounds': [{'settings': {'vnext': [{'add': 'alt.example.com', 'port': '8443'}]}}]}
        addr2, port2 = vpn.read_vnext_address_port(json.dumps(cfg_add).encode('utf-8'))
        self.assertEqual((addr2, port2), ('alt.example.com', 8443))

    def test_vpn_endpoint_success_and_errors(self):
        """VPN 信息接口应返回配置及探测结果，配置缺失或无效时返回对应状态码。"""
        client = TestClient(app)
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / 'config.json'
            cfg_path.write_text(json.dumps({
                'outbounds': [{'settings': {'vnext': [{'address': 'node1.example.com', 'port': 10443}]}}]
            }), encoding='utf-8')
            with mock.patch.dict(os.environ, {'VPN_CONFIG_FILE': str(cfg_path)}, clear=False), \
                 mock.patch('app.vpn.probe_vpn_proxy', new=mock.AsyncMock(return_value=(204, 0.1234, True))):
                resp = client.get('/api/v1/system/vpn')
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json(), {
                'service': 'unknown', 'mode': 'vpn',
                'address': 'node1.example.com',
                'port': 10443,
                'test_url': vpn.DEFAULT_VPN_TEST_URL,
                'vpn_http_code': 204,
                'time_total_sec': 0.123,
                'reachable': True,
            })

            missing = Path(tmp) / 'missing.json'
            with mock.patch.dict(os.environ, {'VPN_CONFIG_FILE': str(missing)}, clear=False):
                resp_missing = client.get('/api/v1/system/vpn')
            self.assertEqual(resp_missing.status_code, 503)

            bad_cfg = Path(tmp) / 'bad.json'
            bad_cfg.write_text(json.dumps({'outbounds': []}), encoding='utf-8')
            with mock.patch.dict(os.environ, {'VPN_CONFIG_FILE': str(bad_cfg)}, clear=False):
                resp_bad = client.get('/api/v1/system/vpn')
            self.assertEqual(resp_bad.status_code, 404)

    def test_vpn_nodes_endpoint(self):
        """VPN 节点列表接口应解析订阅并标记当前生效节点。"""
        import base64
        client = TestClient(app)
        vmess_payload = base64.b64encode(json.dumps({
            'ps': '香港节点', 'add': 'hk.example.com', 'port': 443
        }).encode('utf-8')).decode('ascii')
        sub_text = base64.b64encode(
            f'vmess://{vmess_payload}\nvless://uuid@jp.example.com:8443?security=reality#日本节点\n'.encode('utf-8')
        ).decode('ascii')

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / 'config.json'
            cfg_path.write_text(json.dumps({
                'outbounds': [{'settings': {'vnext': [{'address': 'jp.example.com', 'port': 8443}]}}]
            }), encoding='utf-8')
            with mock.patch.dict(os.environ, {'VPN_CONFIG_FILE': str(cfg_path)}, clear=False), \
                 mock.patch('app.vpn.fetch_vpn_subscription', new=mock.AsyncMock(return_value=sub_text)):
                resp = client.get('/api/v1/system/vpn/nodes')
            self.assertEqual(resp.status_code, 200)
            body = resp.json()
            self.assertEqual(len(body['nodes']), 2)
            self.assertEqual(body['nodes'][0]['name'], 'node-a')
            self.assertFalse(body['nodes'][0]['current'])
            self.assertEqual(body['nodes'][1]['alias'], '日本节点')
            self.assertTrue(body['nodes'][1]['current'])
            self.assertEqual(body['current'], {'host': 'jp.example.com', 'port': 8443, 'matched': True})


if __name__ == '__main__':
    unittest.main()
