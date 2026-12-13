"""验证部署取源经 Xray SSH 代理隧道、直连回退及失败日志提取逻辑。"""
import io
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
from unittest import mock

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'services/api'))

from app import site_release


def _start_echo_server(banner: bytes = b'SSH-2.0-MockGitHub\r\n'):
    """启动本地模拟目标 TCP 服务：连接后先发 SSH Banner，再回显收到的请求数据后关闭。"""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(('127.0.0.1', 0))
    srv.listen(5)
    port = srv.getsockname()[1]
    stop = threading.Event()

    def serve():
        srv.settimeout(0.2)
        while not stop.is_set():
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                conn.sendall(banner)
                data = conn.recv(4096)
                if data:
                    conn.sendall(b'ECHO:' + data)
                conn.shutdown(socket.SHUT_WR)

    th = threading.Thread(target=serve, daemon=True)
    th.start()
    return srv, port, stop


def _relay(a: socket.socket, b: socket.socket):
    """在模拟代理两侧双向转发字节流。"""
    def pipe(src, dst):
        try:
            while True:
                chunk = src.recv(4096)
                if not chunk:
                    try:
                        dst.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass
                    break
                dst.sendall(chunk)
        except OSError:
            pass

    t1 = threading.Thread(target=pipe, args=(a, b), daemon=True)
    t2 = threading.Thread(target=pipe, args=(b, a), daemon=True)
    t1.start()
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)


def _start_http_connect_proxy(mode: str = 'ok', coalesce_banner: bool = False):
    """启动本地模拟 HTTP CONNECT 代理，支持正常转发、粘包同帧、拒绝 502 及提前断开。"""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(('127.0.0.1', 0))
    srv.listen(5)
    port = srv.getsockname()[1]
    stop = threading.Event()
    seen_targets = []

    def serve():
        srv.settimeout(0.2)
        while not stop.is_set():
            try:
                cli, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with cli:
                raw = b''
                while b'\r\n\r\n' not in raw:
                    chunk = cli.recv(4096)
                    if not chunk:
                        break
                    raw += chunk
                if mode == 'eof':
                    continue
                if mode == 'reject':
                    cli.sendall(b'HTTP/1.1 502 Bad Gateway\r\n\r\n')
                    continue
                first_line = raw.split(b'\r\n', 1)[0].decode('latin1')
                target = first_line.split(' ')[1]
                seen_targets.append(target)
                host, tport = target.rsplit(':', 1)
                with socket.create_connection((host, int(tport)), timeout=5) as upstream:
                    if coalesce_banner:
                        banner = upstream.recv(4096)
                        cli.sendall(b'HTTP/1.1 200 Connection Established\r\n\r\n' + banner)
                    else:
                        cli.sendall(b'HTTP/1.1 200 Connection Established\r\n\r\n')
                    _relay(cli, upstream)

    th = threading.Thread(target=serve, daemon=True)
    th.start()
    return srv, port, stop, seen_targets


def _start_socks5_proxy():
    """启动本地模拟 SOCKS5 代理（无认证 + 域名 CONNECT）。"""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(('127.0.0.1', 0))
    srv.listen(5)
    port = srv.getsockname()[1]
    stop = threading.Event()

    def serve():
        srv.settimeout(0.2)
        while not stop.is_set():
            try:
                cli, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with cli:
                greeting = cli.recv(3)
                if len(greeting) < 3 or greeting[0] != 5:
                    continue
                cli.sendall(b'\x05\x00')
                head = cli.recv(5)
                if len(head) < 5 or head[3] != 3:
                    continue
                dlen = head[4]
                rest = cli.recv(dlen + 2)
                host = rest[:dlen].decode('utf-8')
                tport = int.from_bytes(rest[dlen:dlen + 2], 'big')
                with socket.create_connection((host, tport), timeout=5) as upstream:
                    cli.sendall(b'\x05\x00\x00\x01\x7f\x00\x00\x01\x00\x00')
                    _relay(cli, upstream)

    th = threading.Thread(target=serve, daemon=True)
    th.start()
    return srv, port, stop


class GitSourceProxyTests(unittest.TestCase):
    """覆盖代理配置解析、Node 隧道实测及 source() 优先走代理与直连回退逻辑。"""

    def test_resolve_git_ssh_proxy_variants(self):
        """验证默认 1087、自定义 SOCKS5、显式禁用与非法地址解析。"""
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(site_release.resolve_git_ssh_proxy(), ('http', '127.0.0.1', 1087))
        with mock.patch.dict(os.environ, {'DEPLOY_GIT_SSH_PROXY': 'direct'}, clear=True):
            self.assertIsNone(site_release.resolve_git_ssh_proxy())
        with mock.patch.dict(os.environ, {'DEPLOY_GIT_SSH_PROXY': 'socks5://127.0.0.1:1080'}, clear=True):
            self.assertEqual(site_release.resolve_git_ssh_proxy(), ('socks5', '127.0.0.1', 1080))
        with mock.patch.dict(os.environ, {'http_proxy': 'http://127.0.0.1:2087'}, clear=True):
            self.assertEqual(site_release.resolve_git_ssh_proxy(), ('http', '127.0.0.1', 2087))
        with mock.patch.dict(os.environ, {'DEPLOY_GIT_SSH_PROXY': 'http://bad host:1087'}, clear=True):
            self.assertIsNone(site_release.resolve_git_ssh_proxy())

    @unittest.skipUnless(shutil.which('node'), '当前环境未安装 node，跳过隧道实测')
    def test_node_http_connect_tunnel_normal_and_coalesced(self):
        """真实启动 node 运行 _SSH_PROXY_JS，验证 HTTP CONNECT 普通转发与同帧粘包转发。"""
        echo_srv, echo_port, echo_stop = _start_echo_server()
        try:
            for coalesce in (False, True):
                proxy_srv, proxy_port, proxy_stop, targets = _start_http_connect_proxy('ok', coalesce_banner=coalesce)
                try:
                    with tempfile.TemporaryDirectory() as tmp:
                        js_path = Path(tmp) / 'ssh-proxy.js'
                        js_path.write_text(site_release._SSH_PROXY_JS, encoding='utf-8')
                        res = subprocess.run(
                            ['node', str(js_path), 'http', '127.0.0.1', str(proxy_port), '127.0.0.1', str(echo_port)],
                            input=b'HELLO-SSH\n',
                            capture_output=True,
                            timeout=10,
                        )
                    self.assertEqual(res.returncode, 0, res.stderr.decode('utf-8', 'replace'))
                    self.assertEqual(res.stdout, b'SSH-2.0-MockGitHub\r\nECHO:HELLO-SSH\n')
                    self.assertEqual(targets, [f'127.0.0.1:{echo_port}'])
                finally:
                    proxy_stop.set()
                    proxy_srv.close()
        finally:
            echo_stop.set()
            echo_srv.close()

    @unittest.skipUnless(shutil.which('node'), '当前环境未安装 node，跳过隧道实测')
    def test_node_http_connect_handles_reject_and_early_eof(self):
        """代理返回 502 或提前断开时，node 隧道脚本应立刻以非 0 退出。"""
        for mode, expect_text in (('reject', '502'), ('eof', 'closed before tunnel')):
            proxy_srv, proxy_port, proxy_stop, _ = _start_http_connect_proxy(mode)
            try:
                with tempfile.TemporaryDirectory() as tmp:
                    js_path = Path(tmp) / 'ssh-proxy.js'
                    js_path.write_text(site_release._SSH_PROXY_JS, encoding='utf-8')
                    res = subprocess.run(
                        ['node', str(js_path), 'http', '127.0.0.1', str(proxy_port), 'github.com', '22'],
                        input=b'',
                        capture_output=True,
                        timeout=10,
                    )
                self.assertNotEqual(res.returncode, 0)
                self.assertIn(expect_text, res.stderr.decode('utf-8', 'replace'))
            finally:
                proxy_stop.set()
                proxy_srv.close()

    @unittest.skipUnless(shutil.which('node'), '当前环境未安装 node，跳过隧道实测')
    def test_node_socks5_tunnel_real_roundtrip(self):
        """真实启动 node 运行 _SSH_PROXY_JS，验证 SOCKS5 隧道双向转发。"""
        echo_srv, echo_port, echo_stop = _start_echo_server()
        proxy_srv, proxy_port, proxy_stop = _start_socks5_proxy()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                js_path = Path(tmp) / 'ssh-proxy.js'
                js_path.write_text(site_release._SSH_PROXY_JS, encoding='utf-8')
                res = subprocess.run(
                    ['node', str(js_path), 'socks5', '127.0.0.1', str(proxy_port), '127.0.0.1', str(echo_port)],
                    input=b'PING-SOCKS5\n',
                    capture_output=True,
                    timeout=10,
                )
            self.assertEqual(res.returncode, 0, res.stderr.decode('utf-8', 'replace'))
            self.assertEqual(res.stdout, b'SSH-2.0-MockGitHub\r\nECHO:PING-SOCKS5\n')
        finally:
            proxy_stop.set()
            proxy_srv.close()
            echo_stop.set()
            echo_srv.close()

    def test_source_uses_xray_proxy_first_and_falls_back_to_direct(self):
        """Xray 代理可达时前两次经代理拉取，连续失败后第三次自动回退 SSH 直连并解包成功。"""
        configs = []
        logs = []
        revision_hex = 'a' * 40

        with tempfile.TemporaryDirectory() as root_tmp:
            builds = Path(root_tmp)
            work = builds / '.deploy-proxytest'
            work.mkdir()

            def write_fake_archive():
                (work / 'revision').write_text(revision_hex + '\n', encoding='utf-8')
                with tarfile.open(work / 'source.tgz', 'w:gz') as tar:
                    info = tarfile.TarInfo('source/VERSION')
                    data = b'1.7.1\n'
                    info.size = len(data)
                    info.mode = 0o644
                    tar.addfile(info, io.BytesIO(data))

            class FakeDocker:
                def __init__(self):
                    self.attempt = 0

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def post(self, path, **kwargs):
                    if path == '/containers/create':
                        self.attempt += 1
                        configs.append(kwargs['json'])
                        return httpx.Response(
                            201,
                            json={'Id': f'cid-{self.attempt}'},
                            request=httpx.Request('POST', 'http://docker' + path),
                        )
                    if path.endswith('/start'):
                        return httpx.Response(204, request=httpx.Request('POST', 'http://docker' + path))
                    if path.endswith('/wait'):
                        if self.attempt < 3:
                            return httpx.Response(200, json={'StatusCode': 128}, request=httpx.Request('POST', 'http://docker' + path))
                        write_fake_archive()
                        return httpx.Response(200, json={'StatusCode': 0}, request=httpx.Request('POST', 'http://docker' + path))
                    raise AssertionError(path)

                def get(self, path, **kwargs):
                    payload = b'ssh-proxy: proxy rejected: HTTP/1.1 502 Bad Gateway\n'
                    frame = bytes([2, 0, 0, 0]) + len(payload).to_bytes(4, 'big') + payload
                    return httpx.Response(200, content=frame, request=httpx.Request('GET', 'http://docker' + path))

                def delete(self, path, **kwargs):
                    return httpx.Response(204, request=httpx.Request('DELETE', 'http://docker' + path))

            with mock.patch('app.site_release.Path', side_effect=lambda p: builds if p == '/builds' else Path(p)), \
                 mock.patch('app.site_release.resolve_git_ssh_proxy', return_value=('http', '127.0.0.1', 1087)), \
                 mock.patch('app.site_release.is_proxy_reachable', return_value=True), \
                 mock.patch('app.site_release.httpx.Client', return_value=FakeDocker()):
                rev = site_release.source('apiserver', work, log=logs.append)

            self.assertEqual(rev, revision_hex)
            self.assertEqual((work / 'src/VERSION').read_text(encoding='utf-8'), '1.7.1\n')
            self.assertEqual(len(configs), 3)
            # 前两次经 Xray 代理，第三次自动回退直连
            for cfg in configs[:2]:
                env_map = dict(item.split('=', 1) for item in cfg['Env'])
                self.assertIn('ProxyCommand="node /tmp/ssh-proxy.js http 127.0.0.1 1087 %h %p"', env_map['GIT_SSH_COMMAND'])
                self.assertIn('SSH_PROXY_SCRIPT', env_map)
            direct_env = dict(item.split('=', 1) for item in configs[2]['Env'])
            self.assertNotIn('ProxyCommand', direct_env['GIT_SSH_COMMAND'])
            self.assertNotIn('SSH_PROXY_SCRIPT', direct_env)
            self.assertTrue(any('经 Xray 代理' in line for line in logs))
            self.assertTrue(any('502 Bad Gateway' in line for line in logs))
            self.assertTrue(any('SSH 直连' in line for line in logs))

    def test_source_skips_proxy_when_xray_port_unreachable(self):
        """本机 Xray 代理未监听时跳过代理直接 SSH 直连。"""
        with mock.patch('app.site_release.resolve_git_ssh_proxy', return_value=('http', '127.0.0.1', 1087)), \
             mock.patch('app.site_release.is_proxy_reachable', return_value=False):
            plan = site_release._plan_source_attempts()
        self.assertEqual(plan, [None, None, None])


if __name__ == '__main__':
    unittest.main()
