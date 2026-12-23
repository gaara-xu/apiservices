"""110 音乐播放器后端：46 免登录多源流式搜歌、Range 音频代理、纯音频上传、歌单与模糊搜索。"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import tempfile
import threading
import time
from typing import Any
from urllib.parse import quote
import uuid

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
import httpx
from pydantic import BaseModel, Field

from . import background
from .db import connect
from .music_charts import (
    CHART_DEF_MAP,
    DEFAULT_CHART_LIMIT,
    cleanup_music_tmp_files,
    delete_preview_cache,
    ensure_preview_audio,
    fetch_chart_track_lyric,
    get_chart_item,
    load_charts_cache,
    refresh_charts_cache,
    resolve_best_quality_candidates,
    _stream_download_to_part,
)
from .music_fuzzy import (
    build_track_index_fields,
    clean_lrc_text,
    fuzzy_search_tracks,
    lrc_matches_duration,
    normalize_text,
    online_fetch_lyric,
    online_lyric_lookup,
)
from .music_sources import (
    AUDIO_EXTS,
    DEFAULT_SOURCE_IDS,
    EXT_TO_MIME,
    LOSSLESS_EXTS,
    MAX_SOURCES_PER_SEARCH,
    MUSIC_SOURCES,
    PER_SOURCE_TIMEOUT,
    SOURCE_GROUPS,
    SOURCE_MAP,
    VIDEO_EXTS,
    build_isolated_client,
    httpx_proxy_for_region,
    is_allowed_audio_ext,
)

try:
    from mutagen import File as MutagenFile
except Exception:  # pragma: no cover - 缺少 mutagen 时回退文件名解析
    MutagenFile = None

router = APIRouter(tags=['音乐服务'])

STATIC_MUSIC_DIR = Path(__file__).parent / 'static' / 'music'
STATIC_ALLOWED_FILES = {'style.css': 'text/css; charset=utf-8', 'app.js': 'application/javascript; charset=utf-8'}
BEIJING_TZ = timezone(timedelta(hours=8))
_INVALID_FS_CHARS_RE = re.compile(r'[\x00-\x1f\\/:*?"<>|]')


def mp3_dir() -> Path:
    """返回纯净歌曲与歌词存放目录（默认 /resources/mp3，严格只放音频与 .lrc）。"""
    return Path(os.getenv('MUSIC_MP3_DIR', '/resources/mp3'))


def state_dir() -> Path:
    """返回音乐模块的非音频状态目录（默认 /resources/source/music，归于 source）。"""
    return Path(os.getenv('MUSIC_STATE_DIR', '/resources/source/music'))


def tmp_dir() -> Path:
    """返回下载与上传临时 .part 目录（位于 source 下，绝不污染 mp3/）。"""
    return state_dir() / 'tmp'


def work_dir() -> Path:
    """返回 musicdl 内部运行工作目录（位于 source 下，绝不污染 mp3/）。"""
    return state_dir() / 'work'


def _hash_rel_path(rel_path: str) -> str:
    """计算相对路径的 SHA-256 摘要，用作 MySQL 唯一索引键。"""
    return hashlib.sha256(rel_path.encode('utf-8')).hexdigest()


def validate_flat_filename(raw_name: str) -> str:
    """校验平铺上传文件名合法性，拒绝路径穿越并尽量保持用户原始文件名不变。"""
    text = str(raw_name or '').strip()
    if not text:
        raise HTTPException(422, '文件名不能为空')
    # 兼容 Windows 与 Unix 浏览器传来的文件夹相对路径，仅取末段文件名
    leaf = text.replace('\\', '/').split('/')[-1].strip()
    if not leaf or leaf in ('.', '..'):
        raise HTTPException(422, '文件名无效')
    if any(ord(ch) < 32 for ch in leaf) or '/' in leaf or '\\' in leaf:
        raise HTTPException(422, '文件名包含非法控制或路径字符')
    if len(leaf.encode('utf-8')) > 240:
        raise HTTPException(422, '文件名过长')
    return leaf


def _safe_download_stem(text: str) -> str:
    """清洗在线歌曲标题/歌手用于构造安全文件名，保留中文与常见符号。"""
    cleaned = _INVALID_FS_CHARS_RE.sub('_', (text or '').strip()).strip(' .')
    return cleaned[:100] or 'track'


def resolve_mp3_path(rel_path: str) -> Path:
    """将数据库记录的相对路径安全解析至 /resources/mp3 内部，防止路径穿越。"""
    root = mp3_dir().resolve()
    target = (root / rel_path).resolve()
    try:
        target.relative_to(root)
    except ValueError:
        raise HTTPException(400, '非法的文件路径') from None
    return target


def _parse_filename_meta(filename: str) -> tuple[str, str]:
    """当音频缺少 ID3/FLAC 标签时，按原始文件名优雅推导 (歌名, 歌手)，不修改文件名。"""
    stem = Path(filename).stem.strip()
    if ' - ' in stem:
        left, right = stem.split(' - ', 1)
        return left.strip() or stem, right.strip()
    return stem or '未知曲目', ''


def _read_lrc_text_file(lrc_path: Path) -> str:
    """以多种常见中文编码兼容读取本地 .lrc 歌词文件。"""
    if not lrc_path.is_file():
        return ''
    raw = lrc_path.read_bytes()
    for enc in ('utf-8-sig', 'utf-8', 'gb18030', 'gbk', 'utf-16'):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode('utf-8', errors='replace')


def extract_audio_metadata(file_path: Path, rel_path: str) -> dict[str, Any]:
    """用 mutagen 读取音频时长、码率、采样率、标签与内嵌歌词，缺失字段优雅回退文件名。"""
    fallback_title, fallback_artist = _parse_filename_meta(file_path.name)
    title = fallback_title
    artist = fallback_artist
    album = ''
    duration_sec: float | None = None
    bitrate_kbps: int | None = None
    sample_rate_hz: int | None = None
    embedded_lyric = ''

    if MutagenFile is not None:
        try:
            audio = MutagenFile(str(file_path))
            if audio is not None:
                info = getattr(audio, 'info', None)
                length = getattr(info, 'length', None)
                if isinstance(length, (int, float)) and length > 0:
                    duration_sec = round(float(length), 2)
                bitrate = getattr(info, 'bitrate', None)
                if isinstance(bitrate, (int, float)) and bitrate > 0:
                    bitrate_kbps = max(1, int(round(float(bitrate) / 1000.0)))
                sample_rate = getattr(info, 'sample_rate', None)
                if isinstance(sample_rate, (int, float)) and sample_rate > 0:
                    sample_rate_hz = int(sample_rate)
                tags = getattr(audio, 'tags', None)
                if tags:
                    def first_tag(*keys: str) -> str:
                        for k in keys:
                            val = tags.get(k)
                            if val is None:
                                continue
                            if isinstance(val, (list, tuple)) and val:
                                text = str(val[0]).strip()
                            else:
                                text = str(val).strip()
                            if text:
                                return text
                        return ''

                    t_val = first_tag('TIT2', 'title', 'TITLE', '\xa9nam')
                    a_val = first_tag('TPE1', 'artist', 'ARTIST', '\xa9ART')
                    al_val = first_tag('TALB', 'album', 'ALBUM', '\xa9alb')
                    if t_val:
                        title = t_val[:250]
                    if a_val:
                        artist = a_val[:250]
                    if al_val:
                        album = al_val[:250]

                    # 提取内嵌歌词（MP3 USLT / FLAC LYRICS / M4A ©lyr）
                    for k, v in tags.items():
                        kl = str(k).lower()
                        if kl.startswith('uslt') or kl in ('lyrics', 'unsyncedlyrics', '\xa9lyr'):
                            text_attr = getattr(v, 'text', None)
                            if isinstance(text_attr, str) and text_attr.strip():
                                embedded_lyric = text_attr.strip()
                                break
                            if isinstance(v, (list, tuple)) and v and str(v[0]).strip():
                                embedded_lyric = str(v[0]).strip()
                                break
                            if isinstance(v, str) and v.strip():
                                embedded_lyric = v.strip()
                                break
        except Exception:
            logging.debug('读取音频标签失败，回退文件名: %s', rel_path)

    # 优先读取同目录同名 .lrc 歌词文件
    lrc_candidate = file_path.with_suffix('.lrc')
    lyric_rel_path: str | None = None
    lyric_source = ''
    lrc_content = ''
    if lrc_candidate.is_file():
        lyric_rel_path = Path(rel_path).with_suffix('.lrc').as_posix()
        lrc_content = _read_lrc_text_file(lrc_candidate)
        lyric_source = 'lrc_file'
    elif embedded_lyric:
        lrc_content = embedded_lyric
        lyric_source = 'embedded'

    stat = file_path.stat()
    ext = file_path.suffix.lstrip('.').lower()
    return {
        'rel_path': rel_path,
        'lyric_rel_path': lyric_rel_path,
        'lyric_source': lyric_source,
        'title': title,
        'artist': artist,
        'album': album,
        'ext': ext,
        'size_bytes': stat.st_size,
        'duration_sec': duration_sec,
        'bitrate_kbps': bitrate_kbps,
        'sample_rate_hz': sample_rate_hz,
        'file_mtime_ns': stat.st_mtime_ns,
        'lrc_content': lrc_content,
    }


def _atomic_write_bytes(target: Path, data: bytes, temp_root: Path) -> None:
    """先写入独立临时目录的 .part 文件，再原子移动至目标路径，确保 mp3/ 不留碎片。"""
    temp_root.mkdir(parents=True, exist_ok=True)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix='part-', suffix='.part', dir=str(temp_root))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, 'wb') as fp:
            fp.write(data)
            fp.flush()
        try:
            os.replace(tmp_path, target)
        except OSError:
            # 跨文件系统挂载点回退：复制后删临时文件
            shutil.copy2(tmp_path, target)
            tmp_path.unlink(missing_ok=True)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _move_part_to_target(part_path: Path, target: Path) -> None:
    """将已完整落盘的临时文件原子移动至最终位置，跨卷时自动回退安全复制。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.replace(part_path, target)
    except OSError:
        shutil.copy2(part_path, target)
        part_path.unlink(missing_ok=True)


def _parse_playlist_ids_param(playlist_id: int | None = None, playlist_ids: list[int] | str | None = None) -> list[int]:
    """合并解析单歌单 ID 与多歌单 ID 列表（支持整型列表、JSON 数组或逗号分隔串），返回去重保序的正整数列表。"""
    raw_items: list[Any] = []
    if playlist_id is not None:
        raw_items.append(playlist_id)
    if isinstance(playlist_ids, list):
        raw_items.extend(playlist_ids)
    elif isinstance(playlist_ids, str):
        text = playlist_ids.strip()
        if text:
            if text.startswith('['):
                try:
                    parsed = json.loads(text)
                    if isinstance(parsed, list):
                        raw_items.extend(parsed)
                except ValueError:
                    pass
            else:
                raw_items.extend(part.strip() for part in text.split(',') if part.strip())
    result: list[int] = []
    seen: set[int] = set()
    for item in raw_items:
        try:
            pid = int(item)
        except (TypeError, ValueError):
            continue
        if pid > 0 and pid not in seen:
            seen.add(pid)
            result.append(pid)
    return result


def _decode_playlist_ids_json(raw: Any) -> list[int]:
    """安全反序列化 music_tracks.playlist_ids_json 字段为整型歌单 ID 列表。"""
    if isinstance(raw, list):
        return _parse_playlist_ids_param(playlist_ids=raw)
    if not raw or not isinstance(raw, str):
        return []
    try:
        data = json.loads(raw)
        if isinstance(data, list):
            return _parse_playlist_ids_param(playlist_ids=data)
    except ValueError:
        pass
    return []


def _format_dt(val: Any) -> str | None:
    """将数据库日期时间值统一序列化为 ISO 字符串。"""
    if val is None:
        return None
    if isinstance(val, datetime):
        return val.isoformat(sep=' ', timespec='seconds')
    return str(val)


def _sync_track_playlist_ids(cur, track_ids: list[str] | set[str] | None = None) -> None:
    """将 music_playlist_items 中的最新多歌单归属同步回写至歌曲总表 music_tracks.playlist_ids_json。"""
    targets = list(dict.fromkeys(track_ids)) if track_ids is not None else None
    if targets is not None and not targets:
        return
    if targets is None:
        cur.execute('SELECT id FROM music_tracks')
        targets = [row['id'] for row in cur.fetchall()]
        if not targets:
            return
    placeholders = ','.join(['%s'] * len(targets))
    cur.execute(
        f'SELECT track_id, playlist_id FROM music_playlist_items '
        f'WHERE track_id IN ({placeholders}) ORDER BY track_id ASC, playlist_id ASC',
        tuple(targets),
    )
    grouped: dict[str, list[int]] = {tid: [] for tid in targets}
    for row in cur.fetchall():
        grouped.setdefault(row['track_id'], []).append(int(row['playlist_id']))
    for tid, pids in grouped.items():
        cur.execute(
            'UPDATE music_tracks SET playlist_ids_json=%s WHERE id=%s',
            (json.dumps(pids, ensure_ascii=False), tid),
        )


def _append_track_to_playlists(cur, track_id: str, playlist_ids: list[int]) -> list[int]:
    """将单首歌曲幂等追加至多个歌单（不复制文件），并同步更新 music_tracks.playlist_ids_json。"""
    if not playlist_ids:
        return []
    added_to: list[int] = []
    for pid in playlist_ids:
        cur.execute('SELECT id FROM music_playlists WHERE id=%s', (pid,))
        if not cur.fetchone():
            continue
        cur.execute(
            'SELECT COALESCE(MAX(position), -1) + 1 AS pos FROM music_playlist_items WHERE playlist_id=%s',
            (pid,),
        )
        pos = int(cur.fetchone()['pos'])
        cur.execute(
            'INSERT IGNORE INTO music_playlist_items(playlist_id, track_id, position) VALUES(%s,%s,%s)',
            (pid, track_id, pos),
        )
        added_to.append(pid)
    if added_to:
        _sync_track_playlist_ids(cur, [track_id])
    return added_to


def _set_track_playlists(cur, track_id: str, playlist_ids: list[int]) -> list[int]:
    """以目标集合原子更新单首歌曲所属的全部歌单（实现多歌单指向同一首歌），保留既有歌单内排序。"""
    valid_ids: list[int] = []
    for pid in playlist_ids:
        cur.execute('SELECT id FROM music_playlists WHERE id=%s', (pid,))
        if cur.fetchone():
            valid_ids.append(pid)
    target_set = set(valid_ids)
    cur.execute('SELECT playlist_id FROM music_playlist_items WHERE track_id=%s', (track_id,))
    current_set = {int(row['playlist_id']) for row in cur.fetchall()}

    for old_pid in current_set - target_set:
        cur.execute(
            'DELETE FROM music_playlist_items WHERE playlist_id=%s AND track_id=%s',
            (old_pid, track_id),
        )
    for new_pid in valid_ids:
        if new_pid in current_set:
            continue
        cur.execute(
            'SELECT COALESCE(MAX(position), -1) + 1 AS pos FROM music_playlist_items WHERE playlist_id=%s',
            (new_pid,),
        )
        pos = int(cur.fetchone()['pos'])
        cur.execute(
            'INSERT IGNORE INTO music_playlist_items(playlist_id, track_id, position) VALUES(%s,%s,%s)',
            (new_pid, track_id, pos),
        )
    _sync_track_playlist_ids(cur, [track_id])
    return sorted(target_set)


def _attach_playlists_to_rows(cur, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """批量加载歌曲所属歌单列表并挂载到每条曲目记录上，避免逐条 N+1 查询。"""
    if not rows:
        return rows
    cur.execute('SELECT id, name FROM music_playlists ORDER BY id ASC')
    pl_lookup = {int(pl['id']): {'id': int(pl['id']), 'name': pl['name']} for pl in cur.fetchall()}
    track_ids = [row['id'] for row in rows]
    placeholders = ','.join(['%s'] * len(track_ids))
    cur.execute(
        f'SELECT track_id, playlist_id FROM music_playlist_items '
        f'WHERE track_id IN ({placeholders}) ORDER BY playlist_id ASC',
        tuple(track_ids),
    )
    rel_map: dict[str, list[int]] = {}
    for item in cur.fetchall():
        rel_map.setdefault(item['track_id'], []).append(int(item['playlist_id']))

    for row in rows:
        tid = row['id']
        pids = rel_map.get(tid)
        if pids is None:
            pids = [pid for pid in _decode_playlist_ids_json(row.get('playlist_ids_json')) if pid in pl_lookup]
        else:
            pids = [pid for pid in pids if pid in pl_lookup]
        row['playlist_ids'] = pids
        row['playlists'] = [pl_lookup[pid] for pid in pids]
    return rows


def _parse_duration_seconds(val: Any) -> float | None:
    """将秒数或 mm:ss / hh:mm:ss 时长文本解析为浮点秒数，无法识别时返回 None。"""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val) if val > 0 else None
    text = str(val).strip()
    if not text:
        return None
    try:
        num = float(text)
        return num if num > 0 else None
    except ValueError:
        pass
    parts = text.split(':')
    if 2 <= len(parts) <= 3:
        try:
            nums = [float(p) for p in parts]
        except ValueError:
            return None
        if len(nums) == 2:
            sec = nums[0] * 60 + nums[1]
        else:
            sec = nums[0] * 3600 + nums[1] * 60 + nums[2]
        return sec if sec > 0 else None
    return None


def _format_duration_label(sec: float | None) -> str:
    """将秒数格式化为 mm:ss 字符串。"""
    if not sec or sec <= 0:
        return ''
    total = int(sec)
    return f'{total // 60}:{total % 60:02d}'


def _serialize_track_row(row: dict[str, Any]) -> dict[str, Any]:
    """将数据库歌曲总表记录转换为接口返回对象（包含完整元数据与多歌单归属）。"""
    tid = row['id']
    has_lyric = bool(row.get('lyric_rel_path') or (row.get('lyric_text') or '').strip())
    playlist_ids = row.get('playlist_ids')
    if playlist_ids is None:
        playlist_ids = _decode_playlist_ids_json(row.get('playlist_ids_json'))
    playlists = row.get('playlists') or []
    result = {
        'id': tid,
        'file': row['rel_path'],
        'lyric_file': row.get('lyric_rel_path'),
        'lyric_source': row.get('lyric_source') or '',
        'title': row.get('title') or Path(row['rel_path']).stem,
        'artist': row.get('artist') or '未知艺人',
        'album': row.get('album') or '',
        'source': row.get('source') or 'local',
        'ext': row.get('ext') or '',
        'lossless': str(row.get('ext') or '').lower() in LOSSLESS_EXTS,
        'size_bytes': int(row.get('size_bytes') or 0),
        'duration_sec': row.get('duration_sec'),
        'duration': _format_duration_label(row.get('duration_sec')),
        'bitrate_kbps': row.get('bitrate_kbps'),
        'sample_rate_hz': row.get('sample_rate_hz'),
        'favorite': bool(row.get('favorite')),
        'play_count': int(row.get('play_count') or 0),
        'last_played_at': _format_dt(row.get('last_played_at')),
        'tags': row.get('tags') or '',
        'note': row.get('note') or '',
        'playlist_ids': list(playlist_ids),
        'playlists': list(playlists),
        'has_lyric': has_lyric,
        'audio_url': f'/api/v1/music/library/{tid}/audio',
        'download_url': f'/api/v1/music/library/{tid}/audio?download=1',
        'lyric_url': f'/api/v1/music/library/{tid}/lyric',
        'created_at': _format_dt(row.get('created_at')),
        'updated_at': _format_dt(row.get('updated_at')),
    }
    for extra in ('match_score', 'match_field', 'match_type', 'matched_lyric', 'matched_time', 'position'):
        if extra in row:
            result[extra] = row[extra]
    return result


def upsert_track_from_file(
    cur,
    file_path: Path,
    rel_path: str,
    source: str = 'local',
    override_title: str | None = None,
    override_artist: str | None = None,
    override_album: str | None = None,
    override_lyric_source: str | None = None,
    preserve_user_meta: bool = False,
    replace_track_id: str | None = None,
) -> dict[str, Any]:
    """读取单个本地音频及其同名 .lrc 歌词，写入或更新 music_tracks 总表元数据与模糊索引，支持原地升级音质保留歌单与扩展信息。"""
    meta = extract_audio_metadata(file_path, rel_path)
    rel_hash = _hash_rel_path(rel_path)

    existing = None
    if replace_track_id:
        cur.execute(
            'SELECT id, source, title, artist, album, lyric_source FROM music_tracks WHERE id=%s',
            (replace_track_id,),
        )
        existing = cur.fetchone()
    if existing is None:
        cur.execute(
            'SELECT id, source, title, artist, album, lyric_source FROM music_tracks WHERE rel_path_hash=%s',
            (rel_hash,),
        )
        existing = cur.fetchone()
    if existing and preserve_user_meta:
        title = (override_title or existing.get('title') or meta['title'] or Path(rel_path).stem)[:250]
        artist = (override_artist if override_artist is not None else (existing.get('artist') or meta['artist']))[:250]
        album = (override_album if override_album is not None else (existing.get('album') or meta['album']))[:250]
    else:
        title = (override_title or meta['title'] or Path(rel_path).stem)[:250]
        artist = (override_artist if override_artist is not None else meta['artist'])[:250]
        album = (override_album if override_album is not None else meta['album'])[:250]

    lyric_source = (
        override_lyric_source
        if override_lyric_source is not None
        else (meta['lyric_source'] or (existing.get('lyric_source') if existing else '') or '')
    )[:64]
    idx_fields = build_track_index_fields(title, artist, meta['lrc_content'])

    if existing:
        track_id = existing['id']
        keep_source = existing['source'] if source == 'local' and existing.get('source') else source
        cur.execute(
            '''UPDATE music_tracks SET rel_path=%s, rel_path_hash=%s, lyric_rel_path=%s, lyric_source=%s, title=%s, artist=%s, album=%s,
               source=%s, ext=%s, size_bytes=%s, duration_sec=%s, bitrate_kbps=%s, sample_rate_hz=%s, file_mtime_ns=%s,
               lyric_text=%s, lyric_lines_json=%s, title_pinyin=%s, title_initials=%s,
               artist_pinyin=%s, lyric_pinyin=%s WHERE id=%s''',
            (
                rel_path, rel_hash, meta['lyric_rel_path'], lyric_source, title, artist, album, keep_source,
                meta['ext'], meta['size_bytes'], meta['duration_sec'], meta['bitrate_kbps'], meta['sample_rate_hz'],
                meta['file_mtime_ns'], idx_fields['lyric_text'], idx_fields['lyric_lines_json'],
                idx_fields['title_pinyin'], idx_fields['title_initials'],
                idx_fields['artist_pinyin'], idx_fields['lyric_pinyin'], track_id,
            ),
        )
    else:
        track_id = str(uuid.uuid4())
        cur.execute(
            '''INSERT INTO music_tracks(
               id, rel_path, rel_path_hash, lyric_rel_path, lyric_source, title, artist, album, source,
               playlist_ids_json, ext, size_bytes, duration_sec, bitrate_kbps, sample_rate_hz, file_mtime_ns,
               lyric_text, lyric_lines_json, title_pinyin, title_initials, artist_pinyin, lyric_pinyin
               ) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)''',
            (
                track_id, rel_path, rel_hash, meta['lyric_rel_path'], lyric_source, title, artist, album, source,
                '[]', meta['ext'], meta['size_bytes'], meta['duration_sec'], meta['bitrate_kbps'],
                meta['sample_rate_hz'], meta['file_mtime_ns'], idx_fields['lyric_text'],
                idx_fields['lyric_lines_json'], idx_fields['title_pinyin'], idx_fields['title_initials'],
                idx_fields['artist_pinyin'], idx_fields['lyric_pinyin'],
            ),
        )
    cur.execute('SELECT * FROM music_tracks WHERE id=%s', (track_id,))
    return cur.fetchone()


def _has_audio_files_on_disk() -> bool:
    """快速探测 /resources/mp3 目录中是否存在合法纯音频文件。"""
    root = mp3_dir()
    if not root.is_dir():
        return False
    for path in root.rglob('*'):
        if path.is_symlink() or not path.is_file():
            continue
        if is_allowed_audio_ext(path.suffix.lstrip('.').lower()):
            return True
    return False


def scan_mp3_library() -> dict[str, int]:
    """扫描 /resources/mp3 目录保留缺失曲目的索引并同步新增或变更的音频与 .lrc 文件至 MySQL 歌曲总表，不向目录写入多余文件。"""
    root = mp3_dir()
    root.mkdir(parents=True, exist_ok=True)
    disk_files: dict[str, Path] = {}
    for path in sorted(root.rglob('*')):
        if path.is_symlink() or not path.is_file():
            continue
        ext = path.suffix.lstrip('.').lower()
        if not is_allowed_audio_ext(ext):
            continue
        rel = path.relative_to(root).as_posix()
        disk_files[rel] = path

    added = 0
    updated = 0
    removed = 0
    with connect() as conn, conn.cursor() as cur:
        cur.execute('SELECT id, rel_path, lyric_rel_path, file_mtime_ns, size_bytes FROM music_tracks')
        existing_map = {row['rel_path']: row for row in cur.fetchall()}

        # 缺失文件在播放时按原 ID 补下载，只有显式删除曲目才移除索引和歌单关系。
        # 增量同步新增或发生改动（音频或配对 .lrc 变化）的文件
        for rel, path in disk_files.items():
            stat = path.stat()
            lrc_path = path.with_suffix('.lrc')
            lrc_rel = Path(rel).with_suffix('.lrc').as_posix() if lrc_path.is_file() else None
            old = existing_map.get(rel)
            if old is None:
                upsert_track_from_file(cur, path, rel, source='local')
                added += 1
            else:
                lrc_changed = (old.get('lyric_rel_path') != lrc_rel)
                if lrc_path.is_file() and lrc_path.stat().st_mtime_ns > int(old.get('file_mtime_ns') or 0):
                    lrc_changed = True
                if (
                    int(old.get('file_mtime_ns') or 0) != stat.st_mtime_ns
                    or int(old.get('size_bytes') or 0) != stat.st_size
                    or lrc_changed
                ):
                    upsert_track_from_file(cur, path, rel, source='local', preserve_user_meta=True)
                    updated += 1
        _sync_track_playlist_ids(cur)
        conn.commit()
    return {'total': len(disk_files), 'added': added, 'updated': updated, 'removed': removed}


# ---------------------------------------------------------------------------
# 有界 TTL 在线曲目注册表与下载进度表（避免长期运行内存泄漏）
# ---------------------------------------------------------------------------
class TrackRegistry:
    """在线搜索结果的内存 TTL 缓存（有界 LRU，供播放与下载直连复用）。"""

    def __init__(self, max_items: int = 500, ttl_seconds: int = 7200) -> None:
        self._lock = threading.Lock()
        self._items: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._max_items = max_items
        self._ttl = ttl_seconds

    def _evict_locked(self, now: float) -> None:
        """清理过期与超出容量上限的旧曲目缓存。"""
        expired = [k for k, v in self._items.items() if now - v['created_at'] > self._ttl]
        for k in expired:
            self._items.pop(k, None)
        while len(self._items) >= self._max_items:
            self._items.popitem(last=False)

    def add(self, song_info: Any, source_id: str, client: Any) -> str:
        """登记单首在线搜索到的曲目并返回短 token。"""
        token = uuid.uuid4().hex[:16]
        headers = dict(getattr(client, 'default_download_headers', {}) or {})
        headers.update(dict(getattr(song_info, 'default_download_headers', {}) or {}))
        cookies = dict(getattr(client, 'default_download_cookies', {}) or {})
        cookies.update(dict(getattr(song_info, 'default_download_cookies', {}) or {}))
        meta = SOURCE_MAP.get(source_id, {})
        now = time.monotonic()
        with self._lock:
            self._evict_locked(now)
            self._items[token] = {
                'song_info': song_info,
                'source_id': source_id,
                'region': meta.get('region', 'cn'),
                'headers': headers,
                'cookies': cookies,
                'created_at': now,
            }
        return token

    def get(self, token: str) -> dict[str, Any] | None:
        """按 token 读取未过期的在线曲目上下文。"""
        now = time.monotonic()
        with self._lock:
            entry = self._items.get(token)
            if not entry:
                return None
            if now - entry['created_at'] > self._ttl:
                self._items.pop(token, None)
                return None
            self._items.move_to_end(token)
            return entry


class DownloadTracker:
    """后台分块下载任务的有界内存进度跟踪器，支持列表查询、取消拦截与记录删除。"""

    def __init__(self, max_items: int = 200, ttl_seconds: int = 86400) -> None:
        self._lock = threading.Lock()
        self._records: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._cancelled: set[str] = set()
        self._max_items = max_items
        self._ttl = ttl_seconds

    def _now_str(self) -> str:
        """返回北京时间格式化的时间戳字符串。"""
        return datetime.now(BEIJING_TZ).replace(tzinfo=None).isoformat(sep=' ', timespec='seconds')

    def update(self, download_id: str, **fields: Any) -> None:
        """更新指定下载任务进度字段并淘汰过期记录；已取消删除的任务不再回写。"""
        now = time.monotonic()
        ts = self._now_str()
        with self._lock:
            if download_id in self._cancelled:
                return
            expired = [k for k, v in self._records.items() if now - v.get('_mono', now) > self._ttl]
            for k in expired:
                self._records.pop(k, None)
            if download_id not in self._records:
                while len(self._records) >= self._max_items:
                    self._records.popitem(last=False)
                self._records[download_id] = {'created_at': ts}
            rec = self._records[download_id]
            rec.update(fields)
            rec['updated_at'] = ts
            rec['_mono'] = now
            self._records.move_to_end(download_id)

    def get(self, download_id: str) -> dict[str, Any] | None:
        """获取可供接口序列化的下载状态副本。"""
        with self._lock:
            rec = self._records.get(download_id)
            if not rec:
                return None
            return {k: v for k, v in rec.items() if k != '_mono'}

    def is_cancelled(self, download_id: str) -> bool:
        """检查任务是否已被用户在下载管理中删除或取消。"""
        with self._lock:
            return download_id in self._cancelled

    def cancel_and_delete(self, download_id: str) -> dict[str, Any] | None:
        """标记任务取消并从内存队列中删除，返回被删除的旧记录副本。"""
        with self._lock:
            if len(self._cancelled) > 2000:
                self._cancelled.clear()
            self._cancelled.add(download_id)
            rec = self._records.pop(download_id, None)
            if not rec:
                return None
            return {k: v for k, v in rec.items() if k != '_mono'}

    def list_items(self, include_internal: bool = False) -> list[tuple[str, dict[str, Any]]]:
        """按最近更新时间倒序列出内存下载任务，默认排除 upgrade- 内部辅助进度键。"""
        now = time.monotonic()
        with self._lock:
            expired = [k for k, v in self._records.items() if now - v.get('_mono', now) > self._ttl]
            for k in expired:
                self._records.pop(k, None)
            out: list[tuple[str, dict[str, Any]]] = []
            for did, rec in reversed(list(self._records.items())):
                if not include_internal and did.startswith('upgrade-'):
                    continue
                out.append((did, {k: v for k, v in rec.items() if k != '_mono'}))
            return out

    def clear(self, scope: str = 'completed') -> list[str]:
        """批量清空已完成/失败任务（scope=completed）或清空并取消全部内存任务（scope=all）。"""
        removed: list[str] = []
        with self._lock:
            for did in list(self._records.keys()):
                if did.startswith('upgrade-'):
                    continue
                rec = self._records[did]
                status = str(rec.get('status') or '')
                if scope == 'all' or status in ('done', 'error'):
                    self._records.pop(did, None)
                    self._cancelled.add(did)
                    removed.append(did)
        return removed


LYRIC_AUTO_FAILED_SOURCE = 'auto_failed'
_LYRIC_LOCKS_GUARD = threading.Lock()
_LYRIC_TRACK_LOCKS: dict[str, threading.Lock] = {}


def _get_lyric_fetch_lock(track_id: str) -> threading.Lock:
    """获取单曲歌词自动补抓互斥锁，避免同一曲目并发重复联网请求。"""
    with _LYRIC_LOCKS_GUARD:
        lock = _LYRIC_TRACK_LOCKS.get(track_id)
        if lock is None:
            lock = threading.Lock()
            _LYRIC_TRACK_LOCKS[track_id] = lock
        return lock


REGISTRY = TrackRegistry()
DOWNLOADS = DownloadTracker()


class _NullProgress:
    """替代 musicdl 内部 rich.Progress 的空对象，避免输出终端控制符。"""

    def add_task(self, *args: Any, **kwargs: Any) -> int:
        return 0

    def update(self, *args: Any, **kwargs: Any) -> None:
        return None

    def advance(self, *args: Any, **kwargs: Any) -> None:
        return None

    def __getattr__(self, _name: str):
        return lambda *args, **kwargs: None


def _track_payload(song_info: Any, token: str, source_id: str) -> dict[str, Any]:
    """将 musicdl 的 SongInfo 对象序列化为前端统一的在线曲目 JSON。"""
    def s(val: Any) -> str:
        return '' if val is None else str(val).strip()

    ext = s(getattr(song_info, 'ext', '')).lower().lstrip('.')
    meta = SOURCE_MAP.get(source_id, {})
    return {
        'token': token,
        'source_id': source_id,
        'source': meta.get('short', source_id),
        'source_label': meta.get('label', source_id),
        'region': meta.get('region', 'cn'),
        'song_name': s(getattr(song_info, 'song_name', '')) or '未知曲目',
        'singers': s(getattr(song_info, 'singers', '')) or '未知艺人',
        'album': s(getattr(song_info, 'album', '')),
        'ext': ext,
        'file_size': s(getattr(song_info, 'file_size', '')),
        'duration': s(getattr(song_info, 'duration', '')),
        'has_lyric': bool(s(getattr(song_info, 'lyric', ''))),
        'lossless': ext in LOSSLESS_EXTS,
        'stream_url': f'/api/v1/music/stream/{token}',
        'lyric_url': f'/api/v1/music/lyric/{token}',
    }


def _is_playable_song_info(song_info: Any) -> bool:
    """校验在线曲目是否包含合法 HTTP 纯音频直链，严格排除视频/MV 与 HLS。"""
    url = getattr(song_info, 'download_url', None)
    if not isinstance(url, str) or not url.startswith(('http://', 'https://')):
        return False
    protocol = str(getattr(song_info, 'protocol', 'HTTP') or 'HTTP').upper()
    if protocol not in ('HTTP', 'HTTPS', ''):
        return False
    ext = str(getattr(song_info, 'ext', '') or '').lower().lstrip('.')
    if ext in VIDEO_EXTS or (ext and not is_allowed_audio_ext(ext)):
        return False
    lower_url = url.lower().split('?', 1)[0]
    if any(lower_url.endswith('.' + v) for v in VIDEO_EXTS):
        return False
    return True


def _safe_client_search(client: Any, keyword: str, search_url: Any, overrides: dict[str, Any], bucket: list, progress: Any) -> None:
    """安全调用单个 musicdl 音源分页 _search，捕获平台瞬时异常避免中断其他源。"""
    try:
        try:
            client._search(
                keyword=keyword,
                search_url=search_url,
                request_overrides=dict(overrides),
                song_infos=bucket,
                progress=progress,
                progress_id=0,
            )
        except TypeError:
            client._search(
                keyword=keyword,
                search_url=search_url,
                request_overrides=dict(overrides),
                song_infos=bucket,
                progress=progress,
            )
    except Exception:
        logging.debug('音源 %s 单页搜索异常', getattr(client, 'source', 'unknown'), exc_info=True)


def _run_multi_source_search(
    keyword: str,
    sources: list[str],
    loop: asyncio.AbstractEventLoop,
    out_q: asyncio.Queue[str | None],
    stop_event: threading.Event,
) -> None:
    """在后台线程池中并发驱动多个免登录音乐源，逐条解析结果实时推入 SSE 异步队列。"""
    seen_lock = threading.Lock()
    seen_ids: set[str] = set()
    total_lock = threading.Lock()
    total_count = [0]

    def emit(event: str, data: dict[str, Any]) -> None:
        if stop_event.is_set():
            return
        frame = f'event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n'
        loop.call_soon_threadsafe(out_q.put_nowait, frame)

    def drain(buckets: list[list[Any]], cursors: list[int], source_id: str, client: Any) -> int:
        emitted = 0
        for i, bucket in enumerate(buckets):
            while cursors[i] < len(bucket) and not stop_event.is_set():
                song = bucket[cursors[i]]
                cursors[i] += 1
                if not _is_playable_song_info(song):
                    continue
                ident = f"{source_id}:{getattr(song, 'identifier', '')}:{getattr(song, 'download_url', '')}"
                with seen_lock:
                    if ident in seen_ids:
                        continue
                    seen_ids.add(ident)
                token = REGISTRY.add(song, source_id, client)
                emit('result', _track_payload(song, token, source_id))
                with total_lock:
                    total_count[0] += 1
                emitted += 1
        return emitted

    def worker(source_id: str) -> None:
        if stop_event.is_set():
            return
        meta = SOURCE_MAP[source_id]
        emit('source_start', {'source': source_id, 'label': meta['label'], 'region': meta['region']})
        try:
            client, overrides = build_isolated_client(source_id, work_dir())
            progress = _NullProgress()
            search_urls = client._constructsearchurls(keyword=keyword, rule={}, request_overrides=dict(overrides))
            if not search_urls:
                emit('source_done', {'source': source_id, 'count': 0, 'timed_out': False})
                return
            buckets: list[list[Any]] = [[] for _ in search_urls]
            threads: list[threading.Thread] = []
            for idx, surl in enumerate(search_urls):
                t = threading.Thread(
                    target=_safe_client_search,
                    args=(client, keyword, surl, overrides, buckets[idx], progress),
                    daemon=True,
                )
                t.start()
                threads.append(t)

            deadline = time.monotonic() + PER_SOURCE_TIMEOUT
            cursors = [0] * len(buckets)
            count = 0
            while not stop_event.is_set():
                count += drain(buckets, cursors, source_id, client)
                if not any(t.is_alive() for t in threads) or time.monotonic() >= deadline:
                    break
                time.sleep(0.12)
            if not stop_event.is_set():
                count += drain(buckets, cursors, source_id, client)
                timed_out = any(t.is_alive() for t in threads)
                emit('source_done', {'source': source_id, 'count': count, 'timed_out': timed_out})
        except Exception as exc:
            emit('source_error', {'source': source_id, 'message': str(exc)[:200]})

    try:
        with ThreadPoolExecutor(max_workers=min(6, max(1, len(sources)))) as pool:
            futures = [pool.submit(worker, sid) for sid in sources]
            for fut in futures:
                if stop_event.is_set():
                    break
                try:
                    fut.result(timeout=PER_SOURCE_TIMEOUT + 5)
                except Exception:
                    continue
        if not stop_event.is_set():
            emit('done', {'count': total_count[0]})
    finally:
        loop.call_soon_threadsafe(out_q.put_nowait, None)


# ---------------------------------------------------------------------------
# 请求模型定义
# ---------------------------------------------------------------------------
class DownloadRequest(BaseModel):
    token: str = Field(min_length=4, max_length=64)
    playlist_id: int | None = None
    playlist_ids: list[int] | None = None
    favorite: bool = False
    skip_if_exists: bool = False


class ChartDownloadRequest(BaseModel):
    """排行榜曲目下载/收藏请求：默认按最高音质自动顺序降级下载；skip_if_exists=True 时曲库已存在则仅更新数据库指向关系不重复下载。"""
    chart_id: str = Field(min_length=2, max_length=64)
    item_id: str = Field(min_length=4, max_length=64)
    playlist_id: int | None = None
    playlist_ids: list[int] | None = None
    favorite: bool = False
    skip_if_exists: bool = False


class TrackMetadataUpdate(BaseModel):
    """更新歌曲总表中的元数据、喜欢状态、标签、备注及所属多歌单列表。"""
    title: str | None = Field(default=None, min_length=1, max_length=250)
    artist: str | None = Field(default=None, max_length=250)
    album: str | None = Field(default=None, max_length=250)
    favorite: bool | None = None
    tags: str | None = Field(default=None, max_length=500)
    note: str | None = Field(default=None, max_length=500)
    playlist_ids: list[int] | None = None


class TrackPlaylistsBody(BaseModel):
    """一次性设置单首歌曲归属的全部歌单 ID 列表（实现多歌单指向同一首歌）。"""
    playlist_ids: list[int] = Field(default_factory=list, max_length=200)


class LyricSaveBody(BaseModel):
    lyric: str = Field(max_length=200000)


class PlaylistCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: str = Field(default='', max_length=500)


class PlaylistUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=500)


class PlaylistTrackAdd(BaseModel):
    track_ids: list[str] = Field(min_length=1, max_length=200)


class PlaylistOrderBody(BaseModel):
    track_ids: list[str] = Field(min_length=1)


# ---------------------------------------------------------------------------
# 页面与静态文件路由（不纳入 OpenAPI）
# ---------------------------------------------------------------------------
@router.get('/music', include_in_schema=False)
def music_page():
    """提供纯深色、无花哨背景、禁 MV 的双视图音乐播放器页面。"""
    return FileResponse(STATIC_MUSIC_DIR / 'index.html')


@router.get('/music/static/{filename}', include_in_schema=False)
def music_static(filename: str):
    """按白名单提供音乐播放器前端样式与脚本文件。"""
    media = STATIC_ALLOWED_FILES.get(filename)
    if not media:
        raise HTTPException(404, '资源不存在')
    return FileResponse(STATIC_MUSIC_DIR / filename, media_type=media)


# ---------------------------------------------------------------------------
# 音源、在线搜歌（歌名/歌词）与流式代理路由
# ---------------------------------------------------------------------------
@router.get('/api/v1/music/sources')
def list_sources():
    """列出全部 46 个免登录纯音频源与分组信息（国内源直连，海外源走代理）。"""
    return {
        'groups': SOURCE_GROUPS,
        'sources': MUSIC_SOURCES,
        'max_per_search': MAX_SOURCES_PER_SEARCH,
        'default_sources': DEFAULT_SOURCE_IDS,
    }


# ---------------------------------------------------------------------------
# 首页排行榜（酷我热歌/飙升 + 网易云热歌/飙升）：缓存读取、定时刷新、低音质临时试听、最高品质下载与临时清理
# ---------------------------------------------------------------------------
@router.get('/api/v1/music/charts')
def get_music_charts():
    """返回首页四个默认排行榜缓存（酷我热歌榜、酷我飙升榜、网易云热歌榜、网易云飙升榜，各 20 首）。"""
    return load_charts_cache()


@router.get('/api/v1/music/charts/refresh')
def refresh_music_charts(limit: int = Query(DEFAULT_CHART_LIMIT, ge=1, le=50)):
    """供定时任务调用的排行榜刷新接口：直连抓取最新榜单并更新缓存，单榜失败时自动保留旧缓存。"""
    res = refresh_charts_cache(limit=limit)
    if not res['refreshed'] and res['total_tracks'] == 0:
        raise HTTPException(502, '全部排行榜刷新失败且无可用旧缓存')
    return res


@router.get('/api/v1/music/charts/{chart_id}/tracks/{item_id}/preview')
async def preview_chart_track(chart_id: str, item_id: str):
    """试听排行榜曲目：在 source/music/tmp/preview 缓存低音质纯音频并支持 Range 拖动播放。"""
    if chart_id not in CHART_DEF_MAP:
        raise HTTPException(404, '排行榜不存在')
    item = get_chart_item(chart_id, item_id)
    if not item:
        raise HTTPException(404, '排行榜中未找到该曲目')
    try:
        audio_path = await asyncio.to_thread(ensure_preview_audio, chart_id, item)
    except Exception as exc:
        raise HTTPException(502, str(exc)[:240]) from None
    ext = audio_path.suffix.lstrip('.').lower()
    if not is_allowed_audio_ext(ext):
        raise HTTPException(415, '禁止播放非纯音频文件')
    media = EXT_TO_MIME.get(ext, 'audio/mpeg')
    return FileResponse(audio_path, media_type=media, headers={'Accept-Ranges': 'bytes', 'Cache-Control': 'no-cache'})


@router.get('/api/v1/music/charts/{chart_id}/tracks/{item_id}/lyric')
async def get_chart_track_lyric(chart_id: str, item_id: str):
    """获取排行榜曲目的 LRC 同步歌词（自动缓存于试听临时目录）。"""
    if chart_id not in CHART_DEF_MAP:
        raise HTTPException(404, '排行榜不存在')
    item = get_chart_item(chart_id, item_id)
    if not item:
        raise HTTPException(404, '排行榜中未找到该曲目')
    lyric = await fetch_chart_track_lyric(chart_id, item)
    return {'lyric': lyric}


def _run_chart_download_task(
    download_id: str,
    item: dict[str, Any],
    playlist_ids: list[int],
    favorite: bool = False,
    skip_if_exists: bool = False,
) -> None:
    """后台按最高品质顺序降级下载排行榜曲目：立即清试听缓存，保证 /resources/mp3 磁盘仅保留唯一音源文件，并写入收藏/歌单指向关系。"""
    song_name = str(item.get('song_name') or '未知曲目').strip()
    singers = str(item.get('singers') or '').strip()
    album = str(item.get('album') or '').strip()
    chart_id = item.get('chart_id')
    item_id = item.get('item_id')
    part_dir = tmp_dir()
    part_dir.mkdir(parents=True, exist_ok=True)
    part_path = part_dir / f'{download_id}.part'
    song_lock = _get_download_song_lock(song_name, singers)
    try:
        delete_preview_cache(chart_id=chart_id, item_id=item_id, song_name=song_name, singers=singers)
        with song_lock:
            existing_disk = _find_existing_song_on_disk(song_name, singers)
            if existing_disk and (skip_if_exists or existing_disk['ext'] in LOSSLESS_EXTS):
                _reuse_existing_unique_track(
                    download_id,
                    existing_disk,
                    song_name,
                    singers,
                    album,
                    playlist_ids,
                    raw_lrc='',
                    lyric_src='',
                    favorite=favorite,
                )
                return

            DOWNLOADS.update(download_id, status='downloading', name=f'{song_name}（匹配最高音质中）', downloaded=0, total=0, speed=0)
            candidates = resolve_best_quality_candidates(item)
            if not candidates:
                if existing_disk:
                    _reuse_existing_unique_track(
                        download_id,
                        existing_disk,
                        song_name,
                        singers,
                        album,
                        playlist_ids,
                        raw_lrc='',
                        lyric_src='',
                        favorite=favorite,
                    )
                    return
                raise RuntimeError('未在免登录音源中找到可下载的完整纯音频')

            if existing_disk and not _is_higher_quality(
                candidates[0]['ext'], int(candidates[0].get('size_bytes') or 0),
                existing_disk['ext'], existing_disk['size_bytes'],
            ):
                _reuse_existing_unique_track(
                    download_id,
                    existing_disk,
                    song_name,
                    singers,
                    album,
                    playlist_ids,
                    raw_lrc=str(candidates[0].get('lyric') or '').strip(),
                    lyric_src=candidates[0].get('source_short') or '',
                    favorite=favorite,
                )
                return

            chosen: dict[str, Any] | None = None
            done = 0
            last_err: Exception | None = None
            for cand in candidates[:6]:
                if DOWNLOADS.is_cancelled(download_id):
                    part_path.unlink(missing_ok=True)
                    return
                ext = cand['ext']
                fname = _canonical_download_filename(song_name, singers, ext)
                DOWNLOADS.update(
                    download_id,
                    status='downloading',
                    name=fname,
                    total=int(cand.get('size_bytes') or 0),
                    downloaded=0,
                    speed=0,
                )
                try:
                    done = _stream_download_to_part(
                        cand,
                        part_path,
                        on_progress=lambda d, t, sp: DOWNLOADS.update(download_id, downloaded=d, total=t, speed=sp),
                        should_cancel=lambda: DOWNLOADS.is_cancelled(download_id),
                    )
                    chosen = cand
                    break
                except Exception as exc:
                    part_path.unlink(missing_ok=True)
                    if DOWNLOADS.is_cancelled(download_id):
                        return
                    last_err = exc
                    continue

            if DOWNLOADS.is_cancelled(download_id):
                part_path.unlink(missing_ok=True)
                return

            if not chosen or done <= 0:
                if existing_disk:
                    _reuse_existing_unique_track(
                        download_id,
                        existing_disk,
                        song_name,
                        singers,
                        album,
                        playlist_ids,
                        raw_lrc='',
                        lyric_src='',
                        favorite=favorite,
                    )
                    return
                raise RuntimeError(f'全部音质候选下载失败: {last_err}')

            ext = chosen['ext']
            source_short = chosen.get('source_short') or item.get('platform') or 'online'
            audio_dur = extract_audio_metadata(part_path, f'tmp.{ext}').get('duration_sec') or _parse_duration_seconds(item.get('duration'))
            raw_lrc = clean_lrc_text(str(chosen.get('lyric') or ''))
            lyric_src = source_short if raw_lrc else ''
            if not raw_lrc or (audio_dur and not lrc_matches_duration(raw_lrc, audio_dur)):
                try:
                    fetched_lrc, fetched_provider = asyncio.run(
                        online_fetch_lyric(song_name, singers, duration_sec=audio_dur)
                    )
                    if fetched_lrc:
                        raw_lrc = fetched_lrc
                        lyric_src = fetched_provider or 'online'
                except Exception:
                    pass

            _commit_unique_downloaded_file(
                download_id=download_id,
                part_path=part_path,
                done_bytes=done,
                ext=ext,
                song_name=song_name,
                singers=singers,
                album=album,
                source_short=source_short,
                playlist_ids=playlist_ids,
                raw_lrc=raw_lrc,
                lyric_src=lyric_src,
                existing_disk=existing_disk,
                favorite=favorite,
            )
            delete_preview_cache(chart_id=chart_id, item_id=item_id, song_name=song_name, singers=singers)
    except Exception as exc:
        part_path.unlink(missing_ok=True)
        DOWNLOADS.update(download_id, status='error', message=str(exc)[:240])


@router.post('/api/v1/music/charts/download', status_code=202)
def download_chart_track(body: ChartDownloadRequest):
    """下载或收藏排行榜曲目：立即清理对应试听缓存；若 skip_if_exists=True 且磁盘已存在则零下载直接更新数据库收藏/歌单指向关系，否则按最高音质降级唯一落盘。"""
    if body.chart_id not in CHART_DEF_MAP:
        raise HTTPException(404, '排行榜不存在')
    item = get_chart_item(body.chart_id, body.item_id)
    if not item:
        raise HTTPException(404, '排行榜中未找到该曲目')
    song_name = str(item.get('song_name') or '未知曲目')
    singers = str(item.get('singers') or '')
    album = str(item.get('album') or '')
    # 点击下载/收藏瞬间即刻删除该歌曲已缓存的低音质试听文件
    removed_preview = delete_preview_cache(
        chart_id=body.chart_id,
        item_id=body.item_id,
        song_name=song_name,
        singers=singers,
    )
    target_playlists = _parse_playlist_ids_param(body.playlist_id, body.playlist_ids)
    # 添加收藏夹场景：磁盘/曲库已存在时直接同步更新数据库指向关系，不重复下载
    if body.skip_if_exists:
        linked = _link_existing_song_without_download(
            song_name=song_name,
            singers=singers,
            album=album,
            playlist_ids=target_playlists,
            favorite=body.favorite,
        )
        if linked is not None:
            return JSONResponse(
                status_code=200,
                content={**linked, 'removed_preview_files': removed_preview},
            )
    download_id = uuid.uuid4().hex[:16]
    DOWNLOADS.update(
        download_id,
        status='starting',
        queue_type='chart',
        title=song_name,
        artist=singers,
        name=song_name,
        downloaded=0,
        total=0,
        speed=0,
    )
    threading.Thread(
        target=_run_chart_download_task,
        args=(download_id, dict(item), target_playlists, body.favorite, body.skip_if_exists),
        daemon=True,
    ).start()
    return {'download_id': download_id, 'status': 'starting', 'removed_preview_files': removed_preview}


@router.get('/api/v1/music/tmp/cleanup')
def cleanup_tmp_files(max_age_hours: float = Query(0.0, ge=0.0, le=720.0)):
    """供定时任务调用的临时文件清理接口：删除试听低音质缓存及过期孤儿 .part 文件，绝不影响 /resources/mp3。"""
    return cleanup_music_tmp_files(max_age_hours=max_age_hours)


@router.get('/api/v1/music/lyric-lookup')
async def lyric_lookup(q: str = Query(..., min_length=2, max_length=120)):
    """免登录按歌词片段反查候选歌名与歌手（网易云+QQ直连，LRCLIB代理）。"""
    items = await online_lyric_lookup(q)
    return {'query': q.strip(), 'candidates': items}


@router.get('/api/v1/music/search')
async def search_online(
    request: Request,
    q: str = Query(..., min_length=1, max_length=120),
    sources: str = Query('', max_length=1000),
    mode: str = Query('song', pattern='^(song|lyric)$'),
):
    """SSE 流式多源搜歌：支持歌名搜索与免登录歌词反查联动，单次最多 10 源并发。"""
    keyword = q.strip()
    if not keyword:
        raise HTTPException(400, '请输入搜索关键词')
    requested = [s.strip() for s in sources.split(',') if s.strip() in SOURCE_MAP]
    if not requested:
        requested = list(DEFAULT_SOURCE_IDS)
    # 去重保序并限制并发源数量，防止单次全选 50 源打爆连接
    unique_sources = list(dict.fromkeys(requested))
    if len(unique_sources) > MAX_SOURCES_PER_SEARCH:
        raise HTTPException(422, f'单次搜索最多同时选择 {MAX_SOURCES_PER_SEARCH} 个音乐源')

    async def event_stream():
        yield 'retry: 10000\n\n'
        effective_keyword = keyword
        if mode == 'lyric':
            candidates = await online_lyric_lookup(keyword)
            yield f'event: lyric_candidates\ndata: {json.dumps({"query": keyword, "candidates": candidates}, ensure_ascii=False)}\n\n'
            if candidates:
                top = candidates[0]
                effective_keyword = f"{top['song_name']} {top['singers'].split(',')[0]}".strip()

        loop = asyncio.get_running_loop()
        out_q: asyncio.Queue[str | None] = asyncio.Queue()
        stop_event = threading.Event()
        runner = threading.Thread(
            target=_run_multi_source_search,
            args=(effective_keyword, unique_sources, loop, out_q, stop_event),
            daemon=True,
        )
        runner.start()
        try:
            while True:
                if await request.is_disconnected():
                    stop_event.set()
                    break
                try:
                    item = await asyncio.wait_for(out_q.get(), timeout=1.0)
                except asyncio.TimeoutError:
                    yield ': keepalive\n\n'
                    continue
                if item is None:
                    break
                yield item
        finally:
            stop_event.set()

    return StreamingResponse(
        event_stream(),
        media_type='text/event-stream',
        headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'},
    )


@router.get('/api/v1/music/stream/{token}')
async def stream_online_audio(token: str, request: Request):
    """异步流式代理在线纯音频并完整透传 Range 请求头（国内直连，海外走 1087，禁止视频流）。"""
    entry = REGISTRY.get(token)
    if not entry:
        raise HTTPException(404, '曲目已过期，请重新搜索')
    song = entry['song_info']
    url = getattr(song, 'download_url', None)
    if not isinstance(url, str) or not url.startswith(('http://', 'https://')):
        raise HTTPException(404, '该曲目无可用音频地址')

    headers = {str(k): str(v) for k, v in (entry.get('headers') or {}).items() if v is not None}
    range_header = request.headers.get('range')
    if range_header:
        headers['Range'] = range_header

    proxy = httpx_proxy_for_region(entry.get('region', 'cn'))
    client = httpx.AsyncClient(
        proxy=proxy,
        trust_env=False,
        verify=False,
        follow_redirects=True,
        timeout=httpx.Timeout(connect=10.0, read=30.0, write=10.0, pool=10.0),
    )
    try:
        req = client.build_request('GET', url, headers=headers, cookies=entry.get('cookies') or {})
        upstream = await client.send(req, stream=True)
    except Exception as exc:
        await client.aclose()
        raise HTTPException(502, f'上游音频拉取失败: {exc}') from None

    upstream_ct = (upstream.headers.get('content-type') or '').lower()
    if upstream_ct.startswith('video/'):
        await upstream.aclose()
        await client.aclose()
        raise HTTPException(415, '禁止播放视频或 MV 内容')

    ext = str(getattr(song, 'ext', '') or 'mp3').lower().lstrip('.')
    resp_headers: dict[str, str] = {
        'Content-Type': EXT_TO_MIME.get(ext, upstream.headers.get('content-type') or 'audio/mpeg'),
        'Accept-Ranges': 'bytes',
        'Cache-Control': 'no-cache',
    }
    for key in ('Content-Length', 'Content-Range'):
        if key in upstream.headers:
            resp_headers[key] = upstream.headers[key]

    async def body_iter():
        try:
            async for chunk in upstream.aiter_bytes(chunk_size=65536):
                if chunk:
                    yield chunk
        finally:
            await upstream.aclose()
            await client.aclose()

    return StreamingResponse(body_iter(), status_code=upstream.status_code, headers=resp_headers)


@router.get('/api/v1/music/lyric/{token}')
async def get_online_lyric(token: str, auto_fetch: int = Query(0, ge=0, le=1)):
    """获取在线搜索曲目的 LRC 歌词文本；auto_fetch=1 且原歌词为空时自动拉取一次，失败则标记不再重试。"""
    entry = REGISTRY.get(token)
    if not entry:
        return {'lyric': '', 'auto_fetched': False, 'auto_fetch_failed': False}
    song = entry['song_info']
    existing = str(getattr(song, 'lyric', '') or '').strip()
    if existing:
        return {'lyric': existing, 'auto_fetched': False, 'auto_fetch_failed': False}
    if not auto_fetch:
        return {'lyric': '', 'auto_fetched': False, 'auto_fetch_failed': bool(entry.get('lyric_auto_failed'))}
    if entry.get('lyric_auto_failed'):
        return {'lyric': '', 'auto_fetched': False, 'auto_fetch_failed': True}
    title = str(getattr(song, 'song_name', '') or '').strip()
    artist = str(getattr(song, 'singers', '') or '').strip()
    song_dur = _parse_duration_seconds(getattr(song, 'duration', None))
    try:
        lrc, provider = await online_fetch_lyric(title, artist, duration_sec=song_dur)
    except Exception:
        lrc, provider = '', ''
    if lrc:
        try:
            setattr(song, 'lyric', lrc)
        except Exception:
            pass
        return {'lyric': lrc, 'auto_fetched': True, 'auto_fetch_failed': False, 'provider': provider}
    entry['lyric_auto_failed'] = True
    return {'lyric': '', 'auto_fetched': False, 'auto_fetch_failed': True}


_DOWNLOAD_LOCKS_GUARD = threading.Lock()
_DOWNLOAD_SONG_LOCKS: dict[str, threading.Lock] = {}


def _get_download_song_lock(song_name: str, singers: str) -> threading.Lock:
    """获取按规范化歌曲键隔离的下载互斥锁，防止同一首歌并发点击下载写入多份副本。"""
    key = f'{normalize_text(song_name)}::{normalize_text(singers)}'
    with _DOWNLOAD_LOCKS_GUARD:
        lock = _DOWNLOAD_SONG_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _DOWNLOAD_SONG_LOCKS[key] = lock
        return lock


def _canonical_download_stem(song_name: str, singers: str) -> str:
    """构造唯一标准歌曲基础干名（不含扩展名与音源后缀），确保同一首歌在磁盘仅对应唯一文件名。"""
    clean_singer = singers.strip()
    if clean_singer and clean_singer != '未知艺人':
        return f'{_safe_download_stem(song_name)} - {_safe_download_stem(clean_singer)}'
    return _safe_download_stem(song_name)


def _canonical_download_filename(song_name: str, singers: str, ext: str) -> str:
    """构造唯一标准下载文件名（格式：歌名 - 歌手.扩展名），不附加 (2) 或音源后缀重复副本。"""
    return f'{_canonical_download_stem(song_name, singers)}.{ext.lower().lstrip(".")}'


def _is_higher_quality(new_ext: str, new_size: int, old_ext: str, old_size: int) -> bool:
    """判断新下载音质是否高于磁盘已有文件（无损 > 有损；同级有损时显著更大体积视为高码率升级）。"""
    new_lossless = new_ext.lower().lstrip('.') in LOSSLESS_EXTS
    old_lossless = old_ext.lower().lstrip('.') in LOSSLESS_EXTS
    if new_lossless != old_lossless:
        return new_lossless
    if new_size > 0 and old_size > 0:
        return new_size > int(old_size * 1.15) and (new_size - old_size) >= 500_000
    return False


def _find_existing_song_on_disk(song_name: str, singers: str) -> dict[str, Any] | None:
    """检索磁盘 /resources/mp3 与歌曲总表中是否已存在同一首歌的唯一音频文件。"""
    root = mp3_dir()
    base = _canonical_download_stem(song_name, singers)
    target_name = normalize_text(song_name)
    target_singer = normalize_text('' if singers.strip() == '未知艺人' else singers)

    # 1. 优先从数据库歌曲总表按同干名或规范化 (歌名, 歌手) 匹配
    try:
        with connect() as conn, conn.cursor() as cur:
            cur.execute('SELECT * FROM music_tracks ORDER BY updated_at DESC, id ASC')
            for row in cur.fetchall():
                rel = row.get('rel_path') or ''
                path = root / rel
                if not path.is_file():
                    continue
                same_stem = (Path(rel).stem == base)
                row_name = normalize_text(row.get('title'))
                row_singer = normalize_text('' if str(row.get('artist') or '').strip() == '未知艺人' else row.get('artist'))
                same_meta = (
                    bool(target_name)
                    and row_name == target_name
                    and (not target_singer or not row_singer or row_singer == target_singer)
                )
                if same_stem or same_meta:
                    st = path.stat()
                    return {
                        'track_id': row['id'],
                        'rel_path': rel,
                        'path': path,
                        'ext': path.suffix.lstrip('.').lower(),
                        'size_bytes': st.st_size,
                        'row': row,
                    }
    except Exception:
        logging.debug('查库检测已有唯一音源时异常，回退磁盘扫描', exc_info=True)

    # 2. 回退直接扫描磁盘同干名音频（兼容未入库的历史文件）
    if root.is_dir():
        for ext in sorted(AUDIO_EXTS):
            cand = root / f'{base}.{ext}'
            if cand.is_file():
                st = cand.stat()
                return {
                    'track_id': None,
                    'rel_path': cand.name,
                    'path': cand,
                    'ext': ext,
                    'size_bytes': st.st_size,
                    'row': None,
                }
    return None


def _apply_track_collection_links(cur, track_id: str, playlist_ids: list[int], favorite: bool) -> None:
    """将曲目关联至目标歌单并按需置为收藏，仅维护数据库指向关系。"""
    if playlist_ids:
        _append_track_to_playlists(cur, track_id, playlist_ids)
    if favorite:
        cur.execute('UPDATE music_tracks SET favorite=%s WHERE id=%s', (1, track_id))


def _link_existing_song_without_download(
    song_name: str,
    singers: str,
    album: str,
    playlist_ids: list[int],
    favorite: bool,
) -> dict[str, Any] | None:
    """当磁盘/曲库已存在该曲目时，零下载同步更新数据库歌单指向关系与收藏状态并返回结果。"""
    song_lock = _get_download_song_lock(song_name, singers)
    with song_lock:
        existing = _find_existing_song_on_disk(song_name, singers)
        if not existing:
            return None
        target_path: Path = existing['path']
        rel_path: str = existing['rel_path']
        with connect() as conn, conn.cursor() as cur:
            track_id = existing.get('track_id')
            if not track_id:
                row = upsert_track_from_file(
                    cur,
                    target_path,
                    rel_path,
                    source='local',
                    override_title=song_name,
                    override_artist=singers,
                    override_album=album,
                    preserve_user_meta=True,
                )
                track_id = row['id']
            _apply_track_collection_links(cur, track_id, playlist_ids, favorite)
            cur.execute('SELECT * FROM music_tracks WHERE id=%s', (track_id,))
            latest = cur.fetchone() or {}
            conn.commit()
        latest_pids = _parse_playlist_ids_param(None, latest.get('playlist_ids_json'))
        return {
            'download_id': None,
            'status': 'done',
            'already_exists': True,
            'duplicate': True,
            'track_id': track_id,
            'name': rel_path,
            'ext': existing['ext'],
            'favorite': bool(latest.get('favorite')),
            'playlist_ids': latest_pids,
            'download_url': f'/api/v1/music/library/{track_id}/audio?download=1',
        }


def _reuse_existing_unique_track(
    download_id: str,
    existing: dict[str, Any],
    song_name: str,
    singers: str,
    album: str,
    playlist_ids: list[int],
    raw_lrc: str = '',
    lyric_src: str = '',
    favorite: bool = False,
) -> None:
    """复用磁盘中已存在的唯一同质/更高品质歌曲，不生成重复文件，仅补齐收藏/歌单指向关系与缺失歌词。"""
    target_path: Path = existing['path']
    rel_path: str = existing['rel_path']
    if raw_lrc and not target_path.with_suffix('.lrc').is_file():
        _atomic_write_bytes(target_path.with_suffix('.lrc'), raw_lrc.encode('utf-8'), tmp_dir())
    with connect() as conn, conn.cursor() as cur:
        track_id = existing.get('track_id')
        if not track_id:
            row = upsert_track_from_file(
                cur,
                target_path,
                rel_path,
                source='local',
                override_title=song_name,
                override_artist=singers,
                override_album=album,
                override_lyric_source=lyric_src or None,
                preserve_user_meta=True,
            )
            track_id = row['id']
        elif raw_lrc:
            upsert_track_from_file(
                cur,
                target_path,
                rel_path,
                source=existing['row'].get('source') or 'local',
                override_lyric_source=lyric_src or None,
                preserve_user_meta=True,
                replace_track_id=track_id,
            )
        _apply_track_collection_links(cur, track_id, playlist_ids, favorite)
        conn.commit()
    DOWNLOADS.update(
        download_id,
        status='done',
        duplicate=True,
        already_exists=True,
        name=rel_path,
        ext=existing['ext'],
        downloaded=existing['size_bytes'],
        total=existing['size_bytes'],
        speed=0,
        track_id=track_id,
        download_url=f'/api/v1/music/library/{track_id}/audio?download=1',
    )


def _commit_unique_downloaded_file(
    download_id: str,
    part_path: Path,
    done_bytes: int,
    ext: str,
    song_name: str,
    singers: str,
    album: str,
    source_short: str,
    playlist_ids: list[int],
    raw_lrc: str,
    lyric_src: str,
    existing_disk: dict[str, Any] | None,
    favorite: bool = False,
) -> None:
    """将已下完的临时音频唯一落盘至 /resources/mp3：若已有低品质旧文件则原地替换并删除旧文件，绝不留多份副本。"""
    root = mp3_dir()
    base = _canonical_download_stem(song_name, singers)
    fname = _canonical_download_filename(song_name, singers, ext)
    target_path = root / fname

    # 若下载完成后发现已有同质或更高品质文件，放弃临时文件并复用已有唯一文件
    if existing_disk and not _is_higher_quality(ext, done_bytes, existing_disk['ext'], existing_disk['size_bytes']):
        part_path.unlink(missing_ok=True)
        _reuse_existing_unique_track(
            download_id,
            existing_disk,
            song_name,
            singers,
            album,
            playlist_ids,
            raw_lrc=raw_lrc,
            lyric_src=lyric_src,
            favorite=favorite,
        )
        return

    _move_part_to_target(part_path, target_path)

    # 清理旧文件及其他同基础干名不同后缀的冗余音频，确保磁盘该歌曲严格唯一
    old_track_id = existing_disk.get('track_id') if existing_disk else None
    if existing_disk and existing_disk['path'] != target_path:
        old_audio: Path = existing_disk['path']
        old_lrc = old_audio.with_suffix('.lrc')
        old_audio.unlink(missing_ok=True)
        if old_lrc.is_file() and old_lrc != target_path.with_suffix('.lrc'):
            if not target_path.with_suffix('.lrc').is_file():
                _move_part_to_target(old_lrc, target_path.with_suffix('.lrc'))
            else:
                old_lrc.unlink(missing_ok=True)
    if root.is_dir():
        for other_ext in AUDIO_EXTS:
            dup = root / f'{base}.{other_ext}'
            if dup != target_path and dup.is_file():
                dup.unlink(missing_ok=True)

    if raw_lrc:
        _atomic_write_bytes(target_path.with_suffix('.lrc'), raw_lrc.encode('utf-8'), tmp_dir())

    with connect() as conn, conn.cursor() as cur:
        row = upsert_track_from_file(
            cur,
            target_path,
            fname,
            source=source_short,
            override_title=song_name,
            override_artist=singers,
            override_album=album,
            override_lyric_source=lyric_src or None,
            preserve_user_meta=bool(old_track_id),
            replace_track_id=old_track_id,
        )
        track_id = row['id']
        _apply_track_collection_links(cur, track_id, playlist_ids, favorite)
        conn.commit()

    DOWNLOADS.update(
        download_id,
        status='done',
        duplicate=False,
        upgraded=bool(existing_disk),
        name=fname,
        ext=ext,
        downloaded=done_bytes,
        total=done_bytes,
        speed=0,
        track_id=track_id,
        download_url=f'/api/v1/music/library/{track_id}/audio?download=1',
    )


def _run_download_task(
    download_id: str,
    token: str,
    playlist_ids: list[int],
    favorite: bool = False,
    skip_if_exists: bool = False,
) -> None:
    """后台分块下载纯音频至 source/music/tmp/*.part，校验后唯一落盘 /resources/mp3 并入库歌曲总表。"""
    entry = REGISTRY.get(token)
    if not entry:
        DOWNLOADS.update(download_id, status='error', message='曲目已过期，请重新搜索')
        return
    song = entry['song_info']
    url = getattr(song, 'download_url', None)
    if not isinstance(url, str) or not url.startswith(('http://', 'https://')):
        DOWNLOADS.update(download_id, status='error', message='该曲目无有效下载地址')
        return
    ext = str(getattr(song, 'ext', '') or 'mp3').lower().lstrip('.')
    if not is_allowed_audio_ext(ext):
        DOWNLOADS.update(download_id, status='error', message='拒绝下载非纯音频/MV 文件')
        return

    song_name = str(getattr(song, 'song_name', '') or '未知曲目').strip()
    singers = str(getattr(song, 'singers', '') or '').strip()
    album = str(getattr(song, 'album', '') or '').strip()
    source_id = entry.get('source_id', 'online')
    source_short = SOURCE_MAP.get(source_id, {}).get('short', source_id)
    fname = _canonical_download_filename(song_name, singers, ext)
    part_dir = tmp_dir()
    part_dir.mkdir(parents=True, exist_ok=True)
    part_path = part_dir / f'{download_id}.part'

    proxy = httpx_proxy_for_region(entry.get('region', 'cn'))
    headers = {str(k): str(v) for k, v in (entry.get('headers') or {}).items() if v is not None}
    song_lock = _get_download_song_lock(song_name, singers)
    try:
        delete_preview_cache(song_name=song_name, singers=singers)
        with song_lock:
            existing_disk = _find_existing_song_on_disk(song_name, singers)
            est_size = int(getattr(song, 'file_size_bytes', 0) or 0)
            if existing_disk and (skip_if_exists or not _is_higher_quality(ext, est_size, existing_disk['ext'], existing_disk['size_bytes'])):
                raw_lrc = str(getattr(song, 'lyric', '') or '').strip()
                _reuse_existing_unique_track(
                    download_id,
                    existing_disk,
                    song_name,
                    singers,
                    album,
                    playlist_ids,
                    raw_lrc=raw_lrc,
                    lyric_src=source_short if raw_lrc else '',
                    favorite=favorite,
                )
                return

            with httpx.Client(proxy=proxy, trust_env=False, verify=False, follow_redirects=True, timeout=httpx.Timeout(10.0, read=60.0)) as client:
                with client.stream('GET', url, headers=headers, cookies=entry.get('cookies') or {}) as resp:
                    resp.raise_for_status()
                    ct = (resp.headers.get('content-type') or '').lower()
                    if ct.startswith('video/'):
                        raise ValueError('上游返回视频内容，已拦截')
                    total = int(float(resp.headers.get('content-length') or 0))
                    if total <= 0:
                        total = est_size
                    DOWNLOADS.update(download_id, status='downloading', name=fname, total=total, downloaded=0, speed=0)
                    done = 0
                    last_t = time.monotonic()
                    last_b = 0
                    with part_path.open('wb') as fp:
                        for chunk in resp.iter_bytes(chunk_size=262144):
                            if DOWNLOADS.is_cancelled(download_id):
                                raise RuntimeError('下载任务已取消')
                            if not chunk:
                                continue
                            fp.write(chunk)
                            done += len(chunk)
                            now = time.monotonic()
                            if now - last_t >= 0.25:
                                speed = (done - last_b) / max(now - last_t, 0.001)
                                DOWNLOADS.update(download_id, downloaded=done, total=total, speed=speed)
                                last_t, last_b = now, done
            if DOWNLOADS.is_cancelled(download_id):
                part_path.unlink(missing_ok=True)
                return
            if done <= 0:
                raise ValueError('下载文件为空')

            # 自动同存同名 .lrc 歌词到 /resources/mp3，并按实际音频时长校验避免错版残缺歌词
            audio_dur = extract_audio_metadata(part_path, f'tmp.{ext}').get('duration_sec') or _parse_duration_seconds(getattr(song, 'duration', None))
            raw_lrc = clean_lrc_text(str(getattr(song, 'lyric', '') or ''))
            lyric_src = source_short if raw_lrc else ''
            if not raw_lrc or (audio_dur and not lrc_matches_duration(raw_lrc, audio_dur)):
                try:
                    fetched_lrc, fetched_provider = asyncio.run(
                        online_fetch_lyric(song_name, singers, duration_sec=audio_dur)
                    )
                    if fetched_lrc:
                        raw_lrc = fetched_lrc
                        lyric_src = fetched_provider or 'online'
                except Exception:
                    pass

            _commit_unique_downloaded_file(
                download_id=download_id,
                part_path=part_path,
                done_bytes=done,
                ext=ext,
                song_name=song_name,
                singers=singers,
                album=album,
                source_short=source_short,
                playlist_ids=playlist_ids,
                raw_lrc=raw_lrc,
                lyric_src=lyric_src,
                existing_disk=existing_disk,
                favorite=favorite,
            )
            delete_preview_cache(song_name=song_name, singers=singers)
    except Exception as exc:
        part_path.unlink(missing_ok=True)
        DOWNLOADS.update(download_id, status='error', message=str(exc)[:240])


@router.post('/api/v1/music/downloads', status_code=202)
def start_online_download(body: DownloadRequest):
    """提交在线曲目分块下载或收藏任务：立即清理试听缓存；若 skip_if_exists=True 且磁盘已存在则零下载直接更新数据库收藏/歌单指向关系。"""
    entry = REGISTRY.get(body.token)
    if not entry:
        raise HTTPException(404, '曲目已过期，请重新搜索')
    song = entry['song_info']
    song_name = str(getattr(song, 'song_name', '') or '未知曲目')
    singers = str(getattr(song, 'singers', '') or '')
    album = str(getattr(song, 'album', '') or '')
    removed_preview = delete_preview_cache(song_name=song_name, singers=singers)
    target_playlists = _parse_playlist_ids_param(body.playlist_id, body.playlist_ids)
    if body.skip_if_exists:
        linked = _link_existing_song_without_download(
            song_name=song_name,
            singers=singers,
            album=album,
            playlist_ids=target_playlists,
            favorite=body.favorite,
        )
        if linked is not None:
            return JSONResponse(
                status_code=200,
                content={**linked, 'removed_preview_files': removed_preview},
            )
    download_id = uuid.uuid4().hex[:16]
    DOWNLOADS.update(
        download_id,
        status='starting',
        queue_type='manual',
        title=song_name,
        artist=singers,
        name=song_name,
        downloaded=0,
        total=0,
        speed=0,
    )
    threading.Thread(
        target=_run_download_task,
        args=(download_id, body.token, target_playlists, body.favorite, body.skip_if_exists),
        daemon=True,
    ).start()
    return {'download_id': download_id, 'status': 'starting', 'removed_preview_files': removed_preview}


def _format_manual_download_item(did: str, rec: dict[str, Any]) -> dict[str, Any]:
    """将内存下载任务记录规整为下载管理统一条目格式。"""
    status_raw = str(rec.get('status') or 'starting')
    qtype = 'manual' if rec.get('queue_type') != 'chart' else 'chart'
    qlabel = '榜单下载' if qtype == 'chart' else '手动下载'
    if status_raw == 'starting':
        status, stage_text = 'pending', '准备下载'
    elif status_raw == 'downloading':
        status, stage_text = 'downloading', '下载中'
    elif status_raw == 'done':
        status = 'done'
        if rec.get('duplicate'):
            stage_text = '曲库已有（已复用）'
        elif rec.get('upgraded'):
            stage_text = f"已升级({str(rec.get('ext') or '').upper()})"
        else:
            stage_text = f"已存({str(rec.get('ext') or '').upper()})" if rec.get('ext') else '已存入 /mp3'
    else:
        status, stage_text = 'error', str(rec.get('message') or '下载失败')
    return {
        'id': did,
        'queue_type': qtype,
        'queue_label': qlabel,
        'title': str(rec.get('title') or rec.get('name') or did),
        'artist': str(rec.get('artist') or ''),
        'name': str(rec.get('name') or rec.get('title') or did),
        'status': status,
        'stage_text': stage_text,
        'downloaded': int(rec.get('downloaded') or 0),
        'total': int(rec.get('total') or 0),
        'speed': float(rec.get('speed') or 0),
        'ext': str(rec.get('ext') or ''),
        'duplicate': bool(rec.get('duplicate')),
        'upgraded': bool(rec.get('upgraded')),
        'track_id': rec.get('track_id'),
        'download_url': rec.get('download_url'),
        'error': rec.get('message') if status == 'error' else None,
        'created_at': rec.get('created_at'),
        'updated_at': rec.get('updated_at'),
    }


def _format_upgrade_download_item(row: dict[str, Any]) -> dict[str, Any]:
    """将 MySQL background_jobs 中的 MP3 高品自动升级任务规整为下载管理统一条目格式。"""
    payload = json.loads(row['payload']) if isinstance(row.get('payload'), str) else (row.get('payload') or {})
    result = json.loads(row['result']) if isinstance(row.get('result'), str) else (row.get('result') or {})
    track_ref = row.get('group_id') or payload.get('track_id')
    live = DOWNLOADS.get(f"upgrade-{row['id']}") or (DOWNLOADS.get(f"upgrade-{track_ref}") if track_ref else None) or {}
    bg_state = str(row.get('state') or 'pending')
    res_status = str(result.get('status') or '')
    if bg_state == 'failed':
        status, stage_text = 'error', str(row.get('error') or '高品升级失败')
    elif bg_state == 'pending':
        status, stage_text = 'pending', '排队等待寻源'
    elif bg_state == 'running':
        if live.get('stage') == 'downloading':
            status, stage_text = 'downloading', '下载高品替换中'
        else:
            status, stage_text = 'searching', '正在寻找更高音质'
    else:
        status = 'done'
        if res_status == 'upgraded':
            ext_u = str(result.get('new_ext') or 'FLAC').upper()
            stage_text = f'已自动升级({ext_u}) · 旧MP3已删'
        elif res_status == 'no_higher_quality':
            stage_text = '暂无更高音质（保留原MP3）'
        elif res_status == 'already_upgraded':
            stage_text = '已是更高音质'
        elif res_status == 'skipped':
            stage_text = str(result.get('reason') or '已跳过')
        else:
            stage_text = '已完成'
    new_ext = str(result.get('new_ext') or live.get('ext') or '')
    return {
        'id': row['id'],
        'queue_type': 'upgrade',
        'queue_label': 'MP3高品升级',
        'title': str(payload.get('title') or result.get('title') or 'MP3 升级任务'),
        'artist': str(payload.get('artist') or result.get('artist') or ''),
        'name': str(result.get('new_rel_path') or payload.get('rel_path') or payload.get('title') or row['id']),
        'status': status,
        'stage_text': stage_text,
        'downloaded': int(result.get('new_size_bytes') or live.get('downloaded') or 0),
        'total': int(result.get('new_size_bytes') or live.get('total') or 0),
        'speed': float(live.get('speed') or 0) if status == 'downloading' else 0.0,
        'ext': new_ext,
        'duplicate': False,
        'upgraded': res_status == 'upgraded',
        'track_id': track_ref,
        'download_url': f'/api/v1/music/library/{track_ref}/audio?download=1' if track_ref and res_status == 'upgraded' else None,
        'error': row.get('error') if status == 'error' else None,
        'created_at': _format_dt(row.get('created_at')),
        'updated_at': _format_dt(row.get('updated_at')),
    }


@router.get('/api/v1/music/downloads')
def list_all_download_queues(limit: int = Query(100, ge=1, le=300)):
    """统一列出全部下载队列（手动/榜单下载任务 + MySQL 持久 MP3 自动高品升级队列），供下载管理页展示与删除。"""
    manual_items = [_format_manual_download_item(did, rec) for did, rec in DOWNLOADS.list_items(include_internal=False)]
    upgrade_rows: list[dict[str, Any]] = []
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT id, group_id, payload, state, result, error, attempts, created_at, updated_at "
            "FROM background_jobs WHERE kind=%s ORDER BY updated_at DESC, created_at DESC LIMIT %s",
            (UPGRADE_JOB_KIND, limit),
        )
        upgrade_rows = cur.fetchall()
    upgrade_items = [_format_upgrade_download_item(r) for r in upgrade_rows]

    all_items = manual_items + upgrade_items
    all_items.sort(key=lambda x: str(x.get('updated_at') or x.get('created_at') or ''), reverse=True)
    all_items = all_items[:limit]
    active_count = sum(1 for it in all_items if it['status'] in ('pending', 'searching', 'downloading'))
    return {
        'total': len(all_items),
        'active_count': active_count,
        'manual_count': len(manual_items),
        'upgrade_count': len(upgrade_items),
        'items': all_items,
    }


@router.delete('/api/v1/music/downloads/{item_id}')
def delete_download_queue_item(item_id: str, queue_type: str = Query('', max_length=24)):
    """删除单条下载队列任务（若进行中则立即中止下载并清理临时 .part 文件；绝不删除已入库的正式音频文件）。"""
    deleted_manual = False
    deleted_upgrade = False

    if queue_type != 'upgrade':
        old = DOWNLOADS.cancel_and_delete(item_id)
        if old is not None:
            deleted_manual = True
            (tmp_dir() / f'{item_id}.part').unlink(missing_ok=True)

    if queue_type in ('', 'upgrade') and not deleted_manual:
        DOWNLOADS.cancel_and_delete(f'upgrade-{item_id}')
        with connect() as conn, conn.cursor() as cur:
            cur.execute(
                'SELECT id, group_id FROM background_jobs WHERE id=%s AND kind=%s',
                (item_id, UPGRADE_JOB_KIND),
            )
            row = cur.fetchone()
            if row:
                if row.get('group_id'):
                    DOWNLOADS.cancel_and_delete(f"upgrade-{row['group_id']}")
                cur.execute(
                    'DELETE FROM background_jobs WHERE id=%s AND kind=%s',
                    (item_id, UPGRADE_JOB_KIND),
                )
                deleted_upgrade = cur.rowcount > 0
                conn.commit()

    if not deleted_manual and not deleted_upgrade:
        raise HTTPException(404, '下载队列中未找到该任务')
    return {
        'deleted_id': item_id,
        'queue_type': 'upgrade' if deleted_upgrade else 'manual',
    }


@router.delete('/api/v1/music/downloads')
def clear_download_queues(scope: str = Query('completed', pattern='^(completed|all)$')):
    """批量清理下载队列：scope=completed 仅删已完成/失败项，scope=all 清空并中止全部队列（不影响 /mp3 正式曲库）。"""
    removed_manual = DOWNLOADS.clear(scope=scope)
    for did in removed_manual:
        (tmp_dir() / f'{did}.part').unlink(missing_ok=True)

    removed_upgrade = 0
    with connect() as conn, conn.cursor() as cur:
        if scope == 'all':
            cur.execute(
                'SELECT id, group_id FROM background_jobs WHERE kind=%s',
                (UPGRADE_JOB_KIND,),
            )
            rows = cur.fetchall()
            for r in rows:
                DOWNLOADS.cancel_and_delete(f"upgrade-{r['id']}")
                if r.get('group_id'):
                    DOWNLOADS.cancel_and_delete(f"upgrade-{r['group_id']}")
            cur.execute('DELETE FROM background_jobs WHERE kind=%s', (UPGRADE_JOB_KIND,))
            removed_upgrade = cur.rowcount
        else:
            cur.execute(
                "SELECT id, group_id FROM background_jobs WHERE kind=%s AND state IN ('completed','failed')",
                (UPGRADE_JOB_KIND,),
            )
            rows = cur.fetchall()
            for r in rows:
                DOWNLOADS.cancel_and_delete(f"upgrade-{r['id']}")
            cur.execute(
                "DELETE FROM background_jobs WHERE kind=%s AND state IN ('completed','failed')",
                (UPGRADE_JOB_KIND,),
            )
            removed_upgrade = cur.rowcount
        conn.commit()
    return {
        'scope': scope,
        'deleted_manual': len(removed_manual),
        'deleted_upgrade': removed_upgrade,
        'deleted_total': len(removed_manual) + removed_upgrade,
    }


@router.get('/api/v1/music/downloads/{download_id}/progress')
async def download_progress_stream(download_id: str, request: Request):
    """SSE 实时推送在线歌曲下载字节数、速率与最终入库结果。"""
    async def frames():
        yield 'retry: 10000\n\n'
        while True:
            if await request.is_disconnected():
                return
            rec = DOWNLOADS.get(download_id)
            if not rec:
                yield 'event: error\ndata: {"message":"下载任务不存在或已过期"}\n\n'
                return
            yield f'event: progress\ndata: {json.dumps(rec, ensure_ascii=False)}\n\n'
            if rec.get('status') in ('done', 'error'):
                return
            await asyncio.sleep(0.3)

    return StreamingResponse(
        frames(),
        media_type='text/event-stream',
        headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'},
    )


# ---------------------------------------------------------------------------
# 110 本地曲库：扫描、三层模糊搜索、上传音频/歌词、补歌词、播放与删除
# ---------------------------------------------------------------------------
@router.post('/api/v1/music/library/scan')
def scan_library():
    """扫描 /resources/mp3 中全部纯音频与 .lrc 文件，增量同步至 MySQL，保留缺失曲目供播放时补下载。"""
    return scan_mp3_library()


@router.get('/api/v1/music/library')
def list_or_search_library(
    q: str = Query('', max_length=120),
    playlist_id: int | None = Query(None, ge=0),
    favorite: int | None = Query(None, ge=0, le=1),
    tag: str = Query('', max_length=64),
    limit: int | None = Query(None, ge=1),
):
    """查询 110 歌曲总表（默认返回全部不限制条数，附带每首歌所属全部歌单及扩展信息）；支持歌名/歌词/拼音模糊搜与歌单/收藏/标签筛选。"""
    with connect() as conn, conn.cursor() as cur:
        cur.execute('SELECT * FROM music_tracks ORDER BY created_at DESC, id ASC')
        rows = cur.fetchall()
        if not rows and _has_audio_files_on_disk():
            conn.commit()
            scan_mp3_library()
            cur.execute('SELECT * FROM music_tracks ORDER BY created_at DESC, id ASC')
            rows = cur.fetchall()
        _attach_playlists_to_rows(cur, rows)

    filtered = rows
    if playlist_id is not None:
        if playlist_id == 0:
            filtered = [r for r in filtered if not r.get('playlist_ids')]
        else:
            filtered = [r for r in filtered if playlist_id in (r.get('playlist_ids') or [])]
    if favorite is not None:
        want = bool(favorite)
        filtered = [r for r in filtered if bool(r.get('favorite')) is want]
    tag_clean = tag.strip().lower()
    if tag_clean:
        filtered = [r for r in filtered if tag_clean in str(r.get('tags') or '').lower()]

    if q.strip():
        matched = fuzzy_search_tracks(filtered, q.strip(), limit=limit)
    else:
        matched = filtered[:limit] if limit is not None else filtered
    return {
        'total': len(filtered),
        'query': q.strip(),
        'items': [_serialize_track_row(row) for row in matched],
    }


@router.get('/api/v1/music/library/{track_id}')
def get_local_track(track_id: str):
    """查询单首歌曲在数据库中的完整信息（含音质参数、播放统计、标签备注与所属全部歌单）。"""
    with connect() as conn, conn.cursor() as cur:
        row = _get_track_or_404(cur, track_id)
        _attach_playlists_to_rows(cur, [row])
    return _serialize_track_row(row)


@router.patch('/api/v1/music/library/{track_id}')
def update_local_track(track_id: str, body: TrackMetadataUpdate):
    """更新单首歌曲的元数据、收藏状态、标签、备注或所属多歌单列表；修改歌名/歌手时自动重建模糊索引。"""
    with connect() as conn, conn.cursor() as cur:
        row = _get_track_or_404(cur, track_id)
        new_title = body.title.strip() if body.title is not None else row['title']
        new_artist = body.artist.strip() if body.artist is not None else row['artist']
        new_album = body.album.strip() if body.album is not None else row['album']
        if not new_title:
            raise HTTPException(422, '歌曲名称不能为空')
        new_fav = int(bool(body.favorite)) if body.favorite is not None else int(bool(row.get('favorite')))
        new_tags = body.tags.strip() if body.tags is not None else (row.get('tags') or '')
        new_note = body.note.strip() if body.note is not None else (row.get('note') or '')

        if new_title != row['title'] or new_artist != row['artist']:
            idx_fields = build_track_index_fields(new_title, new_artist, row.get('lyric_text') or '')
            cur.execute(
                '''UPDATE music_tracks SET title=%s, artist=%s, album=%s, favorite=%s, tags=%s, note=%s,
                   title_pinyin=%s, title_initials=%s, artist_pinyin=%s WHERE id=%s''',
                (
                    new_title[:250], new_artist[:250], new_album[:250], new_fav, new_tags[:500], new_note[:500],
                    idx_fields['title_pinyin'], idx_fields['title_initials'], idx_fields['artist_pinyin'], track_id,
                ),
            )
            # 若用户手动修正了歌名或歌手，允许原先自动下载歌词失败的曲目重新尝试一次
            if row.get('lyric_source') == LYRIC_AUTO_FAILED_SOURCE and not (row.get('lyric_text') or '').strip():
                cur.execute('UPDATE music_tracks SET lyric_source=%s WHERE id=%s', ('', track_id))
        else:
            cur.execute(
                'UPDATE music_tracks SET title=%s, artist=%s, album=%s, favorite=%s, tags=%s, note=%s WHERE id=%s',
                (new_title[:250], new_artist[:250], new_album[:250], new_fav, new_tags[:500], new_note[:500], track_id),
            )
        if body.playlist_ids is not None:
            _set_track_playlists(cur, track_id, _parse_playlist_ids_param(playlist_ids=body.playlist_ids))
        cur.execute('SELECT * FROM music_tracks WHERE id=%s', (track_id,))
        updated = cur.fetchone()
        _attach_playlists_to_rows(cur, [updated])
        conn.commit()
    return _serialize_track_row(updated)


@router.put('/api/v1/music/library/{track_id}/playlists')
def set_track_playlists(track_id: str, body: TrackPlaylistsBody):
    """一次性设置单首歌曲所属的全部歌单列表，实现多歌单同时指向同一首歌曲。"""
    target_ids = _parse_playlist_ids_param(playlist_ids=body.playlist_ids)
    with connect() as conn, conn.cursor() as cur:
        _get_track_or_404(cur, track_id)
        _set_track_playlists(cur, track_id, target_ids)
        cur.execute('SELECT * FROM music_tracks WHERE id=%s', (track_id,))
        updated = cur.fetchone()
        _attach_playlists_to_rows(cur, [updated])
        conn.commit()
    return {
        'track_id': track_id,
        'playlist_ids': updated['playlist_ids'],
        'playlists': updated['playlists'],
    }


@router.post('/api/v1/music/library/{track_id}/play')
def record_track_play(track_id: str):
    """记录本地曲库歌曲的一次播放，递增播放次数并刷新最近播放时间；若当前曲目为 MP3，则自动向共用持久后台队列投递高品寻源升级任务。"""
    now = datetime.now(BEIJING_TZ).replace(tzinfo=None)
    upgrade_info: dict[str, Any] = {'upgrade_job_id': None, 'upgrade_state': 'not_needed'}
    with connect() as conn, conn.cursor() as cur:
        row = _get_track_or_404(cur, track_id)
        cur.execute(
            'UPDATE music_tracks SET play_count=play_count+1, last_played_at=%s, updated_at=updated_at WHERE id=%s',
            (now, track_id),
        )
        cur.execute('SELECT play_count, last_played_at FROM music_tracks WHERE id=%s', (track_id,))
        stat = cur.fetchone()
        if str(row.get('ext') or '').lower() == 'mp3':
            try:
                upgrade_info = _enqueue_quality_upgrade_in_tx(cur, row, force=False)
            except Exception:
                logging.debug('播放 MP3 时投递高品升级队列失败，跳过不影响播放', exc_info=True)
                upgrade_info = {'upgrade_job_id': None, 'upgrade_state': 'error'}
        conn.commit()
    return {
        'track_id': track_id,
        'play_count': int(stat['play_count'] or 0),
        'last_played_at': _format_dt(stat.get('last_played_at')),
        'upgrade_job_id': upgrade_info.get('upgrade_job_id'),
        'upgrade_state': upgrade_info.get('upgrade_state', 'not_needed'),
    }


@router.post('/api/v1/music/library/{track_id}/upgrade-quality', status_code=202)
def trigger_track_quality_upgrade(track_id: str, force: bool = Query(True)):
    """手动触发单个 MP3 曲目的高品音源查找与后台自动升级替换（复用共用持久后台队列）。"""
    with connect() as conn, conn.cursor() as cur:
        row = _get_track_or_404(cur, track_id)
        ext = str(row.get('ext') or '').lower()
        if ext in LOSSLESS_EXTS:
            return JSONResponse(
                status_code=200,
                content={
                    'track_id': track_id,
                    'upgrade_job_id': None,
                    'upgrade_state': 'already_lossless',
                    'message': f'当前曲目已是无损格式（{ext.upper()}），无需升级',
                },
            )
        if ext != 'mp3':
            return JSONResponse(
                status_code=200,
                content={
                    'track_id': track_id,
                    'upgrade_job_id': None,
                    'upgrade_state': 'not_needed',
                    'message': f'当前格式为 {ext.upper()}，自动高品升级仅针对 MP3 曲目',
                },
            )
        info = _enqueue_quality_upgrade_in_tx(cur, row, force=force)
        conn.commit()
    return {
        'track_id': track_id,
        'upgrade_job_id': info.get('upgrade_job_id'),
        'upgrade_state': info.get('upgrade_state'),
        'message': '已加入后台自动高品查找与升级队列' if info.get('upgrade_state') in ('queued', 'running') else '近期已检查过该曲目',
    }


@router.get('/api/v1/music/upgrades')
def list_quality_upgrades(limit: int = Query(30, ge=1, le=100)):
    """查询共用持久后台队列中音乐 MP3 自动高品升级任务的状态、进度与替换结果。"""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT id, group_id, payload, state, result, error, attempts, created_at, updated_at "
            "FROM background_jobs WHERE kind=%s ORDER BY updated_at DESC, created_at DESC LIMIT %s",
            (UPGRADE_JOB_KIND, limit),
        )
        rows = cur.fetchall()
    items: list[dict[str, Any]] = []
    active_count = 0
    for row in rows:
        payload = json.loads(row['payload']) if isinstance(row.get('payload'), str) else (row.get('payload') or {})
        result = json.loads(row['result']) if isinstance(row.get('result'), str) else (row.get('result') or {})
        state = str(row.get('state') or 'pending')
        if state in ('pending', 'running'):
            active_count += 1
        track_ref = row.get('group_id') or payload.get('track_id')
        live = DOWNLOADS.get(f"upgrade-{row['id']}") or (DOWNLOADS.get(f"upgrade-{track_ref}") if track_ref else None) or {}
        items.append({
            'job_id': row['id'],
            'track_id': track_ref,
            'title': payload.get('title') or result.get('title') or '',
            'artist': payload.get('artist') or result.get('artist') or '',
            'state': state,
            'stage': live.get('stage') or result.get('status') or state,
            'downloaded': int(live.get('downloaded') or 0),
            'total': int(live.get('total') or 0),
            'speed': float(live.get('speed') or 0),
            'result': result or None,
            'error': row.get('error'),
            'attempts': int(row.get('attempts') or 0),
            'created_at': _format_dt(row.get('created_at')),
            'updated_at': _format_dt(row.get('updated_at')),
        })
    return {'active_count': active_count, 'items': items}


@router.post('/api/v1/music/library/upload', status_code=201)
async def upload_music_files(
    files: list[UploadFile] = File(...),
    overwrite: bool = Form(False),
    playlist_id: int | None = Form(None),
    playlist_ids: str = Form(''),
):
    """批量上传纯音频与 .lrc 歌词，平铺写入 /resources/mp3 保持原文件名，并入库歌曲总表支持关联多个歌单。"""
    if not files:
        raise HTTPException(422, '请至少选择一个音频或 .lrc 歌词文件')
    root = mp3_dir()
    root.mkdir(parents=True, exist_ok=True)
    target_playlists = _parse_playlist_ids_param(playlist_id, playlist_ids)
    saved_audio: list[tuple[str, Path]] = []
    saved_lyrics: list[str] = []
    skipped: list[dict[str, str]] = []

    for up in files:
        try:
            leaf = validate_flat_filename(up.filename or '')
        except HTTPException as exc:
            skipped.append({'file': str(up.filename or ''), 'reason': str(exc.detail)})
            continue
        ext = Path(leaf).suffix.lstrip('.').lower()
        if ext in VIDEO_EXTS:
            skipped.append({'file': leaf, 'reason': '禁止上传视频或 MV 文件'})
            continue
        if ext != 'lrc' and not is_allowed_audio_ext(ext):
            skipped.append({'file': leaf, 'reason': f'不支持的文件格式 .{ext}'})
            continue
        target = resolve_mp3_path(leaf)
        # 音频文件默认不覆盖，保护原文件不改动；.lrc 歌词允许覆盖更新
        if target.exists() and ext != 'lrc' and not overwrite:
            skipped.append({'file': leaf, 'reason': '同名音频已存在（保留原文件未覆盖）'})
            continue

        part_dir = tmp_dir()
        part_dir.mkdir(parents=True, exist_ok=True)
        part_path = part_dir / f'upload-{uuid.uuid4().hex[:12]}.part'
        try:
            with part_path.open('wb') as fp:
                while chunk := await up.read(262144):
                    fp.write(chunk)
            if part_path.stat().st_size == 0:
                part_path.unlink(missing_ok=True)
                skipped.append({'file': leaf, 'reason': '文件内容为空'})
                continue
            _move_part_to_target(part_path, target)
        except Exception as exc:
            part_path.unlink(missing_ok=True)
            skipped.append({'file': leaf, 'reason': str(exc)[:120]})
            continue
        finally:
            await up.close()

        if ext == 'lrc':
            saved_lyrics.append(leaf)
        else:
            saved_audio.append((leaf, target))

    # 对本次上传的音频与被 .lrc 影响的已有音频刷新 MySQL 歌曲总表及多歌单关联
    indexed_rows: list[dict[str, Any]] = []
    with connect() as conn, conn.cursor() as cur:
        touched_paths = {rel for rel, _ in saved_audio}
        for rel, target in saved_audio:
            row = upsert_track_from_file(cur, target, rel, source='upload')
            if target_playlists:
                _append_track_to_playlists(cur, row['id'], target_playlists)
                cur.execute('SELECT * FROM music_tracks WHERE id=%s', (row['id'],))
                row = cur.fetchone()
            indexed_rows.append(row)
        # 为单独上传的 .lrc 刷新同干名已有音频的歌词索引
        for lrc_name in saved_lyrics:
            stem = Path(lrc_name).stem
            for audio_ext in AUDIO_EXTS:
                candidate = f'{stem}.{audio_ext}'
                if candidate in touched_paths:
                    continue
                audio_path = root / candidate
                if audio_path.is_file():
                    row = upsert_track_from_file(cur, audio_path, candidate, source='local', preserve_user_meta=True)
                    indexed_rows.append(row)
        _attach_playlists_to_rows(cur, indexed_rows)
        conn.commit()
    indexed = [_serialize_track_row(row) for row in indexed_rows]

    if not saved_audio and not saved_lyrics and skipped:
        return JSONResponse(status_code=409 if any('已存在' in s['reason'] for s in skipped) else 422, content={
            'uploaded_audio': 0,
            'uploaded_lyrics': 0,
            'items': [],
            'skipped': skipped,
            'detail': skipped[0]['reason'],
        })

    return {
        'uploaded_audio': len(saved_audio),
        'uploaded_lyrics': len(saved_lyrics),
        'items': indexed,
        'skipped': skipped,
    }


@router.post('/api/v1/music/library/{track_id}/replace')
async def replace_local_track_audio(
    track_id: str,
    file: UploadFile = File(...),
):
    """上传单个高音质纯音频原地替换指定曲目：保留原曲目 ID、歌单归属、收藏、播放统计与备注，入库成功后删除旧音频并同步关联歌词。"""
    try:
        leaf = validate_flat_filename(file.filename or '')
        new_ext = Path(leaf).suffix.lstrip('.').lower()
        if new_ext in VIDEO_EXTS:
            raise HTTPException(415, '禁止上传视频或 MV 文件')
        if not is_allowed_audio_ext(new_ext):
            raise HTTPException(415, f'不支持的音频格式 .{new_ext}')

        with connect() as conn, conn.cursor() as cur:
            probe = _get_track_or_404(cur, track_id)
        old_title = str(probe.get('title') or '').strip()
        old_artist = str(probe.get('artist') or '').strip()

        part_dir = tmp_dir()
        part_dir.mkdir(parents=True, exist_ok=True)
        part_path = part_dir / f'replace-{uuid.uuid4().hex[:12]}.part'
        try:
            with part_path.open('wb') as fp:
                while chunk := await file.read(262144):
                    fp.write(chunk)
            if part_path.stat().st_size == 0:
                raise HTTPException(422, '文件内容为空')
        except Exception:
            part_path.unlink(missing_ok=True)
            raise
    finally:
        await file.close()

    backup_path: Path | None = None
    try:
        root = mp3_dir()
        root.mkdir(parents=True, exist_ok=True)
        root_resolved = root.resolve()
        with _get_download_song_lock(old_title, old_artist):
            with connect() as conn, conn.cursor() as cur:
                current = _get_track_or_404(cur, track_id)
                old_rel = str(current['rel_path'])
                old_ext = str(current.get('ext') or Path(old_rel).suffix.lstrip('.')).lower()
                old_path = resolve_mp3_path(old_rel)
                new_rel = leaf
                new_path = resolve_mp3_path(new_rel)
                same_path = (new_path == old_path)

                # 校验目标文件名未被曲库中其他曲目或孤儿同名文件占用，防止误覆盖他曲
                cur.execute(
                    'SELECT id, source, title, artist, album, lyric_source FROM music_tracks WHERE rel_path_hash=%s',
                    (_hash_rel_path(new_rel),),
                )
                owner = cur.fetchone()
                if owner and owner['id'] != track_id:
                    raise HTTPException(409, f'文件名 {new_rel} 已被曲库中其他曲目占用，请修改文件名后重试')
                if not same_path and new_path.exists():
                    raise HTTPException(409, f'目录中已存在同名文件 {new_rel}，请确认后再替换')

                old_lrc_rel = str(current.get('lyric_rel_path') or '').strip()
                old_lrc_path = resolve_mp3_path(old_lrc_rel) if old_lrc_rel else old_path.with_suffix('.lrc')
                new_lrc_path = new_path.with_suffix('.lrc')
                copied_lrc = False

                try:
                    if same_path and old_path.is_file():
                        backup_path = tmp_dir() / f'replace-bak-{uuid.uuid4().hex[:12]}.bak'
                        shutil.copy2(old_path, backup_path)
                    _move_part_to_target(part_path, new_path)
                    if old_lrc_path != new_lrc_path and old_lrc_path.is_file() and not new_lrc_path.exists():
                        shutil.copy2(old_lrc_path, new_lrc_path)
                        copied_lrc = True

                    updated = upsert_track_from_file(
                        cur,
                        new_path,
                        new_rel,
                        source='upload',
                        preserve_user_meta=True,
                        replace_track_id=track_id,
                    )
                    _attach_playlists_to_rows(cur, [updated])
                    conn.commit()
                except Exception:
                    if copied_lrc:
                        new_lrc_path.unlink(missing_ok=True)
                    if same_path:
                        if backup_path is not None and backup_path.is_file():
                            _move_part_to_target(backup_path, old_path)
                    else:
                        new_path.unlink(missing_ok=True)
                    raise

                # 数据库提交成功后再安全清理旧音频及不再被其他曲目引用的旧歌词文件
                deleted_old_file = False
                if not same_path and old_path.is_file():
                    old_path.unlink(missing_ok=True)
                    deleted_old_file = not old_path.exists()
                elif same_path:
                    deleted_old_file = True

                if copied_lrc and old_lrc_path.is_file():
                    old_lrc_rel_norm = old_lrc_path.resolve().relative_to(root_resolved).as_posix()
                    cur.execute(
                        'SELECT id FROM music_tracks WHERE lyric_rel_path=%s AND id!=%s',
                        (old_lrc_rel_norm, track_id),
                    )
                    if not cur.fetchone():
                        old_lrc_path.unlink(missing_ok=True)

        delete_preview_cache(song_name=updated.get('title') or '', singers=updated.get('artist') or '')
        return {
            'track': _serialize_track_row(updated),
            'old_file': old_rel,
            'new_file': new_rel,
            'old_ext': old_ext,
            'new_ext': new_ext,
            'deleted_old_file': deleted_old_file,
        }
    finally:
        part_path.unlink(missing_ok=True)
        if backup_path is not None:
            backup_path.unlink(missing_ok=True)


def _get_track_or_404(cur, track_id: str) -> dict[str, Any]:
    """按 track_id 读取曲目记录，不存在抛出 HTTP 404。"""
    cur.execute('SELECT * FROM music_tracks WHERE id=%s', (track_id,))
    row = cur.fetchone()
    if not row:
        raise HTTPException(404, '曲目不存在')
    return row


def _restore_missing_audio(row: dict[str, Any]) -> Path:
    """串行恢复同一首歌，复用现有音频或下载匹配的完整版本，保留原曲目 ID。"""
    title = str(row.get('title') or '').strip()
    artist = str(row.get('artist') or '').strip()
    track_id = row['id']
    with _get_download_song_lock(title, artist):
        with connect() as conn, conn.cursor() as cur:
            current = _get_track_or_404(cur, track_id)
        original = resolve_mp3_path(current['rel_path'])
        if original.is_file():
            return original
        if not title or not artist or artist == '未知艺人':
            raise HTTPException(404, '缺少歌名或歌手，无法自动补下载')
        existing = _find_existing_song_on_disk(title, artist)
        if existing:
            other = existing.get('row') or {}
            if not other or (normalize_text(other['title']) == normalize_text(title)
                             and normalize_text(other['artist']) == normalize_text(artist)):
                return existing['path']

        candidates = resolve_best_quality_candidates({'song_name': title, 'singers': artist})
        duration = float(current.get('duration_sec') or 0)
        for candidate in candidates:
            ext = candidate['ext']
            if (not is_allowed_audio_ext(ext)
                    or normalize_text(candidate['song_name']) != normalize_text(title)
                    or normalize_text(candidate.get('singers')) != normalize_text(artist)):
                continue
            target = original.with_suffix('.' + ext)
            rel = target.relative_to(mp3_dir().resolve()).as_posix()
            part = tmp_dir() / f'restore-{uuid.uuid4().hex}.part'
            try:
                try:
                    done = _stream_download_to_part(candidate, part)
                    meta = extract_audio_metadata(part, rel)
                    seconds = float(meta.get('duration_sec') or 0)
                    if done <= 0 or seconds <= 0 or (not duration and seconds <= 30):
                        continue
                    if duration and abs(seconds - duration) > max(4, duration * 0.05):
                        continue
                except (OSError, ValueError, httpx.HTTPError, RuntimeError):
                    continue
                with connect() as conn, conn.cursor() as cur:
                    cur.execute('SELECT * FROM music_tracks WHERE id=%s FOR UPDATE', (track_id,))
                    latest = cur.fetchone()
                    if not latest or latest['rel_path'] != current['rel_path']:
                        raise HTTPException(409, '曲目已变更，请刷新曲库')
                    if original.is_file():
                        return original
                    cur.execute('SELECT id, source, title, artist, album, lyric_source FROM music_tracks WHERE rel_path_hash=%s', (_hash_rel_path(rel),))
                    owner = cur.fetchone()
                    if target.exists() or (owner and owner['id'] != track_id):
                        continue
                    target.parent.mkdir(parents=True, exist_ok=True)
                    # 同一资源卷内以硬链接原子发布，避免覆盖并发上传的文件。
                    try:
                        os.link(part, target)
                    except FileExistsError:
                        continue
                    try:
                        upsert_track_from_file(cur, target, rel, source=candidate['source_short'],
                                               preserve_user_meta=True, replace_track_id=track_id)
                        conn.commit()
                    except Exception:
                        if target.exists() and target.samefile(part):
                            target.unlink()
                        raise
                    return target
            finally:
                part.unlink(missing_ok=True)
        raise HTTPException(502, '本地音频缺失，未找到可补下载的匹配音源')


@router.get('/api/v1/music/library/{track_id}/audio')
def serve_local_audio(track_id: str, download: int = Query(0, ge=0, le=1)):
    """播放或下载本地音频，支持 Range。文件缺失时复用本地同曲或自动补下载，找不到匹配音源返回 502。"""
    with connect() as conn, conn.cursor() as cur:
        row = _get_track_or_404(cur, track_id)
    path = resolve_mp3_path(row['rel_path'])
    if not path.is_file():
        path = _restore_missing_audio(row)
    ext = path.suffix.lstrip('.').lower()
    if not is_allowed_audio_ext(ext):
        raise HTTPException(415, '禁止访问非纯音频文件')
    media = EXT_TO_MIME.get(ext, 'application/octet-stream')
    headers: dict[str, str] = {'Accept-Ranges': 'bytes', 'Cache-Control': 'no-cache'}
    if download == 1:
        encoded = quote(path.name)
        headers['Content-Disposition'] = f"attachment; filename*=UTF-8''{encoded}"
    return FileResponse(path, media_type=media, headers=headers)


@router.get('/api/v1/music/library/{track_id}/lyric')
async def get_local_lyric(track_id: str, auto_fetch: int = Query(0, ge=0, le=1)):
    """读取本地曲库曲目的 .lrc 或内嵌歌词；当 auto_fetch=1 且无歌词时自动在线下载一次并持久化，失败则标记 auto_failed 不再重试。"""
    with connect() as conn, conn.cursor() as cur:
        row = _get_track_or_404(cur, track_id)
    if row.get('lyric_rel_path'):
        lrc_path = resolve_mp3_path(row['lyric_rel_path'])
        if lrc_path.is_file():
            return {'lyric': _read_lrc_text_file(lrc_path), 'lyric_file': row['lyric_rel_path'], 'auto_fetched': False, 'auto_fetch_failed': False}
    audio_path = resolve_mp3_path(row['rel_path'])
    if audio_path.is_file():
        meta = extract_audio_metadata(audio_path, row['rel_path'])
        if meta['lrc_content']:
            return {'lyric': meta['lrc_content'], 'lyric_file': meta['lyric_rel_path'], 'auto_fetched': False, 'auto_fetch_failed': False}
    existing_text = str(row.get('lyric_text') or '').strip()
    if existing_text:
        return {'lyric': existing_text, 'lyric_file': None, 'auto_fetched': False, 'auto_fetch_failed': False}

    already_failed = (row.get('lyric_source') == LYRIC_AUTO_FAILED_SOURCE)
    if not auto_fetch or already_failed or not audio_path.is_file():
        return {'lyric': '', 'lyric_file': None, 'auto_fetched': False, 'auto_fetch_failed': already_failed}

    # 无歌词时自动尝试免登录下载一次；失败则永久写入 lyric_source='auto_failed' 不再继续重试
    lock = _get_lyric_fetch_lock(track_id)
    if not lock.acquire(blocking=False):
        return {'lyric': '', 'lyric_file': None, 'auto_fetched': False, 'auto_fetch_failed': False}
    try:
        try:
            track_dur = _parse_duration_seconds(row.get('duration_sec'))
            lrc, provider = await online_fetch_lyric(
                row.get('title') or '',
                row.get('artist') or '',
                duration_sec=track_dur,
            )
        except Exception:
            lrc, provider = '', ''
        if lrc:
            lrc_path = audio_path.with_suffix('.lrc')
            _atomic_write_bytes(lrc_path, lrc.encode('utf-8'), tmp_dir())
            with connect() as conn, conn.cursor() as cur:
                updated = upsert_track_from_file(
                    cur,
                    audio_path,
                    row['rel_path'],
                    source=row['source'],
                    override_lyric_source=provider or 'online',
                    preserve_user_meta=True,
                    replace_track_id=track_id,
                )
                conn.commit()
            return {
                'lyric': lrc,
                'lyric_file': updated.get('lyric_rel_path'),
                'auto_fetched': True,
                'auto_fetch_failed': False,
                'provider': provider or 'online',
            }
        with connect() as conn, conn.cursor() as cur:
            cur.execute('UPDATE music_tracks SET lyric_source=%s WHERE id=%s', (LYRIC_AUTO_FAILED_SOURCE, track_id))
            conn.commit()
        return {'lyric': '', 'lyric_file': None, 'auto_fetched': False, 'auto_fetch_failed': True}
    finally:
        lock.release()


@router.put('/api/v1/music/library/{track_id}/lyric')
def save_local_lyric(track_id: str, body: LyricSaveBody):
    """为指定本地歌曲写入或替换同名 .lrc 文件并实时重建模糊搜索索引。"""
    with connect() as conn, conn.cursor() as cur:
        row = _get_track_or_404(cur, track_id)
        audio_path = resolve_mp3_path(row['rel_path'])
        if not audio_path.is_file():
            raise HTTPException(404, '对应音频文件不存在')
        lrc_path = audio_path.with_suffix('.lrc')
        content = body.lyric.strip()
        if content:
            _atomic_write_bytes(lrc_path, content.encode('utf-8'), tmp_dir())
        else:
            lrc_path.unlink(missing_ok=True)
        updated = upsert_track_from_file(
            cur,
            audio_path,
            row['rel_path'],
            source=row['source'],
            override_lyric_source='manual' if content else '',
            preserve_user_meta=True,
        )
        _attach_playlists_to_rows(cur, [updated])
        conn.commit()
    return {'track': _serialize_track_row(updated), 'lyric': content}


@router.post('/api/v1/music/library/{track_id}/fetch-lyric')
async def fetch_local_lyric(track_id: str):
    """按歌名、歌手与实际音频时长免登录在线匹配或重抓精准 .lrc 歌词，写入 /resources/mp3 并刷新歌曲总表模糊索引。"""
    with connect() as conn, conn.cursor() as cur:
        row = _get_track_or_404(cur, track_id)
    audio_path = resolve_mp3_path(row['rel_path'])
    if not audio_path.is_file():
        raise HTTPException(404, '对应音频文件不存在')
    track_dur = _parse_duration_seconds(row.get('duration_sec'))
    if not track_dur:
        track_dur = extract_audio_metadata(audio_path, row['rel_path']).get('duration_sec')
    lrc, provider = await online_fetch_lyric(
        row.get('title') or '',
        row.get('artist') or '',
        duration_sec=track_dur,
    )
    if not lrc:
        raise HTTPException(404, '未在免登录歌词库中找到匹配歌词')
    lrc_path = audio_path.with_suffix('.lrc')
    _atomic_write_bytes(lrc_path, lrc.encode('utf-8'), tmp_dir())
    with connect() as conn, conn.cursor() as cur:
        updated = upsert_track_from_file(
            cur,
            audio_path,
            row['rel_path'],
            source=row['source'],
            override_lyric_source=provider or 'online',
            preserve_user_meta=True,
        )
        _attach_playlists_to_rows(cur, [updated])
        conn.commit()
    return {'provider': provider, 'track': _serialize_track_row(updated), 'lyric': lrc}


@router.delete('/api/v1/music/library/{track_id}')
def delete_local_track(track_id: str):
    """删除本地曲库中的音频文件及其配对 .lrc 歌词，并同步清理数据库歌曲记录与歌单关联。"""
    with connect() as conn, conn.cursor() as cur:
        row = _get_track_or_404(cur, track_id)
        audio_path = resolve_mp3_path(row['rel_path'])
        lrc_path = resolve_mp3_path(row['lyric_rel_path']) if row.get('lyric_rel_path') else audio_path.with_suffix('.lrc')
        audio_path.unlink(missing_ok=True)
        if lrc_path.is_file():
            lrc_path.unlink(missing_ok=True)
        cur.execute('DELETE FROM music_tracks WHERE id=%s', (track_id,))
        conn.commit()
    return {'deleted_id': track_id, 'file': row['rel_path']}


# ---------------------------------------------------------------------------
# 歌单持久化管理（纯 MySQL 多对多关系，自动回写 music_tracks.playlist_ids_json）
# ---------------------------------------------------------------------------
@router.get('/api/v1/music/playlists')
def list_playlists():
    """列出全部自定义歌单及其曲目数量。"""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            '''SELECT p.id, p.name, p.description, p.created_at, p.updated_at,
               COUNT(i.track_id) AS track_count
               FROM music_playlists p
               LEFT JOIN music_playlist_items i ON i.playlist_id = p.id
               GROUP BY p.id
               ORDER BY p.id ASC'''
        )
        rows = cur.fetchall()
    return {'items': rows}


@router.post('/api/v1/music/playlists', status_code=201)
def create_playlist(body: PlaylistCreate):
    """创建新歌单并持久化至 MySQL 数据库。"""
    name = body.name.strip()
    if not name:
        raise HTTPException(422, '歌单名称不能为空')
    with connect() as conn, conn.cursor() as cur:
        cur.execute('SELECT id FROM music_playlists WHERE name=%s', (name,))
        if cur.fetchone():
            raise HTTPException(409, '已存在同名歌单')
        cur.execute(
            'INSERT INTO music_playlists(name, description) VALUES(%s,%s)',
            (name, body.description.strip()),
        )
        pid = cur.lastrowid
        conn.commit()
    return {'id': pid, 'name': name, 'description': body.description.strip(), 'track_count': 0}


@router.patch('/api/v1/music/playlists/{playlist_id}')
def update_playlist(playlist_id: int, body: PlaylistUpdate):
    """重命名歌单或更新简介并持久化至 MySQL 数据库。"""
    with connect() as conn, conn.cursor() as cur:
        cur.execute('SELECT * FROM music_playlists WHERE id=%s', (playlist_id,))
        pl = cur.fetchone()
        if not pl:
            raise HTTPException(404, '歌单不存在')
        new_name = body.name.strip() if body.name is not None else pl['name']
        new_desc = body.description.strip() if body.description is not None else pl['description']
        if not new_name:
            raise HTTPException(422, '歌单名称不能为空')
        if new_name != pl['name']:
            cur.execute('SELECT id FROM music_playlists WHERE name=%s AND id!=%s', (new_name, playlist_id))
            if cur.fetchone():
                raise HTTPException(409, '已存在同名歌单')
        cur.execute('UPDATE music_playlists SET name=%s, description=%s WHERE id=%s', (new_name, new_desc, playlist_id))
        conn.commit()
    return {'id': playlist_id, 'name': new_name, 'description': new_desc}


@router.delete('/api/v1/music/playlists/{playlist_id}')
def delete_playlist(playlist_id: int):
    """删除歌单记录（不删除磁盘上的歌曲文件），并同步刷新受影响歌曲的所属歌单字段。"""
    with connect() as conn, conn.cursor() as cur:
        cur.execute('SELECT id FROM music_playlists WHERE id=%s', (playlist_id,))
        if not cur.fetchone():
            raise HTTPException(404, '歌单不存在')
        cur.execute('SELECT track_id FROM music_playlist_items WHERE playlist_id=%s', (playlist_id,))
        affected_tracks = [row['track_id'] for row in cur.fetchall()]
        cur.execute('DELETE FROM music_playlists WHERE id=%s', (playlist_id,))
        if affected_tracks:
            _sync_track_playlist_ids(cur, affected_tracks)
        conn.commit()
    return {'deleted_id': playlist_id}


@router.get('/api/v1/music/playlists/{playlist_id}/tracks')
def list_playlist_tracks(playlist_id: int, q: str = Query('', max_length=120)):
    """查询指定歌单内的曲目列表（同时附带每首歌的全部所属歌单）；支持传入 q 在歌单内模糊筛选。"""
    with connect() as conn, conn.cursor() as cur:
        cur.execute('SELECT * FROM music_playlists WHERE id=%s', (playlist_id,))
        pl = cur.fetchone()
        if not pl:
            raise HTTPException(404, '歌单不存在')
        cur.execute(
            '''SELECT t.*, i.position
               FROM music_playlist_items i
               JOIN music_tracks t ON t.id = i.track_id
               WHERE i.playlist_id=%s
               ORDER BY i.position ASC, i.added_at ASC''',
            (playlist_id,),
        )
        rows = cur.fetchall()
        _attach_playlists_to_rows(cur, rows)
    matched = fuzzy_search_tracks(rows, q.strip(), limit=None) if q.strip() else rows
    return {
        'playlist': pl,
        'total': len(rows),
        'items': [_serialize_track_row(row) for row in matched],
    }


@router.post('/api/v1/music/playlists/{playlist_id}/tracks')
def add_tracks_to_playlist(playlist_id: int, body: PlaylistTrackAdd):
    """将一首或多首歌曲加入指定歌单（重复项幂等忽略），并同步更新歌曲总表所属歌单字段。"""
    with connect() as conn, conn.cursor() as cur:
        cur.execute('SELECT id FROM music_playlists WHERE id=%s', (playlist_id,))
        if not cur.fetchone():
            raise HTTPException(404, '歌单不存在')
        cur.execute('SELECT COALESCE(MAX(position), -1) + 1 AS pos FROM music_playlist_items WHERE playlist_id=%s', (playlist_id,))
        pos = int(cur.fetchone()['pos'])
        added = 0
        touched: list[str] = []
        for tid in body.track_ids:
            cur.execute('SELECT id FROM music_tracks WHERE id=%s', (tid,))
            if not cur.fetchone():
                continue
            cur.execute(
                'INSERT IGNORE INTO music_playlist_items(playlist_id, track_id, position) VALUES(%s,%s,%s)',
                (playlist_id, tid, pos),
            )
            if cur.rowcount > 0:
                added += 1
                pos += 1
                touched.append(tid)
        if touched:
            _sync_track_playlist_ids(cur, touched)
        conn.commit()
    return {'playlist_id': playlist_id, 'added': added}


@router.delete('/api/v1/music/playlists/{playlist_id}/tracks/{track_id}')
def remove_track_from_playlist(playlist_id: int, track_id: str):
    """从指定歌单移除单首曲目（不删除曲库原文件），并同步更新歌曲总表所属歌单字段。"""
    with connect() as conn, conn.cursor() as cur:
        cur.execute('DELETE FROM music_playlist_items WHERE playlist_id=%s AND track_id=%s', (playlist_id, track_id))
        if cur.rowcount == 0:
            raise HTTPException(404, '歌单中不存在该曲目')
        _sync_track_playlist_ids(cur, [track_id])
        conn.commit()
    return {'playlist_id': playlist_id, 'removed_track_id': track_id}


@router.put('/api/v1/music/playlists/{playlist_id}/order')
def reorder_playlist(playlist_id: int, body: PlaylistOrderBody):
    """按给定 track_ids 顺序重新排列歌单内曲目位置。"""
    with connect() as conn, conn.cursor() as cur:
        cur.execute('SELECT id FROM music_playlists WHERE id=%s', (playlist_id,))
        if not cur.fetchone():
            raise HTTPException(404, '歌单不存在')
        for idx, tid in enumerate(body.track_ids):
            cur.execute(
                'UPDATE music_playlist_items SET position=%s WHERE playlist_id=%s AND track_id=%s',
                (idx, playlist_id, tid),
            )
        conn.commit()
    return {'playlist_id': playlist_id, 'count': len(body.track_ids)}


# ---------------------------------------------------------------------------
# MP3 播放自动高品寻源与共用持久后台队列升级替换（music.quality_upgrade）
# ---------------------------------------------------------------------------
UPGRADE_JOB_KIND = 'music.quality_upgrade'
UPGRADE_COOLDOWN_HOURS = 24
_UPGRADE_BAD_KEYWORDS = ('伴奏', '铃声', '试听版', '纯音乐版', 'live', 'dj', '翻唱', 'remix', '现场', '片段')


def _enqueue_quality_upgrade_in_tx(cur, track_row: dict[str, Any], force: bool = False) -> dict[str, Any]:
    """在当前事务内幂等提交 MP3 高品寻源升级任务至共用 background_jobs 队列，避免重复入队与频繁刷源。"""
    track_id = str(track_row['id'])
    ext = str(track_row.get('ext') or '').lower()
    if ext != 'mp3':
        return {'upgrade_job_id': None, 'upgrade_state': 'not_needed'}

    # 若磁盘文件不存在或歌名过短无辨识度，则跳过自动升级防止错换
    rel_path = str(track_row.get('rel_path') or '')
    disk_path = resolve_mp3_path(rel_path) if rel_path else None
    if not disk_path or not disk_path.is_file():
        return {'upgrade_job_id': None, 'upgrade_state': 'missing_file'}
    norm_title = normalize_text(track_row.get('title'))
    if not force and (len(norm_title) < 2 or norm_title.isdigit()):
        return {'upgrade_job_id': None, 'upgrade_state': 'not_needed'}

    # 1. 已有等待中或执行中的同曲目任务，直接复用不重复入队
    cur.execute(
        "SELECT id, state FROM background_jobs WHERE kind=%s AND group_id=%s AND state IN ('pending','running') "
        "ORDER BY created_at DESC LIMIT 1",
        (UPGRADE_JOB_KIND, track_id),
    )
    active = cur.fetchone()
    if active:
        return {'upgrade_job_id': active['id'], 'upgrade_state': active['state']}

    # 2. 自动播放触发时检查 24 小时冷却期（文件未变更且近期已检查过，避免循环播放反复查源）
    if not force:
        cur.execute(
            "SELECT id, payload, updated_at FROM background_jobs WHERE kind=%s AND group_id=%s AND state='completed' "
            "ORDER BY updated_at DESC LIMIT 1",
            (UPGRADE_JOB_KIND, track_id),
        )
        last_done = cur.fetchone()
        if last_done:
            last_payload = json.loads(last_done['payload']) if isinstance(last_done.get('payload'), str) else (last_done.get('payload') or {})
            same_mtime = int(last_payload.get('file_mtime_ns') or 0) == int(track_row.get('file_mtime_ns') or 0)
            updated_at = last_done.get('updated_at')
            in_cooldown = False
            if isinstance(updated_at, datetime):
                ref_now = datetime.now(updated_at.tzinfo) if updated_at.tzinfo else datetime.now()
                in_cooldown = (ref_now - updated_at) < timedelta(hours=UPGRADE_COOLDOWN_HOURS)
            elif isinstance(updated_at, str) and updated_at:
                try:
                    dt_val = datetime.fromisoformat(updated_at.replace('Z', '+00:00'))
                    ref_now = datetime.now(dt_val.tzinfo) if dt_val.tzinfo else datetime.now()
                    in_cooldown = (ref_now - dt_val) < timedelta(hours=UPGRADE_COOLDOWN_HOURS)
                except ValueError:
                    in_cooldown = False
            if same_mtime and in_cooldown:
                return {'upgrade_job_id': last_done['id'], 'upgrade_state': 'cooldown'}

    job_id = str(uuid.uuid4())
    payload = {
        'job_id': job_id,
        'track_id': track_id,
        'title': str(track_row.get('title') or ''),
        'artist': str(track_row.get('artist') or ''),
        'album': str(track_row.get('album') or ''),
        'rel_path': rel_path,
        'file_mtime_ns': int(track_row.get('file_mtime_ns') or 0),
        'size_bytes': int(track_row.get('size_bytes') or 0),
        'bitrate_kbps': int(track_row.get('bitrate_kbps') or 0),
        'force': bool(force),
    }
    background.submit(cur, UPGRADE_JOB_KIND, payload, group_id=track_id, job_id=job_id)
    return {'upgrade_job_id': job_id, 'upgrade_state': 'queued'}


def _is_candidate_strictly_higher_for_mp3(
    cand: dict[str, Any],
    old_size_bytes: int,
    old_bitrate_kbps: int,
    has_artist: bool,
    target_title: str,
) -> bool:
    """判定在线候选是否严格匹配原曲且音质显著高于当前 MP3（无损优先；原曲 <256kbps 时也接受 320k 高品 MP3）。"""
    ext = str(cand.get('ext') or '').lower().lstrip('.')
    if not is_allowed_audio_ext(ext):
        return False
    cand_title_l = str(cand.get('song_name') or '').lower()
    target_title_l = (target_title or '').lower()
    if cand_title_l:
        for bad in _UPGRADE_BAD_KEYWORDS:
            if bad in cand_title_l and bad not in target_title_l:
                return False
    mscore = float(cand.get('match_score') or 0.0)
    # 严格防错换：有歌手必须命中歌手+歌名（>=75），无歌手必须歌名完全匹配（>=60）
    if has_artist:
        if mscore < 75.0:
            return False
    elif mscore < 60.0:
        return False

    # 检查候选是否符合无损或高码率升级门槛
    cand_size = int(cand.get('size_bytes') or 0)
    if ext in LOSSLESS_EXTS:
        # 已知文件体积过小（< 5MB 且不高于原 MP3）则疑似假无损/残片，过滤掉
        if cand_size > 0 and cand_size < 5_000_000 and (old_size_bytes <= 0 or cand_size <= int(old_size_bytes * 1.2)):
            return False
        return True

    # 同为 MP3：仅当原曲明确低于高品（< 256kbps）且新候选体积显著更大（大 45% 且至少多 1.5MB）时视作 320k 升级候选
    if ext == 'mp3' and (old_bitrate_kbps == 0 or old_bitrate_kbps < 256):
        if cand_size > 0 and old_size_bytes > 0:
            return cand_size >= 6_000_000 and cand_size > int(old_size_bytes * 1.45) and (cand_size - old_size_bytes) >= 1_500_000
    return False


def _validate_upgraded_audio_file(
    part_path: Path,
    new_ext: str,
    done_bytes: int,
    old_row: dict[str, Any],
    old_size_bytes: int,
) -> tuple[bool, str, dict[str, Any]]:
    """对刚下载完成的临时高品文件进行二次真实校验：拦截 30 秒残片、损坏文件与未真正提升音质的候选。"""
    if done_bytes <= 0 or not part_path.is_file():
        return False, '下载文件为空', {}
    old_dur = float(old_row.get('duration_sec') or 0.0)
    old_bitrate = int(old_row.get('bitrate_kbps') or 0)
    ext_l = new_ext.lower().lstrip('.')
    is_lossless = ext_l in LOSSLESS_EXTS

    # 对正常长度歌曲（>= 45 秒）做基本体积底线防护
    if old_dur >= 45.0:
        min_bytes = 3_000_000 if is_lossless else 500_000
        if done_bytes < min_bytes:
            return False, f'下载体积过小（{done_bytes}B），疑似试听残片', {}

    meta = extract_audio_metadata(part_path, f'{part_path.stem}.{ext_l}')
    new_dur = float(meta.get('duration_sec') or 0.0)
    new_bitrate = int(meta.get('bitrate_kbps') or 0)

    # 若 mutagen 正常加载但无法读出有效时长和码率，拒绝覆盖损坏文件
    if MutagenFile is not None and new_dur <= 0 and new_bitrate <= 0:
        return False, '无法解析有效音频流信息，疑似损坏或非音频响应', meta

    # 若原曲与新文件均有时长，防止 30 秒试听片段覆盖完整歌曲
    if old_dur >= 45.0 and new_dur > 0:
        if new_dur < max(40.0, old_dur * 0.75) or abs(new_dur - old_dur) > max(25.0, old_dur * 0.25):
            return False, f'时长差异过大（原 {old_dur:.0f}s vs 新 {new_dur:.0f}s），拒绝替换', meta

    if is_lossless:
        return True, 'ok', meta

    # 同为 MP3 升级：验证真实码率或体积确有显著提升
    if ext_l == 'mp3':
        if new_bitrate > 0 and old_bitrate > 0:
            if new_bitrate >= max(256, old_bitrate + 64) and done_bytes > int(old_size_bytes * 1.2):
                return True, 'ok', meta
            return False, f'实测 MP3 码率未显著提升（原 {old_bitrate}k vs 新 {new_bitrate}k）', meta
        if done_bytes >= 6_000_000 and old_size_bytes > 0 and done_bytes > int(old_size_bytes * 1.45):
            return True, 'ok', meta
    return False, '新文件音质未达到高于原 MP3 的升级标准', meta


def process_quality_upgrade_job(payload: dict[str, Any]) -> dict[str, Any]:
    """共用后台队列处理器（music.quality_upgrade）：为正在播放的 MP3 寻源更高品质，自动下载、验证替换并删除旧 MP3，幂等且支持中断恢复。"""
    track_id = str(payload.get('track_id') or '').strip()
    if not track_id:
        return {'status': 'skipped', 'reason': '缺少 track_id'}

    # 1. 幂等检查数据库与磁盘最新状态（防止重启恢复或已升级后重复工作）
    with connect() as conn, conn.cursor() as cur:
        cur.execute('SELECT * FROM music_tracks WHERE id=%s', (track_id,))
        row = cur.fetchone()
    if not row:
        return {'status': 'skipped', 'track_id': track_id, 'reason': '曲目已被删除'}

    old_ext = str(row.get('ext') or '').lower()
    if old_ext != 'mp3':
        return {'status': 'already_upgraded', 'track_id': track_id, 'ext': old_ext, 'title': row.get('title') or ''}

    old_rel_path = str(row.get('rel_path') or '')
    old_path = resolve_mp3_path(old_rel_path)
    if not old_path.is_file():
        return {'status': 'skipped', 'track_id': track_id, 'reason': '原 MP3 文件不存在'}

    title = str(row.get('title') or '').strip()
    artist = str(row.get('artist') or '').strip()
    album = str(row.get('album') or '').strip()
    has_artist = bool(artist and artist != '未知艺人')
    old_size = old_path.stat().st_size
    old_bitrate = int(row.get('bitrate_kbps') or 0)
    progress_key = f"upgrade-{payload.get('job_id') or track_id}"
    DOWNLOADS.update(progress_key, status='searching', stage='searching', name=title, downloaded=0, total=0, speed=0)

    # 2. 跨免登录国内主力源自动寻找更高品质候选
    search_item = {
        'song_name': title,
        'singers': artist if has_artist else '',
        'album': album,
        'platform': 'kuwo',
    }
    candidates = resolve_best_quality_candidates(search_item)
    higher_cands = [
        c for c in candidates
        if _is_candidate_strictly_higher_for_mp3(c, old_size, old_bitrate, has_artist, title)
    ]
    if not higher_cands:
        DOWNLOADS.update(progress_key, status='done', stage='no_higher_quality', name=title, downloaded=0, total=0, speed=0)
        return {
            'status': 'no_higher_quality',
            'track_id': track_id,
            'title': title,
            'artist': artist,
            'old_ext': old_ext,
            'old_bitrate_kbps': old_bitrate,
            'old_size_bytes': old_size,
        }

    # 3. 逐个高品候选自动流式下载至 source/music/tmp/*.part 并严格二次校验
    part_dir = tmp_dir()
    part_dir.mkdir(parents=True, exist_ok=True)
    part_path = part_dir / f'upgrade-{track_id}-{uuid.uuid4().hex[:8]}.part'
    chosen: dict[str, Any] | None = None
    chosen_meta: dict[str, Any] = {}
    done_bytes = 0
    reject_reasons: list[str] = []

    try:
        for cand in higher_cands[:4]:
            if DOWNLOADS.is_cancelled(progress_key) or DOWNLOADS.is_cancelled(f'upgrade-{track_id}'):
                part_path.unlink(missing_ok=True)
                return {'status': 'skipped', 'track_id': track_id, 'reason': '任务已在下载管理中被删除'}
            cand_ext = str(cand.get('ext') or 'flac').lower().lstrip('.')
            DOWNLOADS.update(
                progress_key,
                status='downloading',
                stage='downloading',
                name=f'{title}（升级 {cand_ext.upper()}）',
                total=int(cand.get('size_bytes') or 0),
                downloaded=0,
                speed=0,
            )
            try:
                done = _stream_download_to_part(
                    cand,
                    part_path,
                    on_progress=lambda d, t, sp: DOWNLOADS.update(progress_key, downloaded=d, total=t, speed=sp),
                    should_cancel=lambda: DOWNLOADS.is_cancelled(progress_key) or DOWNLOADS.is_cancelled(f'upgrade-{track_id}'),
                )
            except Exception as exc:
                part_path.unlink(missing_ok=True)
                if DOWNLOADS.is_cancelled(progress_key) or DOWNLOADS.is_cancelled(f'upgrade-{track_id}'):
                    return {'status': 'skipped', 'track_id': track_id, 'reason': '任务已在下载管理中被删除'}
                reject_reasons.append(f'{cand.get("source_short", "online")}下载失败:{str(exc)[:80]}')
                continue

            ok, reason, meta = _validate_upgraded_audio_file(part_path, cand_ext, done, row, old_size)
            if not ok:
                part_path.unlink(missing_ok=True)
                reject_reasons.append(f'{cand.get("source_short", "online")}校验未通过:{reason}')
                continue

            chosen = cand
            chosen_meta = meta
            done_bytes = done
            break

        if DOWNLOADS.is_cancelled(progress_key) or DOWNLOADS.is_cancelled(f'upgrade-{track_id}'):
            part_path.unlink(missing_ok=True)
            return {'status': 'skipped', 'track_id': track_id, 'reason': '任务已在下载管理中被删除'}

        if not chosen or done_bytes <= 0:
            DOWNLOADS.update(progress_key, status='done', stage='no_higher_quality', name=title, downloaded=0, total=0, speed=0)
            return {
                'status': 'no_higher_quality',
                'track_id': track_id,
                'title': title,
                'artist': artist,
                'reasons': reject_reasons[:4],
            }

        # 4. 持有曲目级互斥锁，原子落盘新文件、更新歌曲总表并删除旧 MP3
        new_ext = str(chosen.get('ext') or 'flac').lower().lstrip('.')
        source_short = str(chosen.get('source_short') or 'online')
        raw_lrc = str(chosen.get('lyric') or '').strip()
        song_lock = _get_download_song_lock(title, artist)
        with song_lock:
            with connect() as conn, conn.cursor() as cur:
                cur.execute('SELECT * FROM music_tracks WHERE id=%s', (track_id,))
                latest = cur.fetchone()
                if not latest:
                    part_path.unlink(missing_ok=True)
                    return {'status': 'skipped', 'track_id': track_id, 'reason': '下载期间曲目已被删除'}
                if str(latest.get('ext') or '').lower() != 'mp3':
                    part_path.unlink(missing_ok=True)
                    return {'status': 'already_upgraded', 'track_id': track_id, 'ext': latest.get('ext'), 'title': title}

                cur_old_rel = str(latest['rel_path'])
                cur_old_path = resolve_mp3_path(cur_old_rel)
                new_rel_path = Path(cur_old_rel).with_suffix(f'.{new_ext}').as_posix()
                new_path = resolve_mp3_path(new_rel_path)

                # 若新旧路径不同，先安全落盘新文件；提交数据库成功后再删除旧 MP3，确保故障零丢失
                wrote_new_separate = (new_path != cur_old_path)
                _move_part_to_target(part_path, new_path)
                try:
                    lrc_target = new_path.with_suffix('.lrc')
                    lyric_src_override: str | None = None
                    if raw_lrc and not lrc_target.is_file():
                        _atomic_write_bytes(lrc_target, raw_lrc.encode('utf-8'), tmp_dir())
                        lyric_src_override = source_short
                    updated_row = upsert_track_from_file(
                        cur,
                        new_path,
                        new_rel_path,
                        source=source_short,
                        override_title=latest.get('title') or title,
                        override_artist=latest.get('artist') or artist,
                        override_album=latest.get('album') or album,
                        override_lyric_source=lyric_src_override,
                        preserve_user_meta=True,
                        replace_track_id=track_id,
                    )
                    conn.commit()
                except Exception:
                    if wrote_new_separate:
                        new_path.unlink(missing_ok=True)
                    raise

                deleted_old_mp3 = False
                if wrote_new_separate and cur_old_path.is_file():
                    cur_old_path.unlink(missing_ok=True)
                    deleted_old_mp3 = not cur_old_path.exists()
                elif not wrote_new_separate:
                    deleted_old_mp3 = True

        delete_preview_cache(song_name=title, singers=artist)
        DOWNLOADS.update(
            progress_key,
            status='done',
            stage='upgraded',
            name=new_rel_path,
            ext=new_ext,
            downloaded=done_bytes,
            total=done_bytes,
            speed=0,
            track_id=track_id,
        )
        return {
            'status': 'upgraded',
            'track_id': track_id,
            'title': updated_row.get('title') or title,
            'artist': updated_row.get('artist') or artist,
            'old_rel_path': cur_old_rel,
            'new_rel_path': new_rel_path,
            'old_ext': 'mp3',
            'new_ext': new_ext,
            'old_bitrate_kbps': old_bitrate,
            'new_bitrate_kbps': int(updated_row.get('bitrate_kbps') or chosen_meta.get('bitrate_kbps') or 0),
            'old_size_bytes': old_size,
            'new_size_bytes': done_bytes,
            'deleted_old_mp3': deleted_old_mp3,
            'source': source_short,
        }
    finally:
        part_path.unlink(missing_ok=True)


background.register(UPGRADE_JOB_KIND, process_quality_upgrade_job)
