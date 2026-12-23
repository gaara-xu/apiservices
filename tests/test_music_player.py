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
        self.background_jobs: dict[str, dict] = {}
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

        if s.startswith('SELECT id, source, title, artist, album, lyric_source FROM music_tracks WHERE id='):
            row = self.db.tracks.get(params[0])
            self._rows = [
                {
                    'id': row['id'],
                    'source': row['source'],
                    'title': row['title'],
                    'artist': row['artist'],
                    'album': row['album'],
                    'lyric_source': row.get('lyric_source', ''),
                }
            ] if row else []
        elif s.startswith('SELECT id, source, title, artist, album, lyric_source FROM music_tracks WHERE rel_path_hash='):
            h = params[0]
            self._rows = [
                {
                    'id': t['id'],
                    'source': t['source'],
                    'title': t['title'],
                    'artist': t['artist'],
                    'album': t['album'],
                    'lyric_source': t.get('lyric_source', ''),
                }
                for t in self.db.tracks.values()
                if t['rel_path_hash'] == h
            ]
        elif s.startswith('INSERT INTO music_tracks('):
            cols = [
                'id', 'rel_path', 'rel_path_hash', 'lyric_rel_path', 'lyric_source', 'title', 'artist', 'album',
                'source', 'playlist_ids_json', 'ext', 'size_bytes', 'duration_sec', 'bitrate_kbps',
                'sample_rate_hz', 'file_mtime_ns', 'lyric_text', 'lyric_lines_json', 'title_pinyin',
                'title_initials', 'artist_pinyin', 'lyric_pinyin',
            ]
            row = dict(zip(cols, params))
            row.setdefault('favorite', 0)
            row.setdefault('play_count', 0)
            row.setdefault('last_played_at', None)
            row.setdefault('tags', '')
            row.setdefault('note', '')
            row['created_at'] = '2026-12-17 13:00:00'
            row['updated_at'] = '2026-12-17 13:00:00'
            self.db.tracks[row['id']] = row
            self.rowcount = 1
        elif s.startswith('UPDATE music_tracks SET lyric_source=%s WHERE id='):
            lsrc, tid = params
            if tid in self.db.tracks:
                self.db.tracks[tid]['lyric_source'] = lsrc
                self.rowcount = 1
        elif s.startswith('UPDATE music_tracks SET favorite=%s WHERE id='):
            fav, tid = params
            if tid in self.db.tracks:
                self.db.tracks[tid]['favorite'] = int(fav)
                self.rowcount = 1
        elif s.startswith('UPDATE music_tracks SET playlist_ids_json='):
            pl_json, tid = params
            if tid in self.db.tracks:
                self.db.tracks[tid]['playlist_ids_json'] = pl_json
                self.rowcount = 1
        elif s.startswith('UPDATE music_tracks SET play_count=play_count+1'):
            played_at, tid = params
            if tid in self.db.tracks:
                self.db.tracks[tid]['play_count'] = int(self.db.tracks[tid].get('play_count') or 0) + 1
                self.db.tracks[tid]['last_played_at'] = played_at
                self.rowcount = 1
        elif s.startswith('UPDATE music_tracks SET title=%s, artist=%s, album=%s, favorite=%s, tags=%s, note=%s, title_pinyin=%s'):
            keys = ['title', 'artist', 'album', 'favorite', 'tags', 'note', 'title_pinyin', 'title_initials', 'artist_pinyin']
            tid = params[-1]
            row = self.db.tracks[tid]
            for k, v in zip(keys, params[:-1]):
                row[k] = v
            self.rowcount = 1
        elif s.startswith('UPDATE music_tracks SET title=%s, artist=%s, album=%s, favorite=%s, tags=%s, note=%s WHERE id='):
            keys = ['title', 'artist', 'album', 'favorite', 'tags', 'note']
            tid = params[-1]
            row = self.db.tracks[tid]
            for k, v in zip(keys, params[:-1]):
                row[k] = v
            self.rowcount = 1
        elif s.startswith('UPDATE music_tracks SET'):
            tid = params[-1]
            row = self.db.tracks[tid]
            keys = [
                'rel_path', 'rel_path_hash', 'lyric_rel_path', 'lyric_source', 'title', 'artist', 'album', 'source', 'ext',
                'size_bytes', 'duration_sec', 'bitrate_kbps', 'sample_rate_hz', 'file_mtime_ns', 'lyric_text',
                'lyric_lines_json', 'title_pinyin', 'title_initials', 'artist_pinyin', 'lyric_pinyin',
            ]
            for k, v in zip(keys, params[:-1]):
                row[k] = v
            self.rowcount = 1
        elif s.startswith('SELECT play_count, last_played_at FROM music_tracks WHERE id='):
            row = self.db.tracks.get(params[0])
            self._rows = [{'play_count': row.get('play_count', 0), 'last_played_at': row.get('last_played_at')}] if row else []
        elif s.startswith('SELECT * FROM music_tracks WHERE id='):
            row = self.db.tracks.get(params[0])
            self._rows = [dict(row)] if row else []
        elif s.startswith('SELECT id FROM music_tracks WHERE lyric_rel_path=%s AND id!='):
            lrc_rel, exclude_tid = params
            self._rows = [
                {'id': t['id']}
                for t in self.db.tracks.values()
                if t.get('lyric_rel_path') == lrc_rel and t['id'] != exclude_tid
            ]
        elif s.startswith('SELECT id FROM music_tracks WHERE id='):
            row = self.db.tracks.get(params[0])
            self._rows = [{'id': row['id']}] if row else []
        elif s == 'SELECT id FROM music_tracks':
            self._rows = [{'id': tid} for tid in self.db.tracks]
        elif s.startswith('SELECT id, rel_path, lyric_rel_path, file_mtime_ns'):
            self._rows = [dict(t) for t in self.db.tracks.values()]
        elif s.startswith('SELECT * FROM music_tracks ORDER BY created_at DESC'):
            rows = [dict(t) for t in self.db.tracks.values()]
            rows.sort(key=lambda x: x.get('id', ''))
            rows.sort(key=lambda x: str(x.get('created_at') or ''), reverse=True)
            self._rows = rows
        elif s.startswith('SELECT * FROM music_tracks ORDER BY'):
            rows = [dict(t) for t in self.db.tracks.values()]
            rows.sort(key=lambda x: x.get('id', ''))
            rows.sort(key=lambda x: str(x.get('updated_at') or ''), reverse=True)
            self._rows = rows
        elif s.startswith('DELETE FROM music_tracks WHERE id='):
            tid = params[0]
            if tid in self.db.tracks:
                del self.db.tracks[tid]
                for key in [k for k in self.db.playlist_items if k[1] == tid]:
                    del self.db.playlist_items[key]
                self.rowcount = 1
        elif s.startswith('SELECT p.id, p.name, p.description'):
            out = []
            for pid in sorted(self.db.playlists):
                p = dict(self.db.playlists[pid])
                p['track_count'] = sum(1 for k in self.db.playlist_items if k[0] == pid)
                out.append(p)
            self._rows = out
        elif s.startswith('SELECT id, name FROM music_playlists'):
            self._rows = [{'id': pid, 'name': self.db.playlists[pid]['name']} for pid in sorted(self.db.playlists)]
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
                'created_at': '2026-12-17 13:00:00',
                'updated_at': '2026-12-17 13:00:00',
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
        elif s.startswith('SELECT track_id, playlist_id FROM music_playlist_items WHERE track_id IN'):
            target_set = set(params)
            items = [v for v in self.db.playlist_items.values() if v['track_id'] in target_set]
            items.sort(key=lambda x: (x['track_id'], x['playlist_id']))
            self._rows = [{'track_id': it['track_id'], 'playlist_id': it['playlist_id']} for it in items]
        elif s.startswith('SELECT playlist_id FROM music_playlist_items WHERE track_id='):
            tid = params[0]
            self._rows = [{'playlist_id': v['playlist_id']} for v in self.db.playlist_items.values() if v['track_id'] == tid]
        elif s.startswith('SELECT track_id FROM music_playlist_items WHERE playlist_id='):
            pid = int(params[0])
            self._rows = [{'track_id': v['track_id']} for v in self.db.playlist_items.values() if v['playlist_id'] == pid]
        elif s.startswith('SELECT COALESCE(MAX(position), -1) + 1 AS pos'):
            pid = int(params[0])
            positions = [v['position'] for k, v in self.db.playlist_items.items() if k[0] == pid]
            self._rows = [{'pos': (max(positions) + 1) if positions else 0}]
        elif s.startswith('INSERT IGNORE INTO music_playlist_items('):
            pid, tid, pos = int(params[0]), params[1], int(params[2])
            if (pid, tid) not in self.db.playlist_items:
                self.db.playlist_items[(pid, tid)] = {'playlist_id': pid, 'track_id': tid, 'position': pos}
                self.rowcount = 1
        elif s.startswith('INSERT IGNORE INTO background_jobs('):
            jid, kind, group_id, payload = params
            if jid not in self.db.background_jobs:
                from datetime import datetime
                now_str = datetime.now().isoformat(sep=' ', timespec='seconds')
                self.db.background_jobs[jid] = {
                    'id': jid,
                    'kind': kind,
                    'group_id': group_id,
                    'payload': payload,
                    'state': 'pending',
                    'result': None,
                    'error': None,
                    'attempts': 0,
                    'created_at': now_str,
                    'updated_at': now_str,
                }
                self.rowcount = 1
        elif s.startswith("SELECT id, state FROM background_jobs WHERE kind=%s AND group_id=%s AND state IN ('pending','running')"):
            kind, gid = params
            matched = [
                {'id': j['id'], 'state': j['state']}
                for j in self.db.background_jobs.values()
                if j['kind'] == kind and j['group_id'] == gid and j['state'] in ('pending', 'running')
            ]
            self._rows = matched[:1]
        elif s.startswith("SELECT id, payload, updated_at FROM background_jobs WHERE kind=%s AND group_id=%s AND state='completed'"):
            kind, gid = params
            matched = [
                {'id': j['id'], 'payload': j['payload'], 'updated_at': j['updated_at']}
                for j in self.db.background_jobs.values()
                if j['kind'] == kind and j['group_id'] == gid and j['state'] == 'completed'
            ]
            self._rows = matched[:1]
        elif s.startswith('SELECT id, group_id, payload, state, result, error, attempts, created_at, updated_at FROM background_jobs WHERE kind='):
            kind, limit = params[0], int(params[1])
            matched = [dict(j) for j in self.db.background_jobs.values() if j['kind'] == kind]
            matched.sort(key=lambda x: str(x.get('updated_at') or ''), reverse=True)
            self._rows = matched[:limit]
        elif s.startswith('SELECT id, group_id FROM background_jobs WHERE id=%s AND kind='):
            jid, kind = params
            j = self.db.background_jobs.get(jid)
            self._rows = [{'id': j['id'], 'group_id': j['group_id']}] if (j and j['kind'] == kind) else []
        elif s.startswith('DELETE FROM background_jobs WHERE id=%s AND kind='):
            jid, kind = params
            j = self.db.background_jobs.get(jid)
            if j and j['kind'] == kind:
                del self.db.background_jobs[jid]
                self.rowcount = 1
        elif s.startswith("SELECT id, group_id FROM background_jobs WHERE kind=%s AND state IN ('completed','failed')"):
            kind = params[0]
            self._rows = [
                {'id': j['id'], 'group_id': j['group_id']}
                for j in self.db.background_jobs.values()
                if j['kind'] == kind and j['state'] in ('completed', 'failed')
            ]
        elif s.startswith('SELECT id, group_id FROM background_jobs WHERE kind='):
            kind = params[0]
            self._rows = [
                {'id': j['id'], 'group_id': j['group_id']}
                for j in self.db.background_jobs.values()
                if j['kind'] == kind
            ]
        elif s.startswith("DELETE FROM background_jobs WHERE kind=%s AND state IN ('completed','failed')"):
            kind = params[0]
            victims = [
                jid for jid, j in self.db.background_jobs.items()
                if j['kind'] == kind and j['state'] in ('completed', 'failed')
            ]
            for jid in victims:
                del self.db.background_jobs[jid]
            self.rowcount = len(victims)
        elif s.startswith('DELETE FROM background_jobs WHERE kind='):
            kind = params[0]
            victims = [jid for jid, j in self.db.background_jobs.items() if j['kind'] == kind]
            for jid in victims:
                del self.db.background_jobs[jid]
            self.rowcount = len(victims)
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

        # 核验 mp3/ 目录绝对纯净：只存在这两个文件，且不再生成冗余 library.json
        mp3_entries = sorted(p.name for p in self.mp3_root.iterdir())
        self.assertEqual(mp3_entries, ['周杰伦 - 青花瓷.lrc', '周杰伦 - 青花瓷.mp3'])
        self.assertFalse((self.state_root / 'library.json').exists())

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
        self.assertEqual(r_search.json()['items'][0]['lyric_source'], 'lrc_file')

        # 播放与附件下载本地音频，并记录播放次数
        tid = track['id']
        r_play = self.client.get(f'/api/v1/music/library/{tid}/audio')
        self.assertEqual(r_play.status_code, 200)
        self.assertEqual(r_play.content, b'FAKE_MP3_PAYLOAD_DATA')
        r_dl = self.client.get(f'/api/v1/music/library/{tid}/audio?download=1')
        self.assertIn('attachment;', r_dl.headers.get('content-disposition', ''))
        r_stat = self.client.post(f'/api/v1/music/library/{tid}/play')
        self.assertEqual(r_stat.status_code, 200)
        self.assertEqual(r_stat.json()['play_count'], 1)
        self.assertIsNotNone(r_stat.json()['last_played_at'])

        # 多个歌单指向同一首歌曲（DJ + 当前在听），mp3 目录仍仅保留唯一原文件
        r_pl1 = self.client.post('/api/v1/music/playlists', json={'name': 'DJ', 'description': '节奏'})
        r_pl2 = self.client.post('/api/v1/music/playlists', json={'name': '当前在听', 'description': '常听'})
        self.assertEqual(r_pl1.status_code, 201)
        self.assertEqual(r_pl2.status_code, 201)
        pid1, pid2 = r_pl1.json()['id'], r_pl2.json()['id']
        self.assertEqual(self.client.post('/api/v1/music/playlists', json={'name': 'DJ'}).status_code, 409)

        # 通过多歌单接口一次性归属两个歌单，同步落库 music_tracks.playlist_ids_json
        r_set_pl = self.client.put(f'/api/v1/music/library/{tid}/playlists', json={'playlist_ids': [pid1, pid2]})
        self.assertEqual(r_set_pl.status_code, 200)
        self.assertEqual(r_set_pl.json()['playlist_ids'], [pid1, pid2])
        self.assertEqual([p['name'] for p in r_set_pl.json()['playlists']], ['DJ', '当前在听'])
        self.assertEqual(json.loads(self.fake_db.tracks[tid]['playlist_ids_json']), [pid1, pid2])
        self.assertEqual(sorted(p.name for p in self.mp3_root.iterdir()), ['周杰伦 - 青花瓷.lrc', '周杰伦 - 青花瓷.mp3'])

        # 两个歌单均可查到同一首歌曲，且歌曲自身携带全部所属歌单列表
        pl1_tracks = self.client.get(f'/api/v1/music/playlists/{pid1}/tracks?q=青花').json()['items']
        pl2_tracks = self.client.get(f'/api/v1/music/playlists/{pid2}/tracks').json()['items']
        self.assertEqual(len(pl1_tracks), 1)
        self.assertEqual(len(pl2_tracks), 1)
        self.assertEqual(pl1_tracks[0]['id'], pl2_tracks[0]['id'])
        self.assertEqual(pl1_tracks[0]['playlist_ids'], [pid1, pid2])

        # 编辑歌曲总表信息（歌名、专辑、收藏、标签、备注）并验证按收藏/标签/歌单筛选
        r_patch = self.client.patch(
            f'/api/v1/music/library/{tid}',
            json={
                'title': '青花瓷 (Live)',
                'album': '我很忙',
                'favorite': True,
                'tags': '中国风,经典',
                'note': '循环必备',
            },
        )
        self.assertEqual(r_patch.status_code, 200)
        patched = r_patch.json()
        self.assertEqual(patched['title'], '青花瓷 (Live)')
        self.assertTrue(patched['favorite'])
        self.assertEqual(patched['tags'], '中国风,经典')
        self.assertEqual(patched['note'], '循环必备')
        self.assertEqual(patched['playlist_ids'], [pid1, pid2])

        self.assertEqual(len(self.client.get('/api/v1/music/library?favorite=1').json()['items']), 1)
        self.assertEqual(len(self.client.get('/api/v1/music/library?tag=中国风').json()['items']), 1)
        self.assertEqual(len(self.client.get(f'/api/v1/music/library?playlist_id={pid2}').json()['items']), 1)
        self.assertEqual(len(self.client.get('/api/v1/music/library?playlist_id=0').json()['items']), 0)

        # 删除歌单 DJ 后：歌曲原文件仍在、仍归属“当前在听”，且总表 playlist_ids_json 自动更新为 [pid2]
        self.assertEqual(self.client.delete(f'/api/v1/music/playlists/{pid1}').status_code, 200)
        self.assertTrue((self.mp3_root / '周杰伦 - 青花瓷.mp3').is_file())
        detail_after = self.client.get(f'/api/v1/music/library/{tid}').json()
        self.assertEqual(detail_after['playlist_ids'], [pid2])
        self.assertEqual(json.loads(self.fake_db.tracks[tid]['playlist_ids_json']), [pid2])

        # 上传新歌时直接指定多个 playlist_ids（逗号分隔）
        r_pl3 = self.client.post('/api/v1/music/playlists', json={'name': '钢琴曲'})
        pid3 = r_pl3.json()['id']
        r_up2 = self.client.post(
            '/api/v1/music/library/upload',
            data={'playlist_ids': f'{pid2},{pid3}'},
            files=[('files', ('夜的钢琴曲五.mp3', b'FAKE_PIANO_DATA', 'audio/mpeg'))],
        )
        self.assertEqual(r_up2.status_code, 201)
        track2 = r_up2.json()['items'][0]
        self.assertEqual(track2['playlist_ids'], [pid2, pid3])

        # 删除曲目同步移除磁盘音频与 .lrc
        self.assertEqual(self.client.delete(f'/api/v1/music/library/{tid}').status_code, 200)
        self.assertEqual(self.client.delete(f'/api/v1/music/library/{track2["id"]}').status_code, 200)
        self.assertEqual(list(self.mp3_root.iterdir()), [])

    def test_restore_missing_audio(self):
        """扫描保留缺失索引，跳过错误歌手和试听片段，补下载后继续按原 ID 分段播放。"""
        path = self.mp3_root / '陈小春-街角的晚风.flac'
        path.write_bytes(b'old')
        music_player.scan_mp3_library()
        row = next(iter(self.fake_db.tracks.values()))
        row.update(title='街角的晚风', artist='陈小春', duration_sec=240, play_count=26)
        path.unlink()
        music_player.scan_mp3_library()
        url = f"/api/v1/music/library/{row['id']}/audio"
        candidate = dict(song_name=row['title'], singers=row['artist'], ext='mp3', source_short='test')
        candidates = [dict(candidate, singers='其他歌手'), candidate, candidate]

        def download(song, part):
            """模拟音源返回完整的临时文件。"""
            part.parent.mkdir(parents=True, exist_ok=True)
            return part.write_bytes(b'restored')

        with mock.patch.object(music_player, 'resolve_best_quality_candidates', return_value=candidates), \
             mock.patch.object(music_player, '_stream_download_to_part', side_effect=download) as fetch, \
             mock.patch.object(music_player, 'MutagenFile', side_effect=[
                 types.SimpleNamespace(info=types.SimpleNamespace(length=n), tags=None) for n in (30, 240, 240)
             ]):
            response = self.client.get(url, headers={'Range': 'bytes=0-3'})
            self.assertEqual(response.status_code, 206)
            self.assertEqual(response.content, b'rest')
            self.assertEqual(self.client.get(url).content, b'restored')
            self.assertEqual(fetch.call_count, 2)
        self.assertEqual(row['play_count'], 26)
        self.assertEqual(row['rel_path'], path.with_suffix('.mp3').name)
        self.assertFalse(list(self.state_root.rglob('*.part')))

    def test_auto_scan_when_db_empty_and_migration_019_valid(self):
        """当数据库曲库为空但 /mp3 已有音频时，访问曲库自动扫描入库，且 019 迁移语句结构有效。"""
        (self.mp3_root / '陈奕迅 - 富士山下.mp3').write_bytes(b'FAKE_AUDIO_BYTES')
        (self.mp3_root / '陈奕迅 - 富士山下.lrc').write_text('[00:10.00]拦路雨偏似雪花\n', encoding='utf-8')
        resp = self.client.get('/api/v1/music/library')
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data['total'], 1)
        self.assertEqual(data['items'][0]['file'], '陈奕迅 - 富士山下.mp3')
        self.assertEqual(data['items'][0]['playlist_ids'], [])
        self.assertEqual(sorted(p.name for p in self.mp3_root.iterdir()), ['陈奕迅 - 富士山下.lrc', '陈奕迅 - 富士山下.mp3'])

        mig = (ROOT / 'services/api/migrations/019_music_track_info.sql').read_text(encoding='utf-8')
        stmts = [s.strip() for s in mig.split(';') if s.strip()]
        self.assertEqual(len(stmts), 3)
        self.assertIn('playlist_ids_json', stmts[0])
        self.assertIn('idx_music_playlist_track', stmts[1])
        self.assertIn('UPDATE music_tracks', stmts[2])

    def test_replace_local_track_audio_preserves_meta_playlists_and_lyrics(self):
        """单曲上传替换音频应原地保留曲目 ID、歌单归属、收藏、播放统计与备注，并安全迁移歌词与清理旧文件。"""
        r_pl = self.client.post('/api/v1/music/playlists', json={'name': '高品质收藏', 'description': ''})
        self.assertEqual(r_pl.status_code, 201)
        pid = r_pl.json()['id']

        r_up = self.client.post(
            '/api/v1/music/library/upload',
            data={'playlist_id': str(pid)},
            files=[
                ('files', ('周杰伦 - 晴天.mp3', b'OLD_MP3_BYTES', 'audio/mpeg')),
                ('files', ('周杰伦 - 晴天.lrc', '[00:05.00]故事的小黄花\n'.encode('utf-8'), 'text/plain')),
            ],
        )
        self.assertEqual(r_up.status_code, 201)
        tid = r_up.json()['items'][0]['id']

        # 设置收藏、自定义标签备注与播放计数
        r_patch = self.client.patch(
            f'/api/v1/music/library/{tid}',
            json={'title': '晴天（自定义）', 'artist': '周杰伦', 'favorite': True, 'tags': '华语,经典', 'note': '待升级无损'},
        )
        self.assertEqual(r_patch.status_code, 200)
        r_play = self.client.post(f'/api/v1/music/library/{tid}/play')
        self.assertEqual(r_play.status_code, 200)

        # 1. 同干名不同后缀替换（MP3 -> FLAC）：保留原 ID/歌单/收藏/统计/原 .lrc，删除旧 MP3
        r_rep1 = self.client.post(
            f'/api/v1/music/library/{tid}/replace',
            files={'file': ('周杰伦 - 晴天.flac', b'NEW_FLAC_DATA_BYTES', 'audio/flac')},
        )
        self.assertEqual(r_rep1.status_code, 200)
        body1 = r_rep1.json()
        self.assertEqual(body1['old_file'], '周杰伦 - 晴天.mp3')
        self.assertEqual(body1['new_file'], '周杰伦 - 晴天.flac')
        self.assertEqual(body1['old_ext'], 'mp3')
        self.assertEqual(body1['new_ext'], 'flac')
        self.assertTrue(body1['deleted_old_file'])
        tr1 = body1['track']
        self.assertEqual(tr1['id'], tid)
        self.assertEqual(tr1['title'], '晴天（自定义）')
        self.assertEqual(tr1['ext'], 'flac')
        self.assertTrue(tr1['lossless'])
        self.assertTrue(tr1['favorite'])
        self.assertEqual(tr1['play_count'], 1)
        self.assertEqual(tr1['tags'], '华语,经典')
        self.assertEqual(tr1['note'], '待升级无损')
        self.assertEqual(tr1['playlist_ids'], [pid])
        self.assertTrue(tr1['has_lyric'])
        self.assertEqual(sorted(p.name for p in self.mp3_root.iterdir()), ['周杰伦 - 晴天.flac', '周杰伦 - 晴天.lrc'])

        r_audio1 = self.client.get(f'/api/v1/music/library/{tid}/audio')
        self.assertEqual(r_audio1.status_code, 200)
        self.assertEqual(r_audio1.content, b'NEW_FLAC_DATA_BYTES')
        self.assertEqual(r_audio1.headers.get('cache-control'), 'no-cache')

        # 2. 更换主文件名替换（FLAC -> WAV）：自动迁移关联 .lrc 并清理旧 FLAC 与旧 .lrc
        r_rep2 = self.client.post(
            f'/api/v1/music/library/{tid}/replace',
            files={'file': ('周杰伦 - 晴天 (Hi-Res).wav', b'HI_RES_WAV_BYTES_V1', 'audio/wav')},
        )
        self.assertEqual(r_rep2.status_code, 200)
        tr2 = r_rep2.json()['track']
        self.assertEqual(tr2['id'], tid)
        self.assertEqual(tr2['file'], '周杰伦 - 晴天 (Hi-Res).wav')
        self.assertEqual(tr2['lyric_file'], '周杰伦 - 晴天 (Hi-Res).lrc')
        self.assertEqual(tr2['playlist_ids'], [pid])
        self.assertEqual(
            sorted(p.name for p in self.mp3_root.iterdir()),
            ['周杰伦 - 晴天 (Hi-Res).lrc', '周杰伦 - 晴天 (Hi-Res).wav'],
        )
        self.assertIn('故事的小黄花', (self.mp3_root / '周杰伦 - 晴天 (Hi-Res).lrc').read_text(encoding='utf-8'))

        # 3. 同名同后缀安全覆盖替换：允许覆盖当前曲目自身文件
        r_rep3 = self.client.post(
            f'/api/v1/music/library/{tid}/replace',
            files={'file': ('周杰伦 - 晴天 (Hi-Res).wav', b'HI_RES_WAV_BYTES_V2', 'audio/wav')},
        )
        self.assertEqual(r_rep3.status_code, 200)
        self.assertEqual(self.client.get(f'/api/v1/music/library/{tid}/audio').content, b'HI_RES_WAV_BYTES_V2')

        # 4. 冲突拦截、禁传 MV/非音频、空文件与不存在曲目
        r_other = self.client.post(
            '/api/v1/music/library/upload',
            files=[('files', ('林俊杰 - 江南.mp3', b'OTHER_SONG_BYTES', 'audio/mpeg'))],
        )
        self.assertEqual(r_other.status_code, 201)
        r_conflict = self.client.post(
            f'/api/v1/music/library/{tid}/replace',
            files={'file': ('林俊杰 - 江南.mp3', b'CONFLICT_BYTES', 'audio/mpeg')},
        )
        self.assertEqual(r_conflict.status_code, 409)
        self.assertEqual((self.mp3_root / '林俊杰 - 江南.mp3').read_bytes(), b'OTHER_SONG_BYTES')

        r_mv = self.client.post(
            f'/api/v1/music/library/{tid}/replace',
            files={'file': ('周杰伦 - 晴天.mp4', b'FAKE_MP4', 'video/mp4')},
        )
        self.assertEqual(r_mv.status_code, 415)

        r_lrc = self.client.post(
            f'/api/v1/music/library/{tid}/replace',
            files={'file': ('周杰伦 - 晴天.lrc', b'[00:01.00]x', 'text/plain')},
        )
        self.assertEqual(r_lrc.status_code, 415)

        r_empty = self.client.post(
            f'/api/v1/music/library/{tid}/replace',
            files={'file': ('周杰伦 - 晴天.flac', b'', 'audio/flac')},
        )
        self.assertEqual(r_empty.status_code, 422)

        r_missing = self.client.post(
            '/api/v1/music/library/not-exist-id/replace',
            files={'file': ('test.flac', b'ABC', 'audio/flac')},
        )
        self.assertEqual(r_missing.status_code, 404)
        self.assertFalse(list(self.state_root.rglob('*.part')))
        self.assertFalse(list(self.state_root.rglob('*.bak')))

    def test_lrc_offset_parsing_cleaning_and_duration_matching(self):
        """验证 LRC [offset] 偏移解析、杂项元标签清理、时长覆盖校验与候选版本/时长打分。"""
        raw = '\ufeff[id:$00000000]\n[hash:abc]\n[offset:+2000]\n[00:10.00]第一句&apos;测试\n[00:25.50]第二句\n'
        cleaned = music_fuzzy.clean_lrc_text(raw)
        self.assertNotIn('[id:$00000000]', cleaned)
        self.assertNotIn('[hash:abc]', cleaned)
        self.assertIn("第一句'测试", cleaned)
        lines = music_fuzzy.parse_lrc_lines(cleaned)
        self.assertEqual(lines[0], [8.0, "第一句'测试"])
        self.assertEqual(lines[1], [23.5, '第二句'])

        # 负 offset 延后
        lines_delay = music_fuzzy.parse_lrc_lines('[offset:-1500]\n[00:10.00]延后测试\n')
        self.assertEqual(lines_delay[0], [11.5, '延后测试'])

        # 短版残缺歌词应被时长校验识别拒绝，原版完整歌词应通过
        short_lrc = '\n'.join(f'[0{i // 60}:{i % 60:02d}.00]短版第{i}句' for i in range(25, 160, 20))
        full_lrc = '\n'.join(f'[0{i // 60}:{i % 60:02d}.00]原版第{i}句' for i in range(40, 265, 25))
        self.assertFalse(music_fuzzy.lrc_matches_duration(short_lrc, 285.46))
        self.assertTrue(music_fuzzy.lrc_matches_duration(full_lrc, 285.46))

        # 候选打分：原版时长与原唱必须显著高于 Remix/翻唱短版
        s_orig = music_fuzzy._score_lyric_candidate('清明上河图', '李玉刚', 278.17, '清明上河图', '李玉刚', 274.0)
        s_remix = music_fuzzy._score_lyric_candidate('清明上河图', '李玉刚', 278.17, '清明上河图 (Remix版)', '李玉刚,吴赫伦', 226.45)
        s_cover = music_fuzzy._score_lyric_candidate('情罪', '陈瑞', 285.46, '情罪 (Cover 陈瑞)', '为爱奉行', 198.9)
        self.assertGreater(s_orig, s_remix + 60)
        self.assertLess(s_cover, 0)

    def test_online_fetch_lyric_prefers_duration_and_artist_matched_source(self):
        """多源抓词应按音频精确时长与歌手自动跳过网易云 Remix 短版，命中 QQ/酷狗原版歌词并支持接口重抓覆盖。"""
        import asyncio

        qq_cands = [{
            'provider': 'qq', 'songmid': 'qq_orig', 'title': '清明上河图', 'artist': '李玉刚', 'duration': 274.0,
            'score': music_fuzzy._score_lyric_candidate('清明上河图', '李玉刚', 278.17, '清明上河图', '李玉刚', 274.0),
        }]
        kugou_cands = [{
            'provider': 'kugou', 'hash': 'kg_dj', 'title': '清明上河图 (DJ版)', 'artist': 'DJ阿喵', 'duration': 155.0,
            'score': music_fuzzy._score_lyric_candidate('清明上河图', '李玉刚', 278.17, '清明上河图 (DJ版)', 'DJ阿喵', 155.0),
        }]
        netease_cands = [{
            'provider': 'netease', 'song_id': 'ne_remix', 'title': '清明上河图 (Remix版)', 'artist': '李玉刚,吴赫伦', 'duration': 226.45,
            'score': music_fuzzy._score_lyric_candidate('清明上河图', '李玉刚', 278.17, '清明上河图 (Remix版)', '李玉刚,吴赫伦', 226.45),
        }]
        orig_lrc = '\n'.join(f'[0{i // 60}:{i % 60:02d}.00]原版歌词第{i}句' for i in range(25, 240, 25))
        remix_lrc = '\n'.join(f'[0{i // 60}:{i % 60:02d}.00]改编歌词第{i}句' for i in range(2, 170, 20))

        async def fake_fetch_cand(cand, req_dur):
            return orig_lrc if cand['provider'] == 'qq' else remix_lrc

        with mock.patch.object(music_fuzzy, '_search_qq_lyric_candidates', new=mock.AsyncMock(return_value=qq_cands)), \
             mock.patch.object(music_fuzzy, '_search_kugou_lyric_candidates', new=mock.AsyncMock(return_value=kugou_cands)), \
             mock.patch.object(music_fuzzy, '_search_netease_lyric_candidates', new=mock.AsyncMock(return_value=netease_cands)), \
             mock.patch.object(music_fuzzy, '_fetch_candidate_lrc', side_effect=fake_fetch_cand):
            lrc, provider = asyncio.run(music_fuzzy.online_fetch_lyric('清明上河图', '李玉刚', duration_sec=278.17))
        self.assertEqual(provider, 'qq')
        self.assertIn('原版歌词', lrc)

        # 验证 /fetch-lyric 接口会把本地音频 duration_sec 透传给 online_fetch_lyric 并覆盖旧错版 .lrc
        audio_path = self.mp3_root / '李玉刚-清明上河图.flac'
        lrc_path = self.mp3_root / '李玉刚-清明上河图.lrc'
        audio_path.write_bytes(b'FAKE_FLAC')
        lrc_path.write_text(remix_lrc, encoding='utf-8')
        music_player.scan_mp3_library()
        row = next(iter(self.fake_db.tracks.values()))
        row['duration_sec'] = 278.17
        captured_kwargs = {}

        async def fake_online_fetch(title, artist='', proxy_url=None, duration_sec=None):
            captured_kwargs.update(title=title, artist=artist, duration_sec=duration_sec)
            return orig_lrc, 'qq'

        with mock.patch.object(music_player, 'online_fetch_lyric', side_effect=fake_online_fetch):
            resp = self.client.post(f"/api/v1/music/library/{row['id']}/fetch-lyric")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()['provider'], 'qq')
        self.assertAlmostEqual(captured_kwargs['duration_sec'], 278.17, places=2)
        self.assertIn('原版歌词', lrc_path.read_text(encoding='utf-8'))

    def test_music_frontend_assets_comply_with_constraints(self):
        html = self.client.get('/music').text
        css = self.client.get('/music/static/style.css').text
        js = self.client.get('/music/static/app.js').text
        self.assertIn('声轨', html)
        self.assertIn('replaceTrackAudioInput', html)
        self.assertIn('lyricSyncBar', html)
        self.assertIn('lyricOffsetSaveBtn', html)
        self.assertNotIn('fonts.googleapis.com', html)
        self.assertNotIn('<video', html.lower())
        self.assertNotIn('<select', html.lower())
        self.assertNotIn('window.alert(', js)
        self.assertNotIn('window.confirm(', js)
        self.assertNotIn('alert(', js)
        self.assertIn('上传替换音频', js)
        self.assertIn('replaceTrackAudioOnServer', js)
        self.assertIn('shiftLrcTimestamps', js)
        self.assertIn('adjustLyricOffset', js)
        self.assertIn('重新匹配歌词', js)
        self.assertIn('audio/mpeg', str(music_sources.EXT_TO_MIME))
        self.assertIn('--bg:', css)
        self.assertIn('.stage-lyrics{\n  position:relative;', css)


if __name__ == '__main__':
    unittest.main()
