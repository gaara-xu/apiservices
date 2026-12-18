"""验证首页音乐排行榜：四榜缓存与种子初始化、刷新失败回退旧缓存、低音质试听与清理、最高品质降级下载。"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import time
import types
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
        music_charts._FAILED_CHART_LYRIC_KEYS.clear()
        music_player.DOWNLOADS.clear('all')
        music_player.DOWNLOADS._cancelled.clear()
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
        music_charts._FAILED_CHART_LYRIC_KEYS.clear()
        music_player.DOWNLOADS.clear('all')
        music_player.DOWNLOADS._cancelled.clear()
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

        def fake_dl(cand, part_path, on_progress=None, should_cancel=None):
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

        def fake_dl(cand, part_path, on_progress=None, should_cancel=None):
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

    def test_download_immediately_deletes_preview_cache_and_keeps_disk_file_unique(self):
        """点击下载瞬间立即删除该歌试听缓存；磁盘下载音源保持唯一（同质复用、高品原地升级并删旧文件）。"""
        charts = self.client.get('/api/v1/music/charts').json()['charts']
        # 网易云热歌榜与飙升榜榜首同为《成全 - 江辰》，测试双榜试听缓存一次清净
        hot_item = charts[2]['items'][0]
        soar_item = charts[3]['items'][0]
        pdir = self.state_root / 'tmp' / 'preview'
        pdir.mkdir(parents=True, exist_ok=True)
        prev_hot_mp3 = pdir / f"netease_hot_{hot_item['item_id']}.mp3"
        prev_hot_lrc = pdir / f"netease_hot_{hot_item['item_id']}.lrc"
        prev_soar_mp3 = pdir / f"netease_soar_{soar_item['item_id']}.mp3"
        prev_other = pdir / 'kuwo_hot_unrelated123.mp3'
        for p in (prev_hot_mp3, prev_hot_lrc, prev_soar_mp3, prev_other):
            p.write_bytes(b'PREVIEW_CACHE')

        # 1. 点击排行榜下载瞬间（不执行后台下载函数体）应立即清除对应试听文件，保留无关歌曲试听缓存
        with mock.patch('app.music_player._run_chart_download_task'):
            r_dl = self.client.post('/api/v1/music/charts/download', json={
                'chart_id': 'netease_hot',
                'item_id': hot_item['item_id'],
            })
        self.assertEqual(r_dl.status_code, 202)
        self.assertGreaterEqual(r_dl.json()['removed_preview_files'], 2)
        self.assertFalse(prev_hot_mp3.exists())
        self.assertFalse(prev_hot_lrc.exists())
        if hot_item['song_name'] == soar_item['song_name']:
            self.assertFalse(prev_soar_mp3.exists())
        self.assertTrue(prev_other.exists())

        # 2. 首次下载标准 MP3 并加入歌单 + 收藏
        pl = self.client.post('/api/v1/music/playlists', json={'name': '当前在听'}).json()
        cand_mp3 = [{
            'source_id': 'MiguMusicClient', 'source_short': '咪咕', 'region': 'cn',
            'url': 'https://example.test/v1.mp3', 'ext': 'mp3', 'size_bytes': 4096,
            'lyric': '[00:01.00]旧歌词\n', 'headers': {}, 'cookies': {}, 'match_score': 95.0, 'quality_score': (2, 4096),
        }]
        with mock.patch('app.music_player.resolve_best_quality_candidates', return_value=cand_mp3), \
             mock.patch('app.music_player._stream_download_to_part', side_effect=lambda c, p, on_progress=None, should_cancel=None: (p.write_bytes(b'M' * 4096), 4096)[1]):
            music_player._run_chart_download_task('dl-u1', hot_item, [pl['id']])

        rec1 = music_player.DOWNLOADS.get('dl-u1')
        tid1 = rec1['track_id']
        self.client.patch(f'/api/v1/music/library/{tid1}', json={'favorite': True, 'note': '保留备注'})
        audio_files_1 = [p.name for p in self.mp3_root.iterdir() if not p.name.endswith('.lrc')]
        self.assertEqual(len(audio_files_1), 1)
        self.assertTrue(audio_files_1[0].endswith('.mp3'))

        # 3. 再次下载同等 MP3 -> 复用已有唯一文件，不生成 (2) 或 (音源) 副本
        with mock.patch('app.music_player.resolve_best_quality_candidates', return_value=cand_mp3), \
             mock.patch('app.music_player._stream_download_to_part') as mock_stream_dup:
            music_player._run_chart_download_task('dl-u2', hot_item, [])
        mock_stream_dup.assert_not_called()
        rec2 = music_player.DOWNLOADS.get('dl-u2')
        self.assertTrue(rec2['duplicate'])
        self.assertEqual(rec2['track_id'], tid1)
        self.assertEqual([p.name for p in self.mp3_root.iterdir() if not p.name.endswith('.lrc')], audio_files_1)

        # 4. 下载更高音质无损 FLAC -> 原地升级替换，旧 MP3 被删除，磁盘仍仅保留唯一 FLAC，原 track_id/歌单/收藏完好保留
        cand_flac = [{
            'source_id': 'KuwoMusicClient', 'source_short': '酷我', 'region': 'cn',
            'url': 'https://example.test/v2.flac', 'ext': 'flac', 'size_bytes': 38_000_000,
            'lyric': '[00:01.00]无损版歌词\n', 'headers': {}, 'cookies': {}, 'match_score': 95.0, 'quality_score': (4, 38_000_000),
        }]
        with mock.patch('app.music_player.resolve_best_quality_candidates', return_value=cand_flac), \
             mock.patch('app.music_player._stream_download_to_part', side_effect=lambda c, p, on_progress=None, should_cancel=None: (p.write_bytes(b'F' * 8192), 8192)[1]):
            music_player._run_chart_download_task('dl-u3', hot_item, [])

        rec3 = music_player.DOWNLOADS.get('dl-u3')
        self.assertTrue(rec3['upgraded'])
        self.assertEqual(rec3['track_id'], tid1)
        audio_files_3 = [p.name for p in self.mp3_root.iterdir() if not p.name.endswith('.lrc')]
        self.assertEqual(len(audio_files_3), 1)
        self.assertTrue(audio_files_3[0].endswith('.flac'))
        detail = self.client.get(f'/api/v1/music/library/{tid1}').json()
        self.assertTrue(detail['favorite'])
        self.assertEqual(detail['note'], '保留备注')
        self.assertEqual(detail['playlist_ids'], [pl['id']])
        self.assertEqual(detail['ext'], 'flac')

        # 5. 已有无损 FLAC 后再次点击下载 -> 直接短路复用，不再触发跨源搜索
        with mock.patch('app.music_player.resolve_best_quality_candidates') as mock_resolve:
            music_player._run_chart_download_task('dl-u4', hot_item, [])
        mock_resolve.assert_not_called()
        self.assertTrue(music_player.DOWNLOADS.get('dl-u4')['duplicate'])

    def test_collect_to_favorites_downloads_when_missing_and_updates_db_only_when_exists(self):
        """添加进收藏夹：曲库不存在时默认下载并写入收藏/歌单；已存在时零下载同步仅更新数据库指向关系。"""
        charts = self.client.get('/api/v1/music/charts').json()['charts']
        item = charts[0]['items'][0]
        pl1 = self.client.post('/api/v1/music/playlists', json={'name': '日常收藏'}).json()
        pl2 = self.client.post('/api/v1/music/playlists', json={'name': '车载歌单'}).json()
        pl3 = self.client.post('/api/v1/music/playlists', json={'name': '深夜循环'}).json()

        # 1. 曲库尚未存在时：调用添加收藏夹触发默认下载任务并写入 favorite=True 与 pl1 指向关系
        cand_mp3 = [{
            'source_id': 'KuwoMusicClient', 'source_short': '酷我', 'region': 'cn',
            'url': 'https://example.test/fav.mp3', 'ext': 'mp3', 'size_bytes': 4096,
            'lyric': '[00:02.00]收藏测试歌词\n', 'headers': {}, 'cookies': {}, 'match_score': 95.0, 'quality_score': (2, 4096),
        }]
        with mock.patch('app.music_player.resolve_best_quality_candidates', return_value=cand_mp3), \
             mock.patch('app.music_player._stream_download_to_part', side_effect=lambda c, p, on_progress=None, should_cancel=None: (p.write_bytes(b'A' * 4096), 4096)[1]):
            music_player._run_chart_download_task('dl-fav-1', item, [pl1['id']], favorite=True, skip_if_exists=True)

        tid = music_player.DOWNLOADS.get('dl-fav-1')['track_id']
        detail1 = self.client.get(f'/api/v1/music/library/{tid}').json()
        self.assertTrue(detail1['favorite'])
        self.assertEqual(detail1['playlist_ids'], [pl1['id']])
        audio_before = sorted(p.name for p in self.mp3_root.iterdir() if not p.name.endswith('.lrc'))
        self.assertEqual(len(audio_before), 1)

        # 2. 曲库已存在（哪怕当前仍是 MP3）：右键添加到另一个收藏夹 pl2，必须零下载同步只更新数据库指向关系并清试听缓存
        pdir = self.state_root / 'tmp' / 'preview'
        pdir.mkdir(parents=True, exist_ok=True)
        prev_file = pdir / f"kuwo_hot_{item['item_id']}.mp3"
        prev_file.write_bytes(b'PREVIEW')

        with mock.patch('app.music_player._run_chart_download_task') as mock_bg, \
             mock.patch('app.music_player.resolve_best_quality_candidates') as mock_resolve:
            r_link = self.client.post('/api/v1/music/charts/download', json={
                'chart_id': 'kuwo_hot',
                'item_id': item['item_id'],
                'playlist_ids': [pl2['id']],
                'favorite': False,
                'skip_if_exists': True,
            })
        self.assertEqual(r_link.status_code, 200)
        body = r_link.json()
        self.assertTrue(body['already_exists'])
        self.assertIsNone(body['download_id'])
        self.assertEqual(body['track_id'], tid)
        self.assertEqual(body['playlist_ids'], [pl1['id'], pl2['id']])
        self.assertGreaterEqual(body['removed_preview_files'], 1)
        self.assertFalse(prev_file.exists())
        mock_bg.assert_not_called()
        mock_resolve.assert_not_called()
        self.assertEqual(sorted(p.name for p in self.mp3_root.iterdir() if not p.name.endswith('.lrc')), audio_before)

        # 3. 在线搜索接口同样支持 skip_if_exists=True 命中已存在曲目零下载追加歌单指向关系
        fake_song = types.SimpleNamespace(
            song_name=item['song_name'], singers=item['singers'], album=item.get('album', ''),
            ext='mp3', download_url='https://example.test/unused.mp3', lyric='', file_size_bytes=4096,
        )
        token = music_player.REGISTRY.add(fake_song, 'KuwoMusicClient', types.SimpleNamespace())
        with mock.patch('app.music_player._run_download_task') as mock_online_bg:
            r_online = self.client.post('/api/v1/music/downloads', json={
                'token': token,
                'playlist_ids': [pl3['id']],
                'favorite': True,
                'skip_if_exists': True,
            })
        self.assertEqual(r_online.status_code, 200)
        self.assertTrue(r_online.json()['already_exists'])
        self.assertEqual(r_online.json()['playlist_ids'], [pl1['id'], pl2['id'], pl3['id']])
        mock_online_bg.assert_not_called()

    def test_play_mp3_auto_enqueues_upgrade_replaces_and_deletes_old_mp3(self):
        """播放本地 MP3 自动入队共用持久队列寻源更高品质，校验通过后自动替换落盘并删除旧 MP3，保留原 ID 与多歌单。"""
        pl = self.client.post('/api/v1/music/playlists', json={'name': '高品质测试单'}).json()
        r_up = self.client.post(
            '/api/v1/music/library/upload',
            files=[
                ('files', ('晴天 - 周杰伦.mp3', b'ID3_LOW_MP3' * 300, 'audio/mpeg')),
                ('files', ('晴天 - 周杰伦.lrc', '[00:05.00]故事的小黄花\n'.encode('utf-8'), 'text/plain')),
            ],
            data={'playlist_id': str(pl['id'])},
        )
        self.assertEqual(r_up.status_code, 201)
        tid = r_up.json()['items'][0]['id']
        self.client.patch(f'/api/v1/music/library/{tid}', json={'favorite': True, 'note': '保留原备注'})
        self.fake_db.tracks[tid]['bitrate_kbps'] = 128
        self.fake_db.tracks[tid]['duration_sec'] = 269.0

        # 1. 播放 MP3 自动入队共用 background_jobs
        r_play1 = self.client.post(f'/api/v1/music/library/{tid}/play')
        self.assertEqual(r_play1.status_code, 200)
        p1 = r_play1.json()
        self.assertEqual(p1['upgrade_state'], 'queued')
        self.assertTrue(p1['upgrade_job_id'])
        self.assertEqual(len(self.fake_db.background_jobs), 1)

        # 2. 任务仍在队列时再次播放同一首 MP3 -> 幂等复用，不重复入队
        r_play2 = self.client.post(f'/api/v1/music/library/{tid}/play')
        self.assertEqual(r_play2.status_code, 200)
        self.assertEqual(r_play2.json()['upgrade_job_id'], p1['upgrade_job_id'])
        self.assertEqual(len(self.fake_db.background_jobs), 1)

        # 3. 后台队列处理器执行：首个 30s 残片候选被校验拦截，顺延下载合法无损 FLAC 并自动替换、删除旧 MP3
        cands = [
            {
                'source_id': 'MiguMusicClient', 'source_short': '咪咕', 'region': 'cn',
                'song_name': '晴天', 'url': 'https://example.test/clip30s.flac', 'ext': 'flac',
                'size_bytes': 12_000_000, 'lyric': '', 'headers': {}, 'cookies': {},
                'match_score': 95.0, 'quality_score': (4, 12_000_000),
            },
            {
                'source_id': 'KuwoMusicClient', 'source_short': '酷我', 'region': 'cn',
                'song_name': '晴天', 'url': 'https://example.test/real_lossless.flac', 'ext': 'flac',
                'size_bytes': 35_000_000, 'lyric': '', 'headers': {}, 'cookies': {},
                'match_score': 95.0, 'quality_score': (4, 35_000_000),
            },
        ]

        def fake_stream(cand, part_path, on_progress=None, should_cancel=None):
            part_path.parent.mkdir(parents=True, exist_ok=True)
            data = b'CLIP' * 100 if 'clip30s' in cand['url'] else b'FLAC_REAL_AUDIO' * 400
            part_path.write_bytes(data)
            return len(data)

        def fake_validate(part_path, new_ext, done_bytes, old_row, old_size):
            if done_bytes < 1000:
                return False, '下载体积过小，疑似 30 秒残片', {}
            return True, 'ok', {'duration_sec': 269.0, 'bitrate_kbps': 980, 'sample_rate_hz': 44100}

        job_payload = json.loads(self.fake_db.background_jobs[p1['upgrade_job_id']]['payload'])
        with mock.patch('app.music_player.resolve_best_quality_candidates', return_value=cands), \
             mock.patch('app.music_player._stream_download_to_part', side_effect=fake_stream), \
             mock.patch('app.music_player._validate_upgraded_audio_file', side_effect=fake_validate):
            res = music_player.process_quality_upgrade_job(job_payload)

        self.assertEqual(res['status'], 'upgraded')
        self.assertEqual(res['new_ext'], 'flac')
        self.assertTrue(res['deleted_old_mp3'])
        # 旧 MP3 已被删除，新 FLAC 与原 .lrc 完好保留
        self.assertFalse((self.mp3_root / '晴天 - 周杰伦.mp3').exists())
        self.assertTrue((self.mp3_root / '晴天 - 周杰伦.flac').is_file())
        self.assertTrue((self.mp3_root / '晴天 - 周杰伦.lrc').is_file())

        # 数据库原 track_id、收藏、备注、多歌单与播放次数全部完好保留且格式已更新为 flac
        detail = self.client.get(f'/api/v1/music/library/{tid}').json()
        self.assertEqual(detail['ext'], 'flac')
        self.assertTrue(detail['lossless'])
        self.assertTrue(detail['favorite'])
        self.assertEqual(detail['note'], '保留原备注')
        self.assertEqual(detail['playlist_ids'], [pl['id']])
        self.assertEqual(detail['play_count'], 2)

        # 4. 模拟进程重启恢复重放同一任务 -> 幂等跳过不重复下载
        with mock.patch('app.music_player.resolve_best_quality_candidates') as mock_replay_resolve:
            replay = music_player.process_quality_upgrade_job(job_payload)
        self.assertEqual(replay['status'], 'already_upgraded')
        mock_replay_resolve.assert_not_called()

        # 5. 已是 FLAC 后再播放不再入队，且 /api/v1/music/upgrades 可正常查询队列
        r_play3 = self.client.post(f'/api/v1/music/library/{tid}/play')
        self.assertEqual(r_play3.json()['upgrade_state'], 'not_needed')
        r_list = self.client.get('/api/v1/music/upgrades')
        self.assertEqual(r_list.status_code, 200)
        self.assertEqual(len(r_list.json()['items']), 1)

    def test_play_mp3_no_higher_quality_keeps_old_mp3_and_respects_cooldown(self):
        """无更高品质音源（或仅有伴奏/同质 MP3）时不下载不动原文件；24 小时内冷却不刷源，手动右键可强制复查。"""
        r_up = self.client.post(
            '/api/v1/music/library/upload',
            files=[('files', ('孤勇者 - 陈奕迅.mp3', b'MP3_320K' * 1000, 'audio/mpeg'))],
        )
        tid = r_up.json()['items'][0]['id']
        self.fake_db.tracks[tid]['bitrate_kbps'] = 320

        r_play = self.client.post(f'/api/v1/music/library/{tid}/play')
        jid = r_play.json()['upgrade_job_id']
        job_payload = json.loads(self.fake_db.background_jobs[jid]['payload'])

        bad_or_same_cands = [
            {
                'source_id': 'KuwoMusicClient', 'source_short': '酷我', 'region': 'cn',
                'song_name': '孤勇者 (伴奏)', 'url': 'https://example.test/inst.flac', 'ext': 'flac',
                'size_bytes': 30_000_000, 'lyric': '', 'headers': {}, 'cookies': {},
                'match_score': 90.0, 'quality_score': (4, 30_000_000),
            },
            {
                'source_id': 'NeteaseMusicClient', 'source_short': '网易云', 'region': 'cn',
                'song_name': '孤勇者', 'url': 'https://example.test/same320.mp3', 'ext': 'mp3',
                'size_bytes': 9_000_000, 'lyric': '', 'headers': {}, 'cookies': {},
                'match_score': 95.0, 'quality_score': (3, 9_000_000),
            },
        ]
        with mock.patch('app.music_player.resolve_best_quality_candidates', return_value=bad_or_same_cands), \
             mock.patch('app.music_player._stream_download_to_part') as mock_dl:
            res = music_player.process_quality_upgrade_job(job_payload)
        self.assertEqual(res['status'], 'no_higher_quality')
        mock_dl.assert_not_called()
        self.assertTrue((self.mp3_root / '孤勇者 - 陈奕迅.mp3').is_file())

        # 标记完成后 24 小时内自动播放命中冷却不重入队，但手动触发 force=true 可重新入队
        self.fake_db.background_jobs[jid]['state'] = 'completed'
        r_cool = self.client.post(f'/api/v1/music/library/{tid}/play')
        self.assertEqual(r_cool.json()['upgrade_state'], 'cooldown')
        self.assertEqual(len(self.fake_db.background_jobs), 1)

        r_manual = self.client.post(f'/api/v1/music/library/{tid}/upgrade-quality?force=true')
        self.assertEqual(r_manual.status_code, 202)
        self.assertEqual(r_manual.json()['upgrade_state'], 'queued')
        self.assertEqual(len(self.fake_db.background_jobs), 2)

    def test_auto_fetch_lyric_persists_on_success_and_never_retries_after_failure(self):
        """无歌词播放时自动下载并持久化保存；下载失败后持久化标记 auto_failed，后续不再继续尝试。"""
        # 1. 本地曲库无歌词 -> 自动下载成功，落盘 .lrc 并二次读取不再联网
        r_ok = self.client.post(
            '/api/v1/music/library/upload',
            files=[('files', ('稻香 - 周杰伦.mp3', b'MP3_DATA' * 200, 'audio/mpeg'))],
        )
        tid_ok = r_ok.json()['items'][0]['id']
        with mock.patch('app.music_player.online_fetch_lyric', return_value=('[00:01.00]对这个世界如果你有太多的抱怨\n[00:05.00]跌倒了就不敢继续往前走\n', 'netease')) as m_fetch_ok:
            r1 = self.client.get(f'/api/v1/music/library/{tid_ok}/lyric?auto_fetch=1')
            r2 = self.client.get(f'/api/v1/music/library/{tid_ok}/lyric?auto_fetch=1')
        self.assertEqual(r1.status_code, 200)
        self.assertTrue(r1.json()['auto_fetched'])
        self.assertIn('对这个世界', r1.json()['lyric'])
        self.assertTrue((self.mp3_root / '稻香 - 周杰伦.lrc').is_file())
        self.assertFalse(r2.json()['auto_fetched'])
        self.assertIn('对这个世界', r2.json()['lyric'])
        self.assertEqual(m_fetch_ok.call_count, 1)

        # 2. 本地曲库无歌词且抓取失败 -> 持久化标记 lyric_source='auto_failed'，后续多次播放绝不再继续尝试
        r_fail = self.client.post(
            '/api/v1/music/library/upload',
            files=[('files', ('冷门纯音乐 - 未知作者.mp3', b'MP3_DATA' * 200, 'audio/mpeg'))],
        )
        tid_fail = r_fail.json()['items'][0]['id']
        with mock.patch('app.music_player.online_fetch_lyric', return_value=('', '')) as m_fetch_fail:
            rf1 = self.client.get(f'/api/v1/music/library/{tid_fail}/lyric?auto_fetch=1')
            rf2 = self.client.get(f'/api/v1/music/library/{tid_fail}/lyric?auto_fetch=1')
            rf3 = self.client.get(f'/api/v1/music/library/{tid_fail}/lyric?auto_fetch=1')
        self.assertEqual(rf1.json()['lyric'], '')
        self.assertTrue(rf1.json()['auto_fetch_failed'])
        self.assertTrue(rf2.json()['auto_fetch_failed'])
        self.assertTrue(rf3.json()['auto_fetch_failed'])
        self.assertEqual(self.fake_db.tracks[tid_fail]['lyric_source'], music_player.LYRIC_AUTO_FAILED_SOURCE)
        self.assertEqual(m_fetch_fail.call_count, 1)

        # 3. 在线曲目歌词缺失自动抓取失败后也不再重试
        fake_song = types.SimpleNamespace(
            song_name='无词在线歌', singers='某歌手', album='', ext='mp3',
            download_url='https://example.test/x.mp3', lyric='', file_size_bytes=2048,
        )
        tok = music_player.REGISTRY.add(fake_song, 'KuwoMusicClient', types.SimpleNamespace())
        with mock.patch('app.music_player.online_fetch_lyric', return_value=('', '')) as m_online_fail:
            ro1 = self.client.get(f'/api/v1/music/lyric/{tok}?auto_fetch=1')
            ro2 = self.client.get(f'/api/v1/music/lyric/{tok}?auto_fetch=1')
        self.assertTrue(ro1.json()['auto_fetch_failed'])
        self.assertTrue(ro2.json()['auto_fetch_failed'])
        self.assertEqual(m_online_fail.call_count, 1)

    def test_download_manager_lists_all_queues_and_supports_delete_and_clear(self):
        """下载管理接口统一列出手动/榜单下载与后台 MP3 高品升级队列，支持单条删除/中止与批量清空。"""
        # 清理隔离先前内存下载记录
        music_player.DOWNLOADS.clear('all')
        music_player.DOWNLOADS._cancelled.clear()

        # 准备 2 条手动/榜单队列任务（1 条进行中 + 1 条已完成）和 2 条 MySQL 升级队列任务（1 条进行中 + 1 条已完成）
        music_player.DOWNLOADS.update('dl-m-active', status='downloading', queue_type='chart', title='正在下载榜歌', artist='歌手A', downloaded=1024, total=4096, speed=512)
        music_player.DOWNLOADS.update('dl-m-done', status='done', queue_type='manual', title='已下完歌曲', artist='歌手B', ext='flac', downloaded=8192, total=8192, speed=0)
        part_file = self.state_root / 'tmp' / 'dl-m-active.part'
        part_file.parent.mkdir(parents=True, exist_ok=True)
        part_file.write_bytes(b'PARTIAL')

        r_up1 = self.client.post('/api/v1/music/library/upload', files=[('files', ('老歌一 - 甲.mp3', b'M' * 400, 'audio/mpeg'))])
        r_up2 = self.client.post('/api/v1/music/library/upload', files=[('files', ('老歌二 - 乙.mp3', b'M' * 400, 'audio/mpeg'))])
        tid1 = r_up1.json()['items'][0]['id']
        tid2 = r_up2.json()['items'][0]['id']
        j1 = self.client.post(f'/api/v1/music/library/{tid1}/play').json()['upgrade_job_id']
        j2 = self.client.post(f'/api/v1/music/library/{tid2}/play').json()['upgrade_job_id']
        self.fake_db.background_jobs[j2]['state'] = 'completed'
        self.fake_db.background_jobs[j2]['result'] = json.dumps({'status': 'no_higher_quality', 'title': '老歌二'})

        # 1. GET /api/v1/music/downloads 统一汇总 4 条队列
        r_list = self.client.get('/api/v1/music/downloads')
        self.assertEqual(r_list.status_code, 200)
        data = r_list.json()
        self.assertEqual(data['total'], 4)
        self.assertEqual(data['manual_count'], 2)
        self.assertEqual(data['upgrade_count'], 2)
        self.assertEqual(data['active_count'], 2)

        # 2. 删除单条进行中的手动下载 -> 立刻删除记录、标记取消并删除临时 .part，后续 update 不回写复活
        r_del_m = self.client.delete('/api/v1/music/downloads/dl-m-active?queue_type=chart')
        self.assertEqual(r_del_m.status_code, 200)
        self.assertTrue(music_player.DOWNLOADS.is_cancelled('dl-m-active'))
        self.assertFalse(part_file.exists())
        music_player.DOWNLOADS.update('dl-m-active', status='downloading', downloaded=2048)
        self.assertIsNone(music_player.DOWNLOADS.get('dl-m-active'))

        # 3. 删除单条 MP3 高品升级队列任务 -> 从 background_jobs 移除且不删除 /mp3 原曲文件
        r_del_u = self.client.delete(f'/api/v1/music/downloads/{j1}?queue_type=upgrade')
        self.assertEqual(r_del_u.status_code, 200)
        self.assertNotIn(j1, self.fake_db.background_jobs)
        self.assertTrue((self.mp3_root / '老歌一 - 甲.mp3').is_file())

        # 4. 批量清理已完成（保留任何进行中），随后清空全部
        r_clear_done = self.client.delete('/api/v1/music/downloads?scope=completed')
        self.assertEqual(r_clear_done.status_code, 200)
        self.assertEqual(r_clear_done.json()['deleted_total'], 2)
        self.assertEqual(self.client.get('/api/v1/music/downloads').json()['total'], 0)

    def test_playing_library_track_keeps_list_order_without_moving_to_top(self):
        """播放本地曲库中的非首行歌曲（含更新播放次数/自动补歌词/收藏）时，列表顺序保持不变不置顶。"""
        r_up = self.client.post(
            '/api/v1/music/library/upload',
            files=[
                ('files', ('第一首 - 甲.mp3', b'A' * 300, 'audio/mpeg')),
                ('files', ('第二首 - 乙.mp3', b'B' * 300, 'audio/mpeg')),
                ('files', ('第三首 - 丙.mp3', b'C' * 300, 'audio/mpeg')),
            ],
        )
        self.assertEqual(r_up.status_code, 201)
        items = r_up.json()['items']
        # 构造不同入库时间，固定列表顺序为 第三首 -> 第二首 -> 第一首
        self.fake_db.tracks[items[0]['id']]['created_at'] = '2026-12-18 10:00:01'
        self.fake_db.tracks[items[1]['id']]['created_at'] = '2026-12-18 10:00:02'
        self.fake_db.tracks[items[2]['id']]['created_at'] = '2026-12-18 10:00:03'

        order_before = [it['id'] for it in self.client.get('/api/v1/music/library').json()['items']]
        self.assertEqual(order_before, [items[2]['id'], items[1]['id'], items[0]['id']])

        # 播放排在最后的“第一首”并模拟 updated_at 变化（如自动补词或收藏更新）
        target_id = items[0]['id']
        self.client.post(f'/api/v1/music/library/{target_id}/play')
        self.fake_db.tracks[target_id]['updated_at'] = '2026-12-18 23:59:59'
        self.client.patch(f'/api/v1/music/library/{target_id}', json={'favorite': True})

        order_after = [it['id'] for it in self.client.get('/api/v1/music/library').json()['items']]
        self.assertEqual(order_after, order_before)

    def test_library_list_has_no_300_or_500_truncation_limit(self):
        """本地曲库默认返回全部曲目，不再受 300/500 条上限截断。"""
        for i in range(520):
            tid = f'00000000-0000-0000-0000-{i:012d}'
            self.fake_db.tracks[tid] = {
                'id': tid,
                'rel_path': f'测试曲目{i:04d} - 歌手.mp3',
                'rel_path_hash': f'hash-{i:04d}',
                'lyric_rel_path': None,
                'lyric_source': '',
                'title': f'测试曲目{i:04d}',
                'artist': '歌手',
                'album': '',
                'source': 'local',
                'playlist_ids_json': '[]',
                'ext': 'mp3',
                'size_bytes': 1024,
                'duration_sec': 180.0,
                'bitrate_kbps': 320,
                'sample_rate_hz': 44100,
                'file_mtime_ns': 1000 + i,
                'lyric_text': '',
                'lyric_lines_json': '[]',
                'title_pinyin': f'ceshiqumu{i:04d}',
                'title_initials': f'csqm{i:04d}',
                'artist_pinyin': 'geshou',
                'lyric_pinyin': '',
                'favorite': 0,
                'play_count': 0,
                'last_played_at': None,
                'tags': '',
                'note': '',
                'created_at': f'2026-12-18 10:00:{i % 60:02d}',
                'updated_at': f'2026-12-18 10:00:{i % 60:02d}',
            }
        resp = self.client.get('/api/v1/music/library')
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body['total'], 520)
        self.assertEqual(len(body['items']), 520)
        # 模糊搜索同样返回超过 300/500 的全部命中项
        resp_q = self.client.get('/api/v1/music/library?q=测试曲目')
        self.assertEqual(len(resp_q.json()['items']), 520)
        # 前端不再写死 limit: '300'
        js = self.client.get('/music/static/app.js').text
        self.assertNotIn("limit: '300'", js)

    def test_frontend_renamed_to_home_with_charts_section(self):
        """验证前端首页四榜 2×2 双列卡片、全局右键菜单、最底双行歌词条与下载管理视图，符合合规约束。"""
        html = self.client.get('/music').text
        css = self.client.get('/music/static/style.css').text
        js = self.client.get('/music/static/app.js').text
        self.assertIn('<span>首页</span>', html)
        self.assertIn('data-view="downloads"', html)
        self.assertNotIn('4榜', html)
        self.assertNotIn('onlineCountBadge', html)
        self.assertNotIn('onlineCountBadge', js)
        self.assertIn('id="chartsSection"', html)
        self.assertIn('id="refreshChartsBtn"', html)
        self.assertIn('id="trackContextMenu"', html)
        self.assertIn('id="downloadsSection"', html)
        self.assertIn('id="dlManageList"', html)
        self.assertIn('id="bottomLyricBar"', html)
        self.assertIn('id="bottomLyric1"', html)
        self.assertIn('id="bottomLyric2"', html)
        self.assertIn('id="playModeMenu"', html)
        self.assertIn('data-play-mode="shuffle"', html)
        # 外层 .charts-grid 与内层 .chart-list 均采用双列排布
        self.assertGreaterEqual(css.count('grid-template-columns:repeat(2,minmax(0,1fr))'), 2)
        # 已去掉排行榜行内试听/下载按钮，改由双击试听 + 全局接管右键操作全部歌曲
        self.assertNotIn('chart-actions', js)
        self.assertNotIn('c-play', js)
        self.assertNotIn('c-dl', js)
        self.assertIn("document.addEventListener('contextmenu'", js)
        self.assertIn('openTrackContextMenu', js)
        self.assertIn('openPlaylistContextMenu', js)
        self.assertIn('buildContextTargetFromPlayable', js)
        self.assertIn('renderBottomLyricBar', js)
        self.assertIn('togglePlayModeMenu', js)
        self.assertIn('selectPlayMode', js)
        self.assertIn('adjustVolumeByStep', js)
        self.assertIn('seekAudioBySeconds(20)', js)
        self.assertIn('seekAudioBySeconds(-20)', js)
        self.assertIn('triggerDeleteForSelected', js)
        self.assertIn("e.key === 'Enter'", js)
        self.assertIn('stopPlayback', js)
        self.assertIn('syncMediaSessionPlaybackState', js)
        self.assertIn('MediaPlayPause', js)
        self.assertIn('MediaStop', js)
        self.assertIn('MediaTrackPrevious', js)
        self.assertIn('MediaTrackNext', js)
        self.assertIn('auto_fetch=1', js)
        self.assertIn('refreshDownloadQueues', js)
        self.assertIn('deleteDownloadItem', js)
        self.assertIn('clearDownloadQueue', js)
        self.assertIn('/upgrade-quality', js)
        self.assertIn('collectRemoteTrack', js)
        self.assertIn('skip_if_exists: true', js)
        self.assertIn('/charts/refresh', js)
        self.assertNotIn('<video', html.lower())
        self.assertNotIn('<select', html.lower())


if __name__ == '__main__':
    unittest.main()
