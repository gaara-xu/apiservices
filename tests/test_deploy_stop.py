"""验证部署停止接口、内存停止控制器及四类项目的中止与回滚清理逻辑。"""
import asyncio
from contextlib import contextmanager
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

import httpx
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'services/api'))

from app import deploy_stop, java_release, self_release, site_release
from app.deploy_stop import DeployAbortManager, DeployCancelled
from app.main import app


class FakeDeployCursor:
    """模拟部署表事务游标，覆盖停止接口、SSE 流及启动恢复查询。"""

    def __init__(self, jobs, logs):
        self.jobs = jobs
        self.logs = logs
        self._one = None
        self._all = []
        self.rowcount = 0

    def execute(self, sql, params=()):
        """根据归一化 SQL 在内存数据结构上模拟事务操作。"""
        q = ' '.join(sql.split())
        if q.startswith('SELECT id,project,state FROM frontend_deploy_jobs WHERE id=%s'):
            job = self.jobs.get(params[0])
            self._one = dict(job) if job else None
        elif q.startswith('SELECT id,project,state FROM frontend_deploy_jobs WHERE active_project=%s'):
            found = next((dict(j) for j in self.jobs.values() if j.get('active_project') == params[0]), None)
            self._one = found
        elif q.startswith('SELECT id,project,state,revision,created_at,finished_at FROM frontend_deploy_jobs WHERE id=%s'):
            job = self.jobs.get(params[0])
            self._one = dict(job) if job else None
        elif q.startswith('SELECT state FROM frontend_deploy_jobs WHERE id=%s'):
            job = self.jobs.get(params[0])
            self._one = {'state': job['state']} if job else None
        elif q.startswith("UPDATE frontend_deploy_jobs SET state='stopped',active_project=NULL,finished_at=NOW() WHERE id=%s"):
            job = self.jobs[params[0]]
            job['state'] = 'stopped'
            job['active_project'] = None
            job['finished_at'] = '2026-12-13 21:00:00'
            self.rowcount = 1
        elif q.startswith("UPDATE frontend_deploy_jobs SET state='stopping' WHERE id=%s"):
            self.jobs[params[0]]['state'] = 'stopping'
            self.rowcount = 1
        elif q.startswith('INSERT INTO frontend_deploy_logs(job_id,line) VALUES(%s,%s)'):
            next_id = (self.logs[-1]['id'] + 1) if self.logs else 1
            self.logs.append({'id': next_id, 'job_id': params[0], 'line': params[1]})
            self.rowcount = 1
        elif q.startswith('SELECT id,line FROM frontend_deploy_logs WHERE job_id=%s AND id>%s'):
            self._all = [
                {'id': item['id'], 'line': item['line']}
                for item in self.logs
                if item['job_id'] == params[0] and item['id'] > params[1]
            ]
        elif q.startswith("UPDATE frontend_deploy_jobs SET state='failed',active_project=NULL,finished_at=NOW() WHERE state='running' AND project!='apiserver'"):
            for job in self.jobs.values():
                if job['state'] == 'running' and job['project'] != 'apiserver':
                    job['state'] = 'failed'
                    job['active_project'] = None
        elif q.startswith("UPDATE frontend_deploy_jobs SET state='stopped',active_project=NULL,finished_at=NOW() WHERE state='stopping' AND project!='apiserver'"):
            for job in self.jobs.values():
                if job['state'] == 'stopping' and job['project'] != 'apiserver':
                    job['state'] = 'stopped'
                    job['active_project'] = None
        elif q.startswith("SELECT id,state FROM frontend_deploy_jobs WHERE project='apiserver' AND state IN ('running','stopping')"):
            self._all = [
                {'id': j['id'], 'state': j['state']}
                for j in self.jobs.values()
                if j['project'] == 'apiserver' and j['state'] in ('running', 'stopping')
            ]
        elif q.startswith('UPDATE frontend_deploy_jobs SET state=%s,active_project=NULL,finished_at=NOW() WHERE id=%s'):
            job = self.jobs[params[1]]
            job['state'] = params[0]
            job['active_project'] = None
        elif q.startswith('SELECT DISTINCT project FROM frontend_deploy_jobs'):
            self._all = [{'project': p} for p in sorted({j['project'] for j in self.jobs.values()})]
        elif q.startswith('SELECT id FROM frontend_deploy_jobs WHERE project=%s ORDER BY id DESC LIMIT 1 OFFSET %s'):
            self._one = None

    def fetchone(self):
        return self._one

    def fetchall(self):
        return self._all


class DeployStopApiTests(unittest.TestCase):
    """验证 /deploy/jobs/{id}/stop、/deploy/projects/{project}/stop 及 SSE 终态。"""

    def _make_tx(self, jobs, logs):
        """构造共享内存状态的事务上下文工厂。"""
        @contextmanager
        def fake_tx():
            yield FakeDeployCursor(jobs, logs)
        return fake_tx

    def test_stop_job_all_state_transitions(self):
        """覆盖 queued/running/stopping/stopped/succeeded/failed 与 404 停止分支。"""
        jobs = {
            1: {'id': 1, 'project': 'adminpage', 'active_project': 'adminpage', 'state': 'queued'},
            2: {'id': 2, 'project': 'hman', 'active_project': 'hman', 'state': 'running'},
            3: {'id': 3, 'project': 'destiny', 'active_project': 'destiny', 'state': 'stopping'},
            4: {'id': 4, 'project': 'apiserver', 'active_project': None, 'state': 'stopped'},
            5: {'id': 5, 'project': 'adminpage', 'active_project': None, 'state': 'succeeded'},
            6: {'id': 6, 'project': 'adminpage', 'active_project': None, 'state': 'failed'},
        }
        logs = []
        client = TestClient(app)
        with mock.patch('app.frontend_deploy.transaction', self._make_tx(jobs, logs)), \
             mock.patch.object(deploy_stop.ACTIVE_JOBS, 'trigger_abort') as mock_abort:
            r_queued = client.post('/deploy/jobs/1/stop')
            r_running = client.post('/deploy/jobs/2/stop')
            r_stopping = client.post('/deploy/jobs/3/stop')
            r_stopped = client.post('/deploy/jobs/4/stop')
            r_succeeded = client.post('/deploy/jobs/5/stop')
            r_failed = client.post('/deploy/jobs/6/stop')
            r_missing = client.post('/deploy/jobs/999/stop')

        self.assertEqual(r_queued.status_code, 200)
        self.assertEqual(r_queued.json(), {'job_id': 1, 'project': 'adminpage', 'state': 'stopped', 'already_stopped': False})
        self.assertIsNone(jobs[1]['active_project'])

        self.assertEqual(r_running.status_code, 202)
        self.assertEqual(r_running.json(), {'job_id': 2, 'project': 'hman', 'state': 'stopping', 'already_stopped': False})
        self.assertEqual(jobs[2]['state'], 'stopping')
        self.assertEqual(jobs[2]['active_project'], 'hman')

        self.assertEqual(r_stopping.status_code, 202)
        self.assertEqual(r_stopping.json(), {'job_id': 3, 'project': 'destiny', 'state': 'stopping', 'already_stopped': False})

        self.assertEqual(r_stopped.status_code, 200)
        self.assertEqual(r_stopped.json(), {'job_id': 4, 'project': 'apiserver', 'state': 'stopped', 'already_stopped': True})

        self.assertEqual(r_succeeded.status_code, 409)
        self.assertEqual(r_failed.status_code, 409)
        self.assertEqual(r_missing.status_code, 404)

        mock_abort.assert_has_calls([mock.call(2, 'hman'), mock.call(3, 'destiny')])
        self.assertEqual(mock_abort.call_count, 2)
        self.assertTrue(any(item['job_id'] == 1 and '停止排队' in item['line'] for item in logs))
        self.assertTrue(any(item['job_id'] == 2 and '收到停止部署请求' in item['line'] for item in logs))

    def test_stop_by_project(self):
        """按项目标识停止活动任务，无活动任务时返回 409。"""
        jobs = {
            10: {'id': 10, 'project': 'adminpage', 'active_project': 'adminpage', 'state': 'queued'},
            11: {'id': 11, 'project': 'apiserver', 'active_project': 'apiserver', 'state': 'running'},
            12: {'id': 12, 'project': 'hman', 'active_project': None, 'state': 'succeeded'},
        }
        logs = []
        client = TestClient(app)
        with mock.patch('app.frontend_deploy.transaction', self._make_tx(jobs, logs)), \
             mock.patch.object(deploy_stop.ACTIVE_JOBS, 'trigger_abort') as mock_abort:
            r_admin = client.post('/deploy/projects/adminpage/stop')
            r_api = client.post('/deploy/projects/apiserver/stop')
            r_idle = client.post('/deploy/projects/hman/stop')

        self.assertEqual(r_admin.status_code, 200)
        self.assertEqual(r_admin.json()['state'], 'stopped')
        self.assertEqual(r_api.status_code, 202)
        self.assertEqual(r_api.json()['state'], 'stopping')
        self.assertEqual(r_idle.status_code, 409)
        mock_abort.assert_called_once_with(11, 'apiserver')

    def test_sse_stream_closes_on_stopped_state(self):
        """SSE 日志流在任务转为 stopped 终态时推送 done 事件并正常关闭。"""
        jobs = {
            20: {
                'id': 20, 'project': 'adminpage', 'active_project': None,
                'state': 'stopped', 'revision': None,
                'created_at': '2026-12-13 21:00:00', 'finished_at': '2026-12-13 21:00:02',
            }
        }
        logs = [{'id': 1, 'job_id': 20, 'line': '用户已手动停止排队中的部署任务'}]
        client = TestClient(app)
        with mock.patch('app.frontend_deploy.transaction', self._make_tx(jobs, logs)):
            resp = client.get('/deploy/jobs/20/stream')
        self.assertEqual(resp.status_code, 200)
        self.assertIn('event: log', resp.text)
        self.assertIn('event: done', resp.text)
        self.assertIn('"state": "stopped"', resp.text)


class DeployAbortManagerTests(unittest.TestCase):
    """验证内存取消管理器的资源登记、竞态防护与清理动作。"""

    def test_abort_removes_containers_and_kills_node2_tree(self):
        """中止运行中任务时强删已登记容器并终止 node2 进程树。"""
        mgr = DeployAbortManager()
        mgr.register_job(101, 'adminpage')
        mgr.add_container(101, 'cid-git-1')
        mgr.set_node2_pid_file(101, '/app/.deploy-abc/npm.pid')

        with mock.patch('app.deploy_stop.force_remove_container') as mock_rm, \
             mock.patch('app.deploy_stop.kill_node2_process_tree') as mock_kill:
            mgr.abort_now(101, 'adminpage')

        self.assertTrue(mgr.is_cancelled(101))
        mock_rm.assert_called_once_with('cid-git-1')
        mock_kill.assert_called_once_with('/app/.deploy-abc/npm.pid')
        mgr.unregister_job(101)
        self.assertFalse(mgr.is_cancelled(101))

    def test_add_container_after_early_abort_forces_immediate_cleanup(self):
        """若在登记容器前就已触发停止，add_container 应立刻强删容器并抛 DeployCancelled。"""
        mgr = DeployAbortManager()
        mgr.mark_stopping(102, 'destiny')
        mgr.register_job(102, 'destiny')
        with mock.patch('app.deploy_stop.force_remove_container') as mock_rm:
            with self.assertRaises(DeployCancelled):
                mgr.add_container(102, 'cid-late')
        mock_rm.assert_called_once_with('cid-late')

    def test_abort_apiserver_helper_falls_back_to_stopped_when_helper_gone(self):
        """自部署移交后停止辅助容器，若辅助容器退出后 DB 仍为 stopping 则兜底写回 stopped。"""
        mgr = DeployAbortManager()
        with mock.patch('app.deploy_stop.stop_self_deploy_helper', return_value=True) as mock_stop, \
             mock.patch('app.deploy_stop.finalize_stopping_job_if_needed', return_value=True) as mock_fin:
            mgr.abort_now(103, 'apiserver')
        mock_stop.assert_called_once_with(103)
        mock_fin.assert_called_once()
        self.assertEqual(mock_fin.call_args.args[:2], (103, 'apiserver'))

    def test_kill_node2_rejects_invalid_pid_path(self):
        """非 .deploy- 临时目录下的路径绝不执行 node2 exec。"""
        with mock.patch('app.deploy_stop._docker_client') as mock_docker:
            deploy_stop.kill_node2_process_tree('/etc/passwd')
            deploy_stop.kill_node2_process_tree('')
        mock_docker.assert_not_called()


class ReleaseStagesCancellationTests(unittest.TestCase):
    """验证 Git 取源、node2 npm、Destiny 回滚、自部署信号与 consume/recover 行为。"""

    def tearDown(self):
        deploy_stop.ACTIVE_JOBS._jobs.clear()
        deploy_stop.ACTIVE_JOBS._pending_aborts.clear()

    def test_source_aborts_without_retrying_and_tolerates_404_delete(self):
        """取源容器在 wait 期间被强删时直接抛 DeployCancelled 且不再重试第 2/3 次。"""
        deploy_stop.ACTIVE_JOBS.register_job(201, 'adminpage')
        calls = []

        class FakeDocker:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def post(self, path, **kwargs):
                calls.append(('POST', path))
                if path == '/containers/create':
                    return httpx.Response(201, json={'Id': 'git-cid'}, request=httpx.Request('POST', 'http://docker' + path))
                if path == '/containers/git-cid/start':
                    return httpx.Response(204, request=httpx.Request('POST', 'http://docker' + path))
                if path == '/containers/git-cid/wait':
                    deploy_stop.ACTIVE_JOBS.mark_stopping(201, 'adminpage')
                    return httpx.Response(404, text='no such container', request=httpx.Request('POST', 'http://docker' + path))
                raise AssertionError(path)
            def delete(self, path, **kwargs):
                calls.append(('DELETE', path))
                return httpx.Response(404, request=httpx.Request('DELETE', 'http://docker' + path))

        with mock.patch('app.site_release.httpx.Client', return_value=FakeDocker()):
            with self.assertRaises(DeployCancelled):
                site_release.source('adminpage', Path('/builds/.deploy-test201'), job_id=201)

        self.assertEqual([c for c in calls if c[1] == '/containers/create'], [('POST', '/containers/create')])
        self.assertIn(('DELETE', '/containers/git-cid'), calls)

    def test_npm_records_pid_and_aborts_cleanly_on_cancel(self):
        """node2 npm 命令写出 npm.pid，并在取消时触发进程树终止与抛 DeployCancelled。"""
        deploy_stop.ACTIVE_JOBS.register_job(202, 'adminpage')
        captured_cmd = []
        poll_count = {'n': 0}

        class FakeAsyncDocker:
            async def __aenter__(self):
                return self
            async def __aexit__(self, *args):
                return False
            async def post(self, path, **kwargs):
                if path == '/containers/node2/exec':
                    captured_cmd.append(kwargs['json']['Cmd'])
                    return httpx.Response(201, json={'Id': 'exec-1'}, request=httpx.Request('POST', 'http://docker' + path))
                return httpx.Response(200, request=httpx.Request('POST', 'http://docker' + path))
            async def get(self, path, **kwargs):
                poll_count['n'] += 1
                if poll_count['n'] == 1:
                    deploy_stop.ACTIVE_JOBS.mark_stopping(202, 'adminpage')
                    return httpx.Response(200, json={'Running': True, 'ExitCode': 0}, request=httpx.Request('GET', 'http://docker' + path))
                return httpx.Response(200, json={'Running': False, 'ExitCode': 143}, request=httpx.Request('GET', 'http://docker' + path))

        with tempfile.TemporaryDirectory(prefix='.deploy-npm-') as tmp:
            work = Path(tmp)
            with mock.patch('app.site_release.os.chown'), \
                 mock.patch('app.site_release.httpx.AsyncClient', return_value=FakeAsyncDocker()), \
                 mock.patch('app.site_release.kill_node2_process_tree') as mock_kill, \
                 mock.patch('app.site_release.log_line', new=mock.AsyncMock()):
                with self.assertRaises(DeployCancelled):
                    asyncio.run(site_release.npm(work, 202, ['run', 'build']))

        self.assertIn('echo $$ > ../npm.pid', captured_cmd[0][2])
        mock_kill.assert_called_once()
        self.assertTrue(mock_kill.call_args.args[0].endswith('/npm.pid'))

    def test_java_release_rolls_back_manhua_and_cleans_images_on_cancel(self):
        """Destiny 在就绪验收期被停止时，强制删除候选容器、恢复旧 manhua 并清理临时镜像。"""
        deploy_stop.ACTIVE_JOBS.register_job(203, 'destiny')
        actions = []

        class FakeJavaDocker:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def request(self, method, path, **kwargs):
                actions.append((method, path, kwargs.get('params')))
                if path == '/containers/manhua/json':
                    return httpx.Response(200, json={'Id': 'old-cid', 'Image': 'img-old', 'State': {'Running': True}}, request=httpx.Request(method, 'http://docker' + path))
                if path == '/images/manhua:latest/json':
                    return httpx.Response(200, json={'Id': 'img-old'}, request=httpx.Request(method, 'http://docker' + path))
                if path == '/images/json':
                    return httpx.Response(200, json=[], request=httpx.Request(method, 'http://docker' + path))
                if path == '/containers/create':
                    return httpx.Response(201, json={'Id': 'cand-cid'}, request=httpx.Request(method, 'http://docker' + path))
                return httpx.Response(204, request=httpx.Request(method, 'http://docker' + path))
            def delete(self, path, **kwargs):
                actions.append(('DELETE', path, kwargs.get('params')))
                return httpx.Response(204, request=httpx.Request('DELETE', 'http://docker' + path))
            def post(self, path, **kwargs):
                actions.append(('POST', path, kwargs.get('params')))
                return httpx.Response(200, json={}, request=httpx.Request('POST', 'http://docker' + path))

        def cancel_during_ready(_client, _cid, job_id=None):
            deploy_stop.ACTIVE_JOBS.mark_stopping(job_id, 'destiny')
            deploy_stop.ACTIVE_JOBS.check_cancelled(job_id)

        with tempfile.TemporaryDirectory(prefix='.deploy-java-') as tmp:
            work = Path(tmp)
            with mock.patch('app.java_release.httpx.Client', return_value=FakeJavaDocker()), \
                 mock.patch('app.java_release.compile_jar'), \
                 mock.patch('app.java_release.build_image'), \
                 mock.patch('app.java_release.ready', side_effect=cancel_during_ready), \
                 mock.patch('app.java_release.query'):
                with self.assertRaises(DeployCancelled):
                    java_release.release(work, 203, 'a' * 40)

        self.assertIn(('DELETE', '/containers/cand-cid', {'force': 1}), actions)
        self.assertIn(('POST', '/containers/old-cid/rename', {'name': 'manhua'}), actions)
        self.assertIn(('POST', '/containers/old-cid/start', None), actions)
        self.assertIn(('DELETE', '/images/manhua:deploy-203', None), actions)

    def test_self_release_helper_forwards_sigterm_and_finishes_stopped(self):
        """apiserver 辅助容器收到 SIGTERM 后转发给独立进程组的 build.sh 并将终态记为 stopped。"""
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / 'build.sh'
            script.write_text(
                '#!/usr/bin/env bash\n'
                'trap "echo cleanup_done; exit 143" TERM\n'
                'echo helper_ready\n'
                'sleep 10 &\n'
                'wait $!\n',
                encoding='utf-8',
            )
            script.chmod(0o755)
            logged = []
            ready_event = threading.Event()

            def fake_log(job_id, line):
                logged.append(line.strip())
                if 'helper_ready' in line:
                    ready_event.set()

            def send_term_when_ready():
                ready_event.wait(timeout=5)
                time.sleep(0.1)
                os.kill(os.getpid(), signal.SIGTERM)

            sender = threading.Thread(target=send_term_when_ready, daemon=True)
            sender.start()

            env = {'SELF_JOB_ID': '204', 'SELF_VERSION': '1.7.0'}
            with mock.patch.dict(os.environ, env, clear=False), \
                 mock.patch.object(self_release, 'HOST_SOURCE', tmp), \
                 mock.patch.object(self_release, '_log', side_effect=fake_log), \
                 mock.patch.object(self_release, 'finish_job') as mock_finish:
                code = self_release._run_helper()

            sender.join(timeout=2)

        self.assertEqual(code, 1)
        mock_finish.assert_called_once_with(204, 'apiserver', 'stopped')
        self.assertTrue(any('cleanup_done' in line for line in logged))
        self.assertTrue(any('已停止并完成清理' in line for line in logged))

    def test_java_compile_jar_and_build_image_cancel(self):
        """Destiny 在 Maven 编译和镜像构建流中收到停止信号时立即中止，且容忍 404 清理。"""
        deploy_stop.ACTIVE_JOBS.register_job(206, 'destiny')

        class FakeCompileDocker:
            def __init__(self):
                self.deleted = []
            def request(self, method, path, **kwargs):
                if path == '/containers/create':
                    return httpx.Response(201, json={'Id': 'mvn-cid'}, request=httpx.Request(method, 'http://docker' + path))
                return httpx.Response(204, request=httpx.Request(method, 'http://docker' + path))
            @contextmanager
            def stream(self, method, path, **kwargs):
                class Res:
                    def raise_for_status(self):
                        pass
                    def iter_lines(self):
                        yield '[INFO] compiling...'
                        deploy_stop.ACTIVE_JOBS.mark_stopping(206, 'destiny')
                        yield '[INFO] should stop here'
                yield Res()
            def delete(self, path, **kwargs):
                self.deleted.append(path)
                return httpx.Response(404, request=httpx.Request('DELETE', 'http://docker' + path))

        docker = FakeCompileDocker()
        logs = []
        with tempfile.TemporaryDirectory(prefix='.deploy-mvn-') as tmp:
            with self.assertRaises(DeployCancelled):
                java_release.compile_jar(docker, Path(tmp), logs.append, job_id=206)
        self.assertEqual(logs, ['[INFO] compiling...'])
        self.assertEqual(docker.deleted, ['/containers/mvn-cid'])

        deploy_stop.ACTIVE_JOBS.unregister_job(206)
        deploy_stop.ACTIVE_JOBS.register_job(207, 'destiny')

        class FakeBuildDocker:
            @contextmanager
            def stream(self, method, path, **kwargs):
                class Res:
                    def raise_for_status(self):
                        pass
                    def iter_lines(self):
                        yield json.dumps({'stream': 'Step 1/2'})
                        deploy_stop.ACTIVE_JOBS.mark_stopping(207, 'destiny')
                        yield json.dumps({'stream': 'Step 2/2'})
                yield Res()

        with tempfile.TemporaryDirectory(prefix='.deploy-img-') as tmp:
            work = Path(tmp)
            (work / 'src/target').mkdir(parents=True)
            (work / 'src/Dockerfile').write_text('FROM scratch\n', encoding='utf-8')
            (work / 'src/target/Destiny-1.0.jar').write_bytes(b'jar')
            img_logs = []
            with self.assertRaises(DeployCancelled):
                java_release.build_image(FakeBuildDocker(), work, 'manhua:deploy-207', img_logs.append, job_id=207)
            self.assertEqual(img_logs, ['Step 1/2'])

    def test_spawn_self_release_deletes_created_helper_if_cancelled_before_start(self):
        """apiserver 辅助容器创建后、启动前若检测到已取消，应立即删除容器而不启动。"""
        deploy_stop.ACTIVE_JOBS.register_job(208, 'apiserver')
        calls = []

        class FakeSelfDocker:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def get(self, path, **kwargs):
                if path == '/containers/apiserver/json':
                    return httpx.Response(200, json={'Image': 'apiserver:1.6.0'}, request=httpx.Request('GET', 'http://docker' + path))
                return httpx.Response(404, request=httpx.Request('GET', 'http://docker' + path))
            def post(self, path, **kwargs):
                calls.append(('POST', path))
                if path == '/containers/create':
                    deploy_stop.ACTIVE_JOBS.mark_stopping(208, 'apiserver')
                    return httpx.Response(201, json={'Id': 'helper-208'}, request=httpx.Request('POST', 'http://docker' + path))
                return httpx.Response(204, request=httpx.Request('POST', 'http://docker' + path))
            def delete(self, path, **kwargs):
                calls.append(('DELETE', path))
                return httpx.Response(204, request=httpx.Request('DELETE', 'http://docker' + path))

        with tempfile.TemporaryDirectory(prefix='.deploy-self-') as tmp:
            work = Path(tmp)
            (work / 'src').mkdir()
            (work / 'src/VERSION').write_text('1.7.0\n', encoding='utf-8')
            with mock.patch('app.self_release.sync_source_tree'), \
                 mock.patch('app.self_release.httpx.Client', return_value=FakeSelfDocker()):
                with self.assertRaises(DeployCancelled):
                    self_release.spawn_self_release(work, 208, 'b' * 40)

        self.assertIn(('DELETE', '/containers/helper-208'), calls)
        self.assertNotIn(('POST', '/containers/helper-208/start'), calls)

    def test_consume_marks_stopped_and_skips_failure_voice_alert(self):
        """consume 捕获 DeployCancelled 后更新终态为 stopped，且不触发故障语音报警。"""
        rows = [{'id': 205, 'project': 'adminpage'}, None]

        def fake_claim():
            item = rows.pop(0) if rows else None
            if item is None:
                raise asyncio.CancelledError()
            return item

        async def fake_run(_row):
            raise DeployCancelled('部署任务已停止')

        with mock.patch('app.site_release.recover_jobs'), \
             mock.patch('app.site_release.cleanup_old_apiserver_images', new=mock.AsyncMock()), \
             mock.patch('app.site_release.claim', side_effect=fake_claim), \
             mock.patch('app.site_release.run', side_effect=fake_run), \
             mock.patch('app.site_release.log_line', new=mock.AsyncMock()), \
             mock.patch('app.site_release.finish_job') as mock_finish, \
             mock.patch('app.voice_maintenance.dispatch_voice_alert') as mock_voice:
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(site_release.consume())

        mock_finish.assert_called_once_with(205, 'adminpage', 'stopped')
        mock_voice.assert_not_called()

    def test_recover_jobs_handles_stopping_and_exited_self_deploy(self):
        """启动恢复将非自部署 stopping 标为 stopped，并按辅助容器存活状态收尾遗留自部署任务。"""
        jobs = {
            1: {'id': 1, 'project': 'adminpage', 'active_project': 'adminpage', 'state': 'stopping'},
            2: {'id': 2, 'project': 'hman', 'active_project': 'hman', 'state': 'running'},
            3: {'id': 3, 'project': 'apiserver', 'active_project': 'apiserver', 'state': 'stopping'},
            4: {'id': 4, 'project': 'apiserver', 'active_project': 'apiserver', 'state': 'running'},
            5: {'id': 5, 'project': 'apiserver', 'active_project': 'apiserver', 'state': 'running'},
        }
        logs = []

        @contextmanager
        def fake_tx():
            yield FakeDeployCursor(jobs, logs)

        def fake_helper_running(job_id):
            return {3: False, 4: False, 5: True}[job_id]

        with mock.patch('app.site_release.transaction', fake_tx), \
             mock.patch('app.site_release.is_helper_container_running', side_effect=fake_helper_running):
            site_release.recover_jobs()

        self.assertEqual(jobs[1]['state'], 'stopped')
        self.assertIsNone(jobs[1]['active_project'])
        self.assertEqual(jobs[2]['state'], 'failed')
        self.assertEqual(jobs[3]['state'], 'stopped')
        self.assertIsNone(jobs[3]['active_project'])
        self.assertEqual(jobs[4]['state'], 'failed')
        self.assertIsNone(jobs[4]['active_project'])
        self.assertEqual(jobs[5]['state'], 'running')
        self.assertEqual(jobs[5]['active_project'], 'apiserver')


if __name__ == '__main__':
    unittest.main()
