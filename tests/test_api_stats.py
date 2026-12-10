"""验证接口访问统计中间件、总览、排行（含零访问）与趋势接口。"""
from datetime import date
import sys
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'services/api'))

from app import api_stats
from app.main import app


class ApiStatsTests(unittest.TestCase):
    """覆盖访问计数、零访问展示、日期与分页校验。"""

    def test_overview_ranking_and_trend_with_zero_apis(self):
        counts = {
            ('GET', '/health/live'): 15,
            ('GET', '/api/v1/system/metrics'): 3,
        }
        days = {'2026-12-10': 18}
        client = TestClient(app)

        with mock.patch('app.api_stats.record_visit') as rec, \
             mock.patch('app.api_stats.query_counts_by_route', return_value=counts), \
             mock.patch('app.api_stats.query_counts_by_day', return_value=days), \
             mock.patch('app.api_stats.beijing_today', return_value=date(2026, 12, 10)):
            r_ov = client.get('/stats/api/overview?startDate=2026-12-09&endDate=2026-12-10')
            self.assertEqual(r_ov.status_code, 200)
            ov = r_ov.json()
            self.assertEqual(ov['totalCount'], 18)
            self.assertEqual(ov['apiCount'], 2)
            self.assertGreater(ov['totalApiCount'], 2)
            self.assertEqual(ov['zeroApiCount'], ov['totalApiCount'] - 2)
            self.assertTrue(rec.called)

            r_rank = client.get('/stats/api/ranking?startDate=2026-12-09&endDate=2026-12-10&size=100')
            self.assertEqual(r_rank.status_code, 200)
            rows = r_rank.json()
            self.assertEqual(rows[0], {'method': 'GET', 'path': '/health/live', 'count': 15})
            self.assertTrue(any(item['count'] == 0 for item in rows))

            r_zero = client.get('/stats/api/ranking?startDate=2026-12-09&endDate=2026-12-10&onlyZero=true&size=100')
            self.assertEqual(r_zero.status_code, 200)
            zero_rows = r_zero.json()
            self.assertGreater(len(zero_rows), 0)
            self.assertTrue(all(item['count'] == 0 for item in zero_rows))

            r_nonzero = client.get('/stats/api/ranking?startDate=2026-12-09&endDate=2026-12-10&includeZero=false')
            self.assertEqual(r_nonzero.status_code, 200)
            self.assertEqual(len(r_nonzero.json()), 2)

            r_trend = client.get('/stats/api/trend?startDate=2026-12-09&endDate=2026-12-10')
            self.assertEqual(r_trend.status_code, 200)
            self.assertEqual(r_trend.json(), [
                {'date': '2026-12-09', 'count': 0},
                {'date': '2026-12-10', 'count': 18},
            ])

            # 非法日期、起止倒置、非法分页均返回 400
            self.assertEqual(client.get('/stats/api/overview?startDate=2026-12-11&endDate=2026-12-10').status_code, 400)
            self.assertEqual(client.get('/stats/api/overview?startDate=bad-date').status_code, 400)
            self.assertEqual(client.get('/stats/api/ranking?page=0').status_code, 400)
            self.assertEqual(client.get('/stats/api/ranking?size=101').status_code, 400)


if __name__ == '__main__':
    unittest.main()
