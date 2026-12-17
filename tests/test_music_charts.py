"""验证首页音乐排行榜：四榜缓存与种子初始化、刷新失败回退旧缓存、低音质试听与清理、最高品质降级下载。"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'services/api'))

from app import music_charts, music_player
from app.main import app
from tests.test_music_player import FakeMusicDB


class MusicChartsTests(unittest.TestCase):
    """覆盖首页四榜缓存、定时刷新容错、低音质临时试听、临时清理与最高品质自动降级下载。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mp3_root = Path(self.tmp.name) / 'mp3'
        self.state_root = Path(self.tmp.name) / 'source' / 'music'
        self.mp3_root.mkdir(parents=True)
        self.state_root.mkdir(parents=True)
        self.fake_db = FakeMusicDB()
        music_charts._MEMORY_CACHE = None
        self.env_patch = mock.patch.dict(os.environ, {
            'MUSIC_MP3_DIR': str(self.mp3_root),
            'MUSIC_STATE_DIR': str(self.state_root),
        })
        self.db_patch = mock.patch('app.music_player.connect', side_effect=self.fake_db.connect)
        self.stat_patch = mock.patch('app.api_stats.record_visit')
        self.env_patch.start()
        self.db_patch.start()
        self.stat_patch.start()
        self.client = TestClient(app)

    def tearDown(self):
        music_charts._MEMORY_CACHE = None
        self.stat_patch.stop()
        self.db_patch.stop()
        self.env_patch.stop()
        self.tmp.cleanup()

    def test_seed_initializes_four_charts_with_20_tracks_each(self):
        """首次查询排行榜自动从内置种子初始化四个榜单（各 20 首），缓存落于 source/music 不污染 mp3。"""
        resp = self.client.get('/api/v1/music/charts')
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data['total_tracks'], 80)
        ids = [c['id'] for c in data['charts']]
        self.assertEqual(ids, ['kuwo_hot', 'kuwo_soar', 'netease_hot', 'netease_soar'])
        for ch in data['charts']:
            self.assertEqual(ch['count'], 20)
            self.assertEqual(len(ch['items']), 20)
            self.assertIn('/preview', ch['items'][0]['preview_url'])
        self.assertTrue((self.state_root / 'charts_cache.json').is_file())
        self.assertEqual(list(self.mp3_root.iterdir()), [])

    def test_refresh_keeps_previous_cache_on_partial_or_total_failure(self):
        """定时刷新接口部分或全部抓取失败时，严格保留失败榜单的旧缓存数据。"""
        initial = self.client.get('/api/v1/music/charts').json()
        old_netease_first = initial['charts'][2]['items'][0]['song_name']

        def fake_fetch(cdef, limit=20):
            if cdef['platform'] == 'kuwo':
                return [{
                    'item_id': 'newkw001',
                    'rank': 1,
                    'song_name': '全新酷我热歌',
                    'singers': '测试歌手',
                    'album': '新专辑',
                    'duration_sec': 210,
                    'duration': '3:30',
                    'platform': 'kuwo',
                    'platform_id': '999',
                    'source_id': 'KuwoMusicClient',
                }]
            raise RuntimeError('上游网易云超时')

        with mock.patch('app.music_charts._fetch_single_chart', side_effect=fake_fetch):
            r = self.client.get('/api/v1/music/charts/refresh')
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body['refreshed'], ['kuwo_hot', 'kuwo_soar'])
        self.assertEqual(body['kept_previous'], ['netease_hot', 'netease_soar'])
        self.assertIn('netease_hot', body['errors'])
        self.assertEqual(body['charts'][0]['items'][0]['song_name'], '全新酷我热歌')
        self.assertEqual(body['charts'][2]['count'], 20)
        self.assertEqual(body['charts'][2]['items'][0]['song_name'], old_netease_first)

        # 全部失败时也保留上一份可用缓存
        with mock.patch('app.music_charts._fetch_single_chart', side_effect=RuntimeError('全网波动')):
            r_all_fail = self.client.get('/api/v1/music/charts/refresh')
        self.assertEqual(r_all_fail.status_code, 200)
        self.assertTrue(r_all_fail.json()['fallback'])
        self.assertEqual(r_all_fail.json()['charts'][0]['items'][0]['song_name'], '全新酷我热歌')

    def test_quality_ranking_prefers_low_for_preview_and_best_for_download(self):
        """验证试听优先低音质完整有损音频，下载优先无损 FLAC 再顺序降级 320k/128k MP3。"""
        flac_score_low = music_charts._quality_rank_score('flac', 35_000_000, 'low')
        mp3_320_low = music_charts._quality_rank_score('mp3', 9_000_000, 'low')
        mp3_128_low = music_charts._quality_rank_score('mp3', 3_500_000, 'low')
        tiny_clip_low = music_charts._quality_rank_score('mp3', 180_000, 'low')
        self.assertGreater(mp3_128_low, mp3_320_low)
        self.assertGreater(mp3_320_low, flac_score_low)
        self.assertGreater(mp3_128_low, tiny_clip_low)

        flac_best = music_charts._quality_rank_score('flac', 35_000_000, 'best')
        mp3_320_best = music_charts._quality_rank_score('mp3', 9_000_000, 'best')
        mp3_128_best = music_charts._quality_rank_score('mp3', 3_500_000, 'best')
        m4a_best = music_charts._quality_rank_score('m4a', 3_000_000, 'best')
        self.assertGreater(flac_best, mp3_320_best)
        self.assertGreater(mp3_320_best, mp3_128_best)
        self.assertGreater(mp3_128_best, m4a_best)

    def test_preview_downloads_low_quality_to_tmp_and_cleanup_removes_it(self):
        """点击试听创建 tmp/preview 缓存低音质音频，第二次命中缓存；GET /tmp/cleanup 定时清空且不碰 mp3。"""
        charts = self.client.get('/api/v1/music/charts').json()['charts']
        first_item = charts[0]['items'][0]
        fake_cand = [{
            'source_id': 'KuwoMusicClient',
            'source_short': '酷我',
            'region': 'cn',
            'url': 'https://example.test/low128.mp3',
            'ext': 'mp3',
            'size_bytes': 3_200_000,
            'lyric': '[00:05.00]试听同步歌词\n',
            'headers': {},
            'cookies': {},
            'match_score': 95.0,
            'quality_score': (2, -3_200_000),
        }]

        def fake_dl(cand, part_path, on_progress=None):
            part_path.parent.mkdir(parents=True, exist_ok=True)
            part_path.write_bytes(b'LOW_BITRATE_MP3_STREAM')
            return len(b'LOW_BITRATE_MP3_STREAM')

        with mock.patch('app.music_charts._search_candidates_for_item', return_value=fake_cand) as mock_search, \
             mock.patch('app.music_charts._stream_download_to_part', side_effect=fake_dl) as mock_dl:
            r1 = self.client.get(first_item['preview_url'])
            r2 = self.client.get(first_item['preview_url'])

        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r1.content, b'LOW_BITRATE_MP3_STREAM')
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.content, b'LOW_BITRATE_MP3_STREAM')
        # 第二次试听直接命中 tmp/preview 缓存，不再重新搜索或下载
        mock_search.assert_called_once()
        mock_dl.assert_called_once()

        # 确认缓存落在 source/music/tmp/preview，而 /mp3 保持绝对纯净
        pdir = self.state_root / 'tmp' / 'preview'
        self.assertTrue((pdir / f"kuwo_hot_{first_item['item_id']}.mp3").is_file())
        self.assertTrue((pdir / f"kuwo_hot_{first_item['item_id']}.lrc").is_file())
        self.assertEqual(list(self.mp3_root.iterdir()), [])

        # 歌词接口命中临时缓存
        r_lrc = self.client.get(first_item['lyric_url'])
        self.assertEqual(r_lrc.status_code, 200)
        self.assertIn('试听同步歌词', r_lrc.json()['lyric'])

        # 写入一个正式歌曲到 mp3/ 与一个超龄孤儿 .part 到 tmp/
        (self.mp3_root / '保留正式歌曲.mp3').write_bytes(b'KEEP')
        orphan_part = self.state_root / 'tmp' / 'old-orphan.part'
        orphan_part.write_bytes(b'OLD_PART')
        old_ts = time.time() - 7200
        os.utime(orphan_part, (old_ts, old_ts))
        fresh_part = self.state_root / 'tmp' / 'active-download.part'
        fresh_part.write_bytes(b'ACTIVE')

        r_clean = self.client.get('/api/v1/music/tmp/cleanup')
        self.assertEqual(r_clean.status_code, 200)
        clean_data = r_clean.json()
        self.assertEqual(clean_data['deleted_files'], 3)  # mp3 + lrc + orphan.part
        self.assertEqual(list(pdir.iterdir()), [])
        self.assertFalse(orphan_part.exists())
        self.assertTrue(fresh_part.exists())
        self.assertTrue((self.mp3_root / '保留正式歌曲.mp3').is_file())

    def test_chart_download_auto_fallback_from_best_to_next_quality(self):
        """排行榜下载默认按最高品质顺序尝试，FLAC 失败时自动顺延降级至 320k MP3 并入库歌曲总表。"""
        charts = self.client.get('/api/v1/music/charts').json()['charts']
        item = charts[2]['items'][0]
        cands = [
            {
                'source_id': 'KuwoMusicClient',
                'source_short': '酷我',
                'region': 'cn',
                'url': 'https://example.test/broken.flac',
                'ext': 'flac',
                'size_bytes': 40_000_000,
                'lyric': '',
                'headers': {},
                'cookies': {},
                'match_score': 95.0,
                'quality_score': (4, 40_000_000),
            },
            {
                'source_id': 'MiguMusicClient',
                'source_short': '咪咕',
                'region': 'cn',
                'url': 'https://example.test/ok320.mp3',
                'ext': 'mp3',
                'size_bytes': 8_500_000,
                'lyric': '[00:12.00]自动降级高品歌词\n',
                'headers': {},
                'cookies': {},
                'match_score': 95.0,
                'quality_score': (3, 8_500_000),
            },
        ]
        tried_urls = []

        def fake_dl(cand, part_path, on_progress=None):
            tried_urls.append(cand['url'])
            if cand['ext'] == 'flac':
                raise RuntimeError('FLAC 上游 403')
            part_path.parent.mkdir(parents=True, exist_ok=True)
            part_path.write_bytes(b'HIGH_QUALITY_320K_MP3')
            return len(b'HIGH_QUALITY_320K_MP3')

        with mock.patch('app.music_player.resolve_best_quality_candidates', return_value=cands), \
             mock.patch('app.music_player._stream_download_to_part', side_effect=fake_dl):
            music_player._run_chart_download_task('dl-test-1', item, [])

        self.assertEqual(tried_urls, ['https://example.test/broken.flac', 'https://example.test/ok320.mp3'])
        rec = music_player.DOWNLOADS.get('dl-test-1')
        self.assertEqual(rec['status'], 'done')
        self.assertEqual(rec['ext'], 'mp3')
        self.assertEqual(len(self.fake_db.tracks), 1)
        mp3_files = sorted(p.name for p in self.mp3_root.iterdir())
        self.assertEqual(len(mp3_files), 2)
        self.assertTrue(any(f.endswith('.mp3') for f in mp3_files))
        self.assertTrue(any(f.endswith('.lrc') for f in mp3_files))

    def test_frontend_renamed_to_home_with_charts_section(self):
        """验证前端导航已更名为首页（无 4榜 徽章）、榜单列表两列排布，符合合规约束。"""
        html = self.client.get('/music').text
        css = self.client.get('/music/static/style.css').text
        js = self.client.get('/music/static/app.js').text
        self.assertIn('<span>首页</span>', html)
        self.assertNotIn('4榜', html)
        self.assertNotIn('onlineCountBadge', html)
        self.assertNotIn('onlineCountBadge', js)
        self.assertIn('id="chartsSection"', html)
        self.assertIn('id="refreshChartsBtn"', html)
        self.assertIn('grid-template-columns:repeat(2,minmax(0,1fr))', css)
        self.assertIn('/charts/refresh', js)
        self.assertNotIn('<video', html.lower())
        self.assertNotIn('<select', html.lower())


if __name__ == '__main__':
    unittest.main()
