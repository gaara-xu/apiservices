"""验证音乐播放模块：50免登录源与国内直连分流、三层模糊搜索、禁MV、纯净平铺上传、歌单与纯歌词前端。"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest import mock

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'services/api'))

from app import music_fuzzy, music_player, music_sources
from app.main import app


class FakeMusicDB:
    """内存模拟 MySQL 连接与游标，完整支持 music_tracks / music_playlists / music_playlist_items 测试。"""

    def __init__(self) -> None:
        self.tracks: dict[str, dict] = {}
        self.playlists: dict[int, dict] = {}
        self.playlist_items: dict[tuple[int, str], dict] = {}
        self.next_pl_id = 1

    def connect(self):
        return _FakeConn(self)


class _FakeConn:
    """模拟 PyMySQL Connection 上下文管理器。"""

    def __init__(self, db: FakeMusicDB) -> None:
        self.db = db

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def cursor(self):
        return _FakeCursor(self.db)

    def commit(self):
        return None


class _FakeCursor:
    """按音乐模块固定 SQL 模式路由至内存数据结构。"""

    def __init__(self, db: FakeMusicDB) -> None:
        self.db = db
        self._rows: list[dict] = []
        self.lastrowid = 0
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)

    def execute(self, sql: str, params=()):
        s = ' '.join(sql.strip().split())
        self._rows = []
        self.rowcount = 0

        if s.startswith('SELECT id, source FROM music_tracks WHERE rel_path_hash='):
            h = params[0]
            self._rows = [
                {'id': t['id'], 'source': t['source']}
                for t in self.db.tracks.values()
                if t['rel_path_hash'] == h
            ]
        elif s.startswith('INSERT INTO music_tracks('):
            cols = [
                'id', 'rel_path', 'rel_path_hash', 'lyric_rel_path', 'title', 'artist', 'album',
                'source', 'ext', 'size_bytes', 'duration_sec', 'file_mtime_ns', 'lyric_text',
                'lyric_lines_json', 'title_pinyin', 'title_initials', 'artist_pinyin', 'lyric_pinyin',
            ]
            row = dict(zip(cols, params))
            row['created_at'] = '2026-12-12 20:00:00'
            row['updated_at'] = '2026-12-12 20:00:00'
            self.db.tracks[row['id']] = row
            self.rowcount = 1
        elif s.startswith('UPDATE music_tracks SET'):
            tid = params[-1]
            row = self.db.tracks[tid]
            keys = [
                'rel_path', 'lyric_rel_path', 'title', 'artist', 'album', 'source', 'ext',
                'size_bytes', 'duration_sec', 'file_mtime_ns', 'lyric_text', 'lyric_lines_json',
                'title_pinyin', 'title_initials', 'artist_pinyin', 'lyric_pinyin',
            ]
            for k, v in zip(keys, params[:-1]):
                row[k] = v
            self.rowcount = 1
        elif s.startswith('SELECT * FROM music_tracks WHERE id='):
            row = self.db.tracks.get(params[0])
            self._rows = [dict(row)] if row else []
        elif s.startswith('SELECT id, rel_path, lyric_rel_path, title,'):
            self._rows = [dict(t) for t in self.db.tracks.values()]
        elif s.startswith('SELECT id, rel_path, lyric_rel_path, file_mtime_ns'):
            self._rows = [dict(t) for t in self.db.tracks.values()]
        elif s.startswith('SELECT * FROM music_tracks ORDER BY'):
            self._rows = [dict(t) for t in self.db.tracks.values()]
        elif s.startswith('DELETE FROM music_tracks WHERE id='):
            tid = params[0]
            if tid in self.db.tracks:
                del self.db.tracks[tid]
                for key in [k for k in self.db.playlist_items if k[1] == tid]:
                    del self.db.playlist_items[key]
                self.rowcount = 1
        elif s.startswith('SELECT id FROM music_tracks WHERE id='):
            row = self.db.tracks.get(params[0])
            self._rows = [{'id': row['id']}] if row else []
        elif s.startswith('SELECT p.id, p.name, p.description'):
            out = []
            for pid in sorted(self.db.playlists):
                p = dict(self.db.playlists[pid])
                p['track_count'] = sum(1 for k in self.db.playlist_items if k[0] == pid)
                out.append(p)
            self._rows = out
        elif s.startswith('SELECT id, name, description FROM music_playlists'):
            self._rows = [dict(self.db.playlists[pid]) for pid in sorted(self.db.playlists)]
        elif s.startswith('SELECT id FROM music_playlists WHERE name=%s AND id!=%s'):
            name, pid = params
            self._rows = [{'id': p['id']} for p in self.db.playlists.values() if p['name'] == name and p['id'] != pid]
        elif s.startswith('SELECT id FROM music_playlists WHERE name='):
            name = params[0]
            self._rows = [{'id': p['id']} for p in self.db.playlists.values() if p['name'] == name]
        elif s.startswith('SELECT id FROM music_playlists WHERE id='):
            p = self.db.playlists.get(int(params[0]))
            self._rows = [{'id': p['id']}] if p else []
        elif s.startswith('SELECT * FROM music_playlists WHERE id='):
            p = self.db.playlists.get(int(params[0]))
            self._rows = [dict(p)] if p else []
        elif s.startswith('INSERT INTO music_playlists('):
            pid = self.db.next_pl_id
            self.db.next_pl_id += 1
            self.db.playlists[pid] = {
                'id': pid,
                'name': params[0],
                'description': params[1],
                'created_at': '2026-12-12 20:00:00',
                'updated_at': '2026-12-12 20:00:00',
            }
            self.lastrowid = pid
            self.rowcount = 1
        elif s.startswith('UPDATE music_playlists SET'):
            name, desc, pid = params
            p = self.db.playlists[int(pid)]
            p['name'] = name
            p['description'] = desc
            self.rowcount = 1
        elif s.startswith('DELETE FROM music_playlists WHERE id='):
            pid = int(params[0])
            if pid in self.db.playlists:
                del self.db.playlists[pid]
                for key in [k for k in self.db.playlist_items if k[0] == pid]:
                    del self.db.playlist_items[key]
                self.rowcount = 1
        elif s.startswith('SELECT COALESCE(MAX(position), -1) + 1 AS pos'):
            pid = int(params[0])
            positions = [v['position'] for k, v in self.db.playlist_items.items() if k[0] == pid]
            self._rows = [{'pos': (max(positions) + 1) if positions else 0}]
        elif s.startswith('INSERT IGNORE INTO music_playlist_items('):
            pid, tid, pos = int(params[0]), params[1], int(params[2])
            if (pid, tid) not in self.db.playlist_items:
                self.db.playlist_items[(pid, tid)] = {'playlist_id': pid, 'track_id': tid, 'position': pos}
                self.rowcount = 1
        elif s.startswith('DELETE FROM music_playlist_items WHERE playlist_id='):
            pid, tid = int(params[0]), params[1]
            if (pid, tid) in self.db.playlist_items:
                del self.db.playlist_items[(pid, tid)]
                self.rowcount = 1
        elif s.startswith('UPDATE music_playlist_items SET position='):
            pos, pid, tid = int(params[0]), int(params[1]), params[2]
            if (pid, tid) in self.db.playlist_items:
                self.db.playlist_items[(pid, tid)]['position'] = pos
                self.rowcount = 1
        elif s.startswith('SELECT t.*, i.position FROM music_playlist_items'):
            pid = int(params[0])
            items = [v for k, v in self.db.playlist_items.items() if k[0] == pid and k[1] in self.db.tracks]
            items.sort(key=lambda x: x['position'])
            self._rows = [dict(self.db.tracks[it['track_id']], position=it['position']) for it in items]
        elif s.startswith('SELECT i.playlist_id, t.rel_path FROM music_playlist_items'):
            items = [v for k, v in self.db.playlist_items.items() if k[1] in self.db.tracks]
            items.sort(key=lambda x: (x['playlist_id'], x['position']))
            self._rows = [
                {'playlist_id': it['playlist_id'], 'rel_path': self.db.tracks[it['track_id']]['rel_path']}
                for it in items
            ]
        else:
            raise AssertionError(f'测试桩未覆盖的 SQL: {s}')


class MusicPlayerTests(unittest.TestCase):
    """覆盖音源策略、模糊搜索、SSE、Range、上传、纯净目录与歌单。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mp3_root = Path(self.tmp.name) / 'mp3'
        self.state_root = Path(self.tmp.name) / 'source' / 'music'
        self.mp3_root.mkdir(parents=True)
        self.state_root.mkdir(parents=True)
        self.fake_db = FakeMusicDB()
        self.env_patch = mock.patch.dict(os.environ, {
            'MUSIC_MP3_DIR': str(self.mp3_root),
            'MUSIC_STATE_DIR': str(self.state_root),
            'MUSIC_OVERSEAS_PROXY': 'http://127.0.0.1:1087',
        })
        self.db_patch = mock.patch('app.music_player.connect', side_effect=self.fake_db.connect)
        self.stat_patch = mock.patch('app.api_stats.record_visit')
        self.env_patch.start()
        self.db_patch.start()
        self.stat_patch.start()
        self.client = TestClient(app)

    def tearDown(self):
        self.stat_patch.stop()
        self.db_patch.stop()
        self.env_patch.stop()
        self.tmp.cleanup()

    def test_sources_50_no_login_and_proxy_split(self):
        resp = self.client.get('/api/v1/music/sources')
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(len(data['sources']), 46)
        self.assertEqual(data['max_per_search'], 10)
        ids = {s['id'] for s in data['sources']}
        # 确认所有需要登录/夸克网盘登录/仅试听/外部 HLS CLI 的源均已彻底剔除
        for removed in (
            'MOOVMusicClient', 'TIDALMusicClient', 'SunoMusicClient',
            'AppleMusicClient', 'DeezerMusicClient', 'StreetVoiceMusicClient', 'SoundCloudMusicClient',
            'FiveSongMusicClient', 'KKWSMusicClient', 'HeishanMusicClient', 'XiagebaMusicClient',
        ):
            self.assertNotIn(removed, ids)
        # 国内源直连跳过代理，海外源走 1087
        self.assertEqual(music_sources.requests_proxies_for_region('cn'), {'http': '', 'https': ''})
        self.assertIsNone(music_sources.httpx_proxy_for_region('cn'))
        self.assertEqual(music_sources.httpx_proxy_for_region('global'), 'http://127.0.0.1:1087')

        # 超过 10 个源同时搜索返回 422
        eleven = ','.join(s['id'] for s in data['sources'][:11])
        r_limit = self.client.get(f'/api/v1/music/search?q=青花瓷&sources={eleven}')
        self.assertEqual(r_limit.status_code, 422)

    def test_fuzzy_search_exact_typo_pinyin_and_lyric_timestamp(self):
        lrc_qhc = '[00:12.50]素胚勾勒出青花笔锋浓转淡\n[00:25.80]天青色等烟雨 而我在等你\n[00:31.00]炊烟袅袅升起 隔江千万里\n'
        lrc_qt = '[00:18.00]故事的小黄花 从出生那年就飘着\n'
        tracks = [
            {
                'id': 't1',
                'rel_path': '周杰伦 - 青花瓷.flac',
                'title': '青花瓷',
                'artist': '周杰伦',
                'album': '我很忙',
                **music_fuzzy.build_track_index_fields('青花瓷', '周杰伦', lrc_qhc),
            },
            {
                'id': 't2',
                'rel_path': '周杰伦 - 晴天.mp3',
                'title': '晴天',
                'artist': '周杰伦',
                'album': '叶惠美',
                **music_fuzzy.build_track_index_fields('晴天', '周杰伦', lrc_qt),
            },
        ]

        # 1. 精确歌词片段命中并返回准确秒数
        hit1 = music_fuzzy.fuzzy_search_tracks(tracks, '天青色等烟雨')
        self.assertEqual(hit1[0]['id'], 't1')
        self.assertEqual(hit1[0]['match_field'], 'lyric')
        self.assertIn('天青色等烟雨', hit1[0]['matched_lyric'])
        self.assertAlmostEqual(hit1[0]['matched_time'], 25.8, places=1)

        # 2. 歌名错别字模糊容错
        hit2 = music_fuzzy.fuzzy_search_tracks(tracks, '青花池')
        self.assertEqual(hit2[0]['id'], 't1')

        # 3. 歌词错别字模糊容错并返回对应时间戳
        hit3 = music_fuzzy.fuzzy_search_tracks(tracks, '天青色登烟雨')
        self.assertEqual(hit3[0]['id'], 't1')
        self.assertAlmostEqual(hit3[0]['matched_time'], 25.8, places=1)

        # 4. 拼音首字母 & 谐音（有 pypinyin 时验证）
        if music_fuzzy.lazy_pinyin is not None:
            hit4 = music_fuzzy.fuzzy_search_tracks(tracks, 'qhc')
            self.assertEqual(hit4[0]['id'], 't1')
            hit5 = music_fuzzy.fuzzy_search_tracks(tracks, '清花池')
            self.assertEqual(hit5[0]['id'], 't1')

    def test_sse_search_filters_mv_and_supports_lyric_mode(self):
        fake_audio = types.SimpleNamespace(
            identifier='id-1',
            song_name='青花瓷',
            singers='周杰伦',
            album='我很忙',
            ext='flac',
            file_size='32 MB',
            duration='03:59',
            lyric='[00:25.80]天青色等烟雨',
            download_url='https://example.test/qhc.flac',
            protocol='HTTP',
            default_download_headers={},
            default_download_cookies={},
        )
        fake_mv = types.SimpleNamespace(
            identifier='id-mv',
            song_name='青花瓷 MV',
            singers='周杰伦',
            album='',
            ext='mp4',
            file_size='80 MB',
            duration='04:00',
            lyric='',
            download_url='https://example.test/qhc.mp4',
            protocol='HTTP',
            default_download_headers={},
            default_download_cookies={},
        )

        class FakeClient:
            source = 'MiguMusicClient'
            default_download_headers = {'User-Agent': 'test'}
            default_download_cookies = {}

            def _constructsearchurls(self, keyword, rule, request_overrides):
                return ['https://example.test/search']

            def _search(self, keyword, search_url, request_overrides, song_infos, progress, progress_id=0):
                song_infos.append(fake_mv)
                song_infos.append(fake_audio)
                song_infos.append(fake_audio)  # 重复项应被去重

        fake_candidates = [{
            'song_name': '青花瓷',
            'singers': '周杰伦',
            'album': '我很忙',
            'matched_lyric': '天青色等烟雨 而我在等你',
            'provider': 'netease',
            'provider_label': '网易云歌词',
        }]
        with mock.patch('app.music_player.build_isolated_client', return_value=(FakeClient(), {'proxies': {'http': '', 'https': ''}})), \
             mock.patch('app.music_player.online_lyric_lookup', new=mock.AsyncMock(return_value=fake_candidates)):
            resp = self.client.get('/api/v1/music/search?q=天青色等烟雨&sources=MiguMusicClient&mode=lyric')
            self.assertEqual(resp.status_code, 200)
            body = resp.text
            self.assertIn('event: lyric_candidates', body)
            self.assertEqual(body.count('event: result'), 1)
            self.assertNotIn('qhc.mp4', body)
            self.assertIn('青花瓷', body)
            self.assertIn('event: done', body)

    def test_stream_proxy_range_and_block_video_content_type(self):
        fake_song = types.SimpleNamespace(
            ext='mp3',
            download_url='https://example.test/song.mp3',
            default_download_headers={},
            default_download_cookies={},
        )
        token = music_player.REGISTRY.add(fake_song, 'MiguMusicClient', types.SimpleNamespace())

        class FakeUpstream:
            def __init__(self, status_code, headers, chunks):
                self.status_code = status_code
                self.headers = headers
                self._chunks = chunks

            async def aiter_bytes(self, chunk_size=65536):
                for c in self._chunks:
                    yield c

            async def aclose(self):
                return None

        # 1. 验证 Range 206 音频流透传
        up_ok = FakeUpstream(206, {'content-type': 'audio/mpeg', 'Content-Range': 'bytes 0-3/100', 'Content-Length': '4'}, [b'ID3\x04'])
        with mock.patch('httpx.AsyncClient.send', new=mock.AsyncMock(return_value=up_ok)):
            r = self.client.get(f'/api/v1/music/stream/{token}', headers={'Range': 'bytes=0-3'})
            self.assertEqual(r.status_code, 206)
            self.assertEqual(r.content, b'ID3\x04')
            self.assertEqual(r.headers.get('content-range'), 'bytes 0-3/100')

        # 2. 验证 video/* 内容被硬拦截返回 415
        up_mv = FakeUpstream(200, {'content-type': 'video/mp4'}, [b'ftyp'])
        with mock.patch('httpx.AsyncClient.send', new=mock.AsyncMock(return_value=up_mv)):
            r_mv = self.client.get(f'/api/v1/music/stream/{token}')
            self.assertEqual(r_mv.status_code, 415)

    def test_upload_flat_preserve_filename_purity_and_playlists(self):
        lrc_bytes = '[00:25.80]天青色等烟雨 而我在等你\n'.encode('utf-8')
        # 上传音频 + 同名歌词，保留原始文件名，平铺写入 mp3/
        r_up = self.client.post(
            '/api/v1/music/library/upload',
            files=[
                ('files', ('周杰伦 - 青花瓷.mp3', b'FAKE_MP3_PAYLOAD_DATA', 'audio/mpeg')),
                ('files', ('周杰伦 - 青花瓷.lrc', lrc_bytes, 'text/plain')),
            ],
        )
        self.assertEqual(r_up.status_code, 201)
        up_data = r_up.json()
        self.assertEqual(up_data['uploaded_audio'], 1)
        self.assertEqual(up_data['uploaded_lyrics'], 1)
        track = up_data['items'][0]
        self.assertEqual(track['file'], '周杰伦 - 青花瓷.mp3')
        self.assertEqual(track['lyric_file'], '周杰伦 - 青花瓷.lrc')

        # 核验 mp3/ 目录绝对纯净：只存在这两个文件，不存在 .part 或 .json
        mp3_entries = sorted(p.name for p in self.mp3_root.iterdir())
        self.assertEqual(mp3_entries, ['周杰伦 - 青花瓷.lrc', '周杰伦 - 青花瓷.mp3'])

        # 核验 JSON 结构快照落在 source/music/library.json
        manifest_file = self.state_root / 'library.json'
        self.assertTrue(manifest_file.is_file())
        manifest = json.loads(manifest_file.read_text('utf-8'))
        self.assertEqual(manifest['tracks'][0]['file'], '周杰伦 - 青花瓷.mp3')

        # 同名音频不覆盖返回 409
        r_dup = self.client.post(
            '/api/v1/music/library/upload',
            files=[('files', ('周杰伦 - 青花瓷.mp3', b'OTHER', 'audio/mpeg'))],
        )
        self.assertEqual(r_dup.status_code, 409)

        # 上传视频 MV 返回 422 拒绝
        r_vid = self.client.post(
            '/api/v1/music/library/upload',
            files=[('files', ('mv.mp4', b'VID', 'video/mp4'))],
        )
        self.assertEqual(r_vid.status_code, 422)

        # 本地曲库模糊搜错字歌词命中并返回时间点
        r_search = self.client.get('/api/v1/music/library?q=天青色登烟雨')
        self.assertEqual(r_search.status_code, 200)
        self.assertEqual(len(r_search.json()['items']), 1)
        self.assertAlmostEqual(r_search.json()['items'][0]['matched_time'], 25.8, places=1)

        # 播放与附件下载本地音频
        tid = track['id']
        r_play = self.client.get(f'/api/v1/music/library/{tid}/audio')
        self.assertEqual(r_play.status_code, 200)
        self.assertEqual(r_play.content, b'FAKE_MP3_PAYLOAD_DATA')
        r_dl = self.client.get(f'/api/v1/music/library/{tid}/audio?download=1')
        self.assertIn('attachment;', r_dl.headers.get('content-disposition', ''))

        # 歌单创建、加歌、查询、排序、移除、删除（不删磁盘原文件）
        r_pl = self.client.post('/api/v1/music/playlists', json={'name': '夜听', 'description': '安静听歌'})
        self.assertEqual(r_pl.status_code, 201)
        pid = r_pl.json()['id']
        self.assertEqual(self.client.post('/api/v1/music/playlists', json={'name': '夜听'}).status_code, 409)
        self.assertEqual(self.client.post(f'/api/v1/music/playlists/{pid}/tracks', json={'track_ids': [tid]}).json()['added'], 1)

        pl_tracks = self.client.get(f'/api/v1/music/playlists/{pid}/tracks?q=青花').json()['items']
        self.assertEqual(len(pl_tracks), 1)
        manifest2 = json.loads(manifest_file.read_text('utf-8'))
        self.assertEqual(manifest2['playlists'][0]['files'], ['周杰伦 - 青花瓷.mp3'])

        self.assertEqual(self.client.delete(f'/api/v1/music/playlists/{pid}').status_code, 200)
        self.assertTrue((self.mp3_root / '周杰伦 - 青花瓷.mp3').is_file())

        # 删除曲目同步移除磁盘音频与 .lrc
        self.assertEqual(self.client.delete(f'/api/v1/music/library/{tid}').status_code, 200)
        self.assertEqual(list(self.mp3_root.iterdir()), [])

    def test_music_frontend_assets_comply_with_constraints(self):
        html = self.client.get('/music').text
        css = self.client.get('/music/static/style.css').text
        js = self.client.get('/music/static/app.js').text
        self.assertIn('声轨', html)
        self.assertNotIn('fonts.googleapis.com', html)
        self.assertNotIn('<video', html.lower())
        self.assertNotIn('<select', html.lower())
        self.assertNotIn('window.alert(', js)
        self.assertNotIn('window.confirm(', js)
        self.assertNotIn('alert(', js)
        self.assertIn('audio/mpeg', str(music_sources.EXT_TO_MIME))
        self.assertIn('--bg:', css)


if __name__ == '__main__':
    unittest.main()
