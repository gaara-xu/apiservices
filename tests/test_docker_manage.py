"""验证 /docker/ 容器与镜像管理接口及安全保护。"""
import sys
import unittest
from pathlib import Path
from unittest import mock

import httpx
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'services/api'))

from app.main import app


def make_client(handler):
    """使用 httpx.MockTransport 构造模拟 Docker 客户端。"""
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url='http://docker')


class DockerManageTests(unittest.TestCase):
    """覆盖容器与镜像查询、启停、删除与重命名接口。"""

    def test_list_containers_and_images(self):
        """应正确格式化容器与镜像列表。"""
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == '/containers/json':
                return httpx.Response(200, json=[{
                    'Id': 'abcdef1234567890',
                    'Names': ['/node2'],
                    'Image': 'node:20',
                    'ImageID': 'sha256:1111222233334444',
                    'State': 'running',
                    'Status': 'Up 3 days',
                    'Created': 1700000000,
                    'Ports': [],
                }])
            if request.url.path == '/images/json':
                return httpx.Response(200, json=[{
                    'Id': 'sha256:aaaa1111bbbb2222',
                    'RepoTags': ['node:20'],
                    'Size': 123456,
                    'Created': 1700000000,
                }])
            return httpx.Response(404)

        client = TestClient(app)
        with mock.patch('app.docker_manage.docker_client', side_effect=lambda timeout=30.0: make_client(handler)):
            r1 = client.get('/docker/containers')
            r2 = client.get('/docker/images')
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r1.json()['containers'][0]['names'], ['node2'])
        self.assertEqual(r1.json()['containers'][0]['id'], 'abcdef123456')
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.json()['images'][0]['id'], 'aaaa1111bbbb')
        self.assertEqual(r2.json()['images'][0]['repo_tags'], ['node:20'])

    def test_start_and_stop_container_with_self_protection(self):
        """启停容器应正确处理状态码，并阻止停止 apiserver 自身。"""
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == '/containers/node2/start':
                return httpx.Response(204)
            if request.url.path == '/containers/apiserver/json':
                return httpx.Response(200, json={'Name': '/apiserver'})
            if request.url.path == '/containers/node2/json':
                return httpx.Response(200, json={'Name': '/node2'})
            if request.url.path == '/containers/node2/stop':
                return httpx.Response(304)
            return httpx.Response(404)

        client = TestClient(app)
        with mock.patch('app.docker_manage.docker_client', side_effect=lambda timeout=30.0: make_client(handler)):
            r_start = client.post('/docker/containers/node2/start')
            r_stop_self = client.post('/docker/containers/apiserver/stop')
            r_stop_other = client.post('/docker/containers/node2/stop')
        self.assertEqual(r_start.status_code, 200)
        self.assertFalse(r_start.json()['already_running'])
        self.assertEqual(r_stop_self.status_code, 409)
        self.assertEqual(r_stop_other.status_code, 200)
        self.assertTrue(r_stop_other.json()['already_stopped'])

    def test_rename_and_delete_image_with_base_protection(self):
        """镜像重命名应打标并移除旧标，删除应保护 python 基础镜像。"""
        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == 'POST' and request.url.path == '/images/demo:1.0/tag':
                return httpx.Response(201)
            if request.method == 'DELETE' and request.url.path == '/images/demo:1.0':
                return httpx.Response(200, json=[{'Untagged': 'demo:1.0'}])
            if request.method == 'GET' and request.url.path == '/images/python:3.10-slim-bullseye/json':
                return httpx.Response(200, json={'RepoTags': ['python:3.10-slim-bullseye']})
            if request.method == 'GET' and request.url.path == '/images/demo:2.0/json':
                return httpx.Response(200, json={'RepoTags': ['demo:2.0']})
            if request.method == 'DELETE' and request.url.path == '/images/demo:2.0':
                return httpx.Response(200, json=[{'Untagged': 'demo:2.0'}])
            return httpx.Response(404)

        client = TestClient(app)
        with mock.patch('app.docker_manage.docker_client', side_effect=lambda timeout=30.0: make_client(handler)):
            r_rename = client.post('/docker/images/rename', json={
                'source': 'demo:1.0', 'repo': 'demo', 'tag': '2.0', 'remove_old_tag': True
            })
            r_del_base = client.delete('/docker/images/python:3.10-slim-bullseye')
            r_del_ok = client.delete('/docker/images/demo:2.0')
        self.assertEqual(r_rename.status_code, 200)
        self.assertEqual(r_rename.json(), {'source': 'demo:1.0', 'new_tag': 'demo:2.0', 'removed_old_tag': True})
        self.assertEqual(r_del_base.status_code, 409)
        self.assertEqual(r_del_ok.status_code, 200)


if __name__ == '__main__':
    unittest.main()
