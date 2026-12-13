"""验证前端部署历史与构建日志删除接口。"""
import sys
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'services/api'))

from app.main import app


class FakeCursor:
    """模拟部署表事务游标，验证 SQL 执行顺序与返回值。"""

    def __init__(self, jobs, logs):
        self.jobs = jobs
        self.logs = logs
        self._one = None
        self._all = []
        self.rowcount = 0

    def execute(self, sql, params=()):
        normalized = ' '.join(sql.split())
        if normalized.startswith('SELECT state FROM frontend_deploy_jobs WHERE id=%s'):
            job = self.jobs.get(params[0])
            self._one = {'state': job['state']} if job else None
        elif normalized.startswith('DELETE FROM frontend_deploy_logs WHERE job_id=%s'):
            before = len(self.logs)
            self.logs[:] = [item for item in self.logs if item['job_id'] != params[0]]
            self.rowcount = before - len(self.logs)
        elif normalized.startswith('DELETE FROM frontend_deploy_jobs WHERE id=%s'):
            self.rowcount = 1 if self.jobs.pop(params[0], None) is not None else 0
        elif normalized.startswith("SELECT id FROM frontend_deploy_jobs WHERE project=%s AND state IN ('succeeded','failed','stopped')"):
            self._all = [{'id': jid} for jid, job in self.jobs.items()
                         if job['project'] == params[0] and job['state'] in ('succeeded', 'failed', 'stopped')]
        elif normalized.startswith('DELETE FROM frontend_deploy_logs WHERE job_id IN'):
            ids = set(params)
            before = len(self.logs)
            self.logs[:] = [item for item in self.logs if item['job_id'] not in ids]
            self.rowcount = before - len(self.logs)
        elif normalized.startswith('DELETE FROM frontend_deploy_jobs WHERE id IN'):
            ids = set(params)
            deleted = 0
            for jid in list(ids):
                if self.jobs.pop(jid, None) is not None:
                    deleted += 1
            self.rowcount = deleted

    def fetchone(self):
        return self._one

    def fetchall(self):
        return self._all


class FrontendDeployDeleteTests(unittest.TestCase):
    """覆盖单条删除、进行中保护及按项目清空逻辑。"""

    def test_delete_single_and_clear_project_jobs(self):
        jobs = {
            1: {'project': 'adminpage', 'state': 'succeeded'},
            2: {'project': 'adminpage', 'state': 'running'},
            3: {'project': 'adminpage', 'state': 'failed'},
            4: {'project': 'hman', 'state': 'succeeded'},
            5: {'project': 'adminpage', 'state': 'stopping'},
            6: {'project': 'adminpage', 'state': 'stopped'},
        }
        logs = [
            {'job_id': 1, 'line': 'a'},
            {'job_id': 1, 'line': 'b'},
            {'job_id': 2, 'line': 'c'},
            {'job_id': 3, 'line': 'd'},
            {'job_id': 4, 'line': 'e'},
            {'job_id': 5, 'line': 'f'},
            {'job_id': 6, 'line': 'g'},
        ]

        @contextmanager
        def fake_tx():
            yield FakeCursor(jobs, logs)

        client = TestClient(app)
        with mock.patch('app.frontend_deploy.transaction', fake_tx):
            r_missing = client.delete('/deploy/jobs/999')
            r_running = client.delete('/deploy/jobs/2')
            r_stopping = client.delete('/deploy/jobs/5')
            r_ok = client.delete('/deploy/jobs/1')
            r_clear = client.delete('/deploy/jobs?project=adminpage')

        self.assertEqual(r_missing.status_code, 404)
        self.assertEqual(r_running.status_code, 409)
        self.assertEqual(r_stopping.status_code, 409)
        self.assertEqual(r_ok.status_code, 200)
        self.assertEqual(r_ok.json(), {'deleted_job_id': 1, 'deleted_logs': 2})
        self.assertEqual(r_clear.status_code, 200)
        self.assertEqual(r_clear.json(), {'project': 'adminpage', 'deleted_jobs': 2, 'deleted_logs': 2})
        self.assertEqual(set(jobs.keys()), {2, 4, 5})
        self.assertEqual([item['job_id'] for item in logs], [2, 4, 5])

    def test_trim_history_keeps_recent_three_jobs(self):
        """历史清理按项目找出第三条任务，并按外键依赖顺序删除更早记录。"""
        from app.site_release import trim_history
        cur = mock.Mock()
        cur.fetchone.return_value = {'id':13}
        trim_history(cur,'adminpage')
        select, logs, jobs = cur.execute.call_args_list
        self.assertEqual(select.args[1], ('adminpage',2))
        self.assertIn('ORDER BY id DESC', select.args[0])
        self.assertIn('DELETE FROM frontend_deploy_logs', logs.args[0])
        self.assertIn("'stopped'", logs.args[0])
        self.assertIn('DELETE FROM frontend_deploy_jobs', jobs.args[0])
        self.assertIn("'stopped'", jobs.args[0])
        self.assertEqual(logs.args[1], ('adminpage',13))
        self.assertEqual(jobs.args[1], ('adminpage',13))


if __name__ == '__main__':
    unittest.main()
