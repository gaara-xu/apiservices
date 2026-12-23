"""首页音乐排行榜模块：酷我 + 网易云（热歌榜/飙升榜）缓存管理、低音质临时试听与自动最高音质下载。"""
from __future__ import annotations

import asyncio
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

import httpx

from .music_fuzzy import normalize_text, online_fetch_lyric
from .music_sources import (
    AUDIO_EXTS,
    LOSSLESS_EXTS,
    SOURCE_MAP,
    VIDEO_EXTS,
    build_isolated_client,
    httpx_proxy_for_region,
    is_allowed_audio_ext,
)

BEIJING_TZ = timezone(timedelta(hours=8))
DEFAULT_CHART_LIMIT = 20
_DEFAULT_UA = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
    'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36'
)

# 首页默认展示的四个国内免登录排行榜模块（酷我 + 网易云，均国内直连跳过 1087 代理）
CHART_DEFS: list[dict[str, Any]] = [
    {
        'id': 'kuwo_hot',
        'name': '酷我热歌榜',
        'platform': 'kuwo',
        'platform_label': '酷我音乐',
        'source_id': 'KuwoMusicClient',
        'remote_id': '16',
    },
    {
        'id': 'kuwo_soar',
        'name': '酷我飙升榜',
        'platform': 'kuwo',
        'platform_label': '酷我音乐',
        'source_id': 'KuwoMusicClient',
        'remote_id': '93',
    },
    {
        'id': 'netease_hot',
        'name': '网易云热歌榜',
        'platform': 'netease',
        'platform_label': '网易云音乐',
        'source_id': 'NeteaseMusicClient',
        'remote_id': '3778678',
    },
    {
        'id': 'netease_soar',
        'name': '网易云飙升榜',
        'platform': 'netease',
        'platform_label': '网易云音乐',
        'source_id': 'NeteaseMusicClient',
        'remote_id': '19723756',
    },
]
CHART_DEF_MAP: dict[str, dict[str, Any]] = {item['id']: item for item in CHART_DEFS}
SEED_FILE = Path(__file__).with_name('music_charts_seed.json')

# 跨源解析时优先使用的国内免登录主力纯音频源
_CN_FALLBACK_SOURCES: dict[str, list[str]] = {
    'kuwo': ['KuwoMusicClient', 'MiguMusicClient', 'NeteaseMusicClient', 'QQMusicClient'],
    'netease': ['NeteaseMusicClient', 'KuwoMusicClient', 'MiguMusicClient', 'QQMusicClient'],
}

_CACHE_LOCK = threading.Lock()
_MEMORY_CACHE: dict[str, Any] | None = None
_PREVIEW_LOCKS_GUARD = threading.Lock()
_PREVIEW_LOCKS: dict[str, threading.Lock] = {}


def _state_dir() -> Path:
    """返回音乐模块状态根目录（位于 source/music，绝不污染 mp3/）。"""
    return Path(os.getenv('MUSIC_STATE_DIR', '/resources/source/music'))


def charts_cache_path() -> Path:
    """返回排行榜缓存文件路径（source/music/charts_cache.json）。"""
    return _state_dir() / 'charts_cache.json'


def preview_tmp_dir() -> Path:
    """返回试听低音质临时文件目录（source/music/tmp/preview）。"""
    return _state_dir() / 'tmp' / 'preview'


def _tmp_root_dir() -> Path:
    """返回音乐临时目录根路径（source/music/tmp）。"""
    return _state_dir() / 'tmp'


def _work_dir() -> Path:
    """返回 musicdl 工作目录（source/music/work）。"""
    return _state_dir() / 'work'


def _format_duration_sec(sec: float | int | None) -> str:
    """将秒数格式化为 mm:ss 文本。"""
    try:
        total = int(float(sec or 0))
    except (TypeError, ValueError):
        return ''
    if total <= 0:
        return ''
    return f'{total // 60}:{total % 60:02d}'


def _make_item_id(chart_id: str, platform_id: str, song_name: str, singers: str) -> str:
    """为榜单曲目生成稳定的短唯一键，供试听缓存与下载定位使用。"""
    raw = f'{chart_id}:{platform_id or ""}:{song_name}:{singers}'
    return hashlib.sha1(raw.encode('utf-8')).hexdigest()[:14]


def _atomic_write_json(target: Path, data: dict[str, Any]) -> None:
    """先写入临时文件再原子替换目标 JSON，避免中断产生半截缓存文件。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix='charts-', suffix='.tmp', dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        payload = json.dumps(data, ensure_ascii=False, indent=2).encode('utf-8')
        with os.fdopen(fd, 'wb') as fp:
            fp.write(payload)
            fp.flush()
        os.replace(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    """原子写入字节内容至目标路径（用于临时歌词等小文件）。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix='part-', suffix='.part', dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, 'wb') as fp:
            fp.write(data)
            fp.flush()
        os.replace(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _clean_html_entities(text: str) -> str:
    """清理酷我等榜单字段中偶尔出现的 HTML 转义符号。"""
    raw = str(text or '').strip()
    return (
        raw.replace('&amp;', '&')
        .replace('&nbsp;', ' ')
        .replace('&apos;', "'")
        .replace('&#39;', "'")
        .replace('&quot;', '"')
        .strip()
    )


def fetch_kuwo_chart(bang_id: str, chart_id: str, limit: int = DEFAULT_CHART_LIMIT) -> list[dict[str, Any]]:
    """直连酷我官方公开榜单接口抓取前 limit 首曲目（显式跳过 1087 代理）。"""
    with httpx.Client(trust_env=False, timeout=12.0, follow_redirects=True, headers={'User-Agent': _DEFAULT_UA}) as client:
        resp = client.get(
            'http://kbangserver.kuwo.cn/ksong.s',
            params={
                'from': 'pc',
                'fmt': 'json',
                'pn': 0,
                'rn': max(limit, 20),
                'type': 'bang',
                'data': 'content',
                'id': bang_id,
            },
        )
        resp.raise_for_status()
        data = resp.json()
    raw_list = data.get('musiclist') or []
    items: list[dict[str, Any]] = []
    for idx, row in enumerate(raw_list[:limit], start=1):
        song_name = _clean_html_entities(row.get('name') or '')
        if not song_name:
            continue
        singers = _clean_html_entities(row.get('artist') or '').replace('&', ' / ')
        album = _clean_html_entities(row.get('album') or '')
        platform_id = str(row.get('id') or '').removeprefix('MUSIC_').strip()
        try:
            dur_sec = int(float(row.get('duration') or 0)) or None
        except (TypeError, ValueError):
            dur_sec = None
        items.append({
            'item_id': _make_item_id(chart_id, platform_id, song_name, singers),
            'rank': idx,
            'song_name': song_name,
            'singers': singers or '未知艺人',
            'album': album,
            'duration_sec': dur_sec,
            'duration': _format_duration_sec(dur_sec),
            'platform': 'kuwo',
            'platform_id': platform_id,
            'source_id': 'KuwoMusicClient',
        })
    if not items:
        raise RuntimeError(f'酷我榜单 {bang_id} 返回曲目为空')
    return items


def fetch_netease_chart(playlist_id: str, chart_id: str, limit: int = DEFAULT_CHART_LIMIT) -> list[dict[str, Any]]:
    """直连网易云音乐公开榜单接口抓取前 limit 首曲目（显式跳过 1087 代理）。"""
    headers = {'User-Agent': _DEFAULT_UA, 'Referer': 'https://music.163.com/'}
    with httpx.Client(trust_env=False, timeout=12.0, follow_redirects=True, headers=headers) as client:
        resp = client.get(
            'https://music.163.com/api/v6/playlist/detail',
            params={'id': playlist_id, 'n': max(limit, 20), 's': 0},
        )
        resp.raise_for_status()
        data = resp.json()
    tracks = (data.get('playlist') or {}).get('tracks') or []
    items: list[dict[str, Any]] = []
    for idx, row in enumerate(tracks[:limit], start=1):
        song_name = str(row.get('name') or '').strip()
        if not song_name:
            continue
        artists = [str(a.get('name') or '').strip() for a in (row.get('ar') or []) if a.get('name')]
        singers = ' / '.join(artists) or '未知艺人'
        album = str((row.get('al') or {}).get('name') or '').strip()
        platform_id = str(row.get('id') or '').strip()
        try:
            dur_ms = int(float(row.get('dt') or 0))
            dur_sec = (dur_ms // 1000) if dur_ms > 0 else None
        except (TypeError, ValueError):
            dur_sec = None
        items.append({
            'item_id': _make_item_id(chart_id, platform_id, song_name, singers),
            'rank': idx,
            'song_name': song_name,
            'singers': singers,
            'album': album,
            'duration_sec': dur_sec,
            'duration': _format_duration_sec(dur_sec),
            'platform': 'netease',
            'platform_id': platform_id,
            'source_id': 'NeteaseMusicClient',
        })
    if not items:
        raise RuntimeError(f'网易云榜单 {playlist_id} 返回曲目为空')
    return items


def _fetch_single_chart(chart_def: dict[str, Any], limit: int = DEFAULT_CHART_LIMIT) -> list[dict[str, Any]]:
    """按榜单平台分派抓取单个排行榜前 limit 首曲目。"""
    if chart_def['platform'] == 'kuwo':
        return fetch_kuwo_chart(chart_def['remote_id'], chart_def['id'], limit=limit)
    if chart_def['platform'] == 'netease':
        return fetch_netease_chart(chart_def['remote_id'], chart_def['id'], limit=limit)
    raise ValueError(f"不支持的排行榜平台：{chart_def['platform']}")


def _normalize_cache_payload(raw: dict[str, Any] | None) -> dict[str, Any]:
    """规整缓存结构，确保始终包含四个固定排行榜槽位。"""
    raw = raw if isinstance(raw, dict) else {}
    existing_map = {
        str(ch.get('id')): ch
        for ch in (raw.get('charts') or [])
        if isinstance(ch, dict) and ch.get('id')
    }
    charts: list[dict[str, Any]] = []
    for cdef in CHART_DEFS:
        prev = existing_map.get(cdef['id']) or {}
        items = prev.get('items') if isinstance(prev.get('items'), list) else []
        charts.append({
            'id': cdef['id'],
            'name': cdef['name'],
            'platform': cdef['platform'],
            'platform_label': cdef['platform_label'],
            'source_id': cdef['source_id'],
            'updated_at': prev.get('updated_at'),
            'count': len(items),
            'items': items,
        })
    return {
        'updated_at': raw.get('updated_at'),
        'charts': charts,
    }


def _find_preview_file(chart_id: str, item_id: str) -> Path | None:
    """检查试听临时目录中是否已缓存该榜单曲目的低音质音频文件。"""
    pdir = preview_tmp_dir()
    if not pdir.is_dir():
        return None
    prefix = f'{chart_id}_{item_id}.'
    for candidate in pdir.iterdir():
        if not candidate.is_file():
            continue
        if candidate.name.startswith(prefix):
            ext = candidate.suffix.lstrip('.').lower()
            if is_allowed_audio_ext(ext) and candidate.stat().st_size > 0:
                return candidate
    return None


def _decorate_charts_for_api(payload: dict[str, Any]) -> dict[str, Any]:
    """为排行榜曲目补充试听 URL、歌词 URL 与临时试听缓存命中标记。"""
    out_charts = []
    total_tracks = 0
    for ch in payload.get('charts', []):
        cid = ch['id']
        decorated_items = []
        for item in ch.get('items', []):
            iid = item['item_id']
            copied = dict(item)
            copied['chart_id'] = cid
            copied['preview_url'] = f'/api/v1/music/charts/{cid}/tracks/{iid}/preview'
            copied['lyric_url'] = f'/api/v1/music/charts/{cid}/tracks/{iid}/lyric'
            copied['preview_cached'] = _find_preview_file(cid, iid) is not None
            decorated_items.append(copied)
        total_tracks += len(decorated_items)
        out_charts.append({
            'id': cid,
            'name': ch['name'],
            'platform': ch['platform'],
            'platform_label': ch['platform_label'],
            'source_id': ch['source_id'],
            'updated_at': ch.get('updated_at'),
            'count': len(decorated_items),
            'items': decorated_items,
        })
    return {
        'updated_at': payload.get('updated_at'),
        'total_tracks': total_tracks,
        'charts': out_charts,
    }


def load_charts_cache() -> dict[str, Any]:
    """读取排行榜持久化缓存；若首次上线尚未生成缓存，自动从内置初始种子写入缓存。"""
    global _MEMORY_CACHE
    cache_file = charts_cache_path()
    with _CACHE_LOCK:
        if cache_file.is_file():
            try:
                raw = json.loads(cache_file.read_text(encoding='utf-8'))
                _MEMORY_CACHE = _normalize_cache_payload(raw)
                return _decorate_charts_for_api(_MEMORY_CACHE)
            except Exception:
                logging.exception('读取排行榜缓存文件失败，尝试回退内存或初始种子')
        if _MEMORY_CACHE is not None:
            return _decorate_charts_for_api(_MEMORY_CACHE)
        if SEED_FILE.is_file():
            try:
                seed_raw = json.loads(SEED_FILE.read_text(encoding='utf-8'))
                normalized = _normalize_cache_payload(seed_raw)
                _MEMORY_CACHE = normalized
                try:
                    _atomic_write_json(cache_file, normalized)
                except Exception:
                    logging.warning('初始化写入 charts_cache.json 失败，暂用内存种子')
                return _decorate_charts_for_api(normalized)
            except Exception:
                logging.exception('加载内置排行榜初始种子失败')
        empty = _normalize_cache_payload({})
        _MEMORY_CACHE = empty
        return _decorate_charts_for_api(empty)


def refresh_charts_cache(limit: int = DEFAULT_CHART_LIMIT) -> dict[str, Any]:
    """主动刷新四个排行榜缓存：单个榜单失败时保留该榜旧数据，不清空已有歌单。"""
    global _MEMORY_CACHE
    previous = load_charts_cache()
    prev_map = {ch['id']: ch for ch in previous.get('charts', [])}
    now_iso = datetime.now(BEIJING_TZ).isoformat(timespec='seconds')

    refreshed: list[str] = []
    kept_previous: list[str] = []
    errors: dict[str, str] = {}
    new_charts: list[dict[str, Any]] = []

    for cdef in CHART_DEFS:
        cid = cdef['id']
        try:
            items = _fetch_single_chart(cdef, limit=limit)
            new_charts.append({
                'id': cid,
                'name': cdef['name'],
                'platform': cdef['platform'],
                'platform_label': cdef['platform_label'],
                'source_id': cdef['source_id'],
                'updated_at': now_iso,
                'count': len(items),
                'items': items,
            })
            refreshed.append(cid)
        except Exception as exc:
            logging.warning('刷新排行榜 %s 失败，沿用旧缓存：%s', cid, exc)
            errors[cid] = str(exc)[:200]
            old_ch = prev_map.get(cid) or {}
            old_items = [
                {k: v for k, v in it.items() if k not in ('preview_url', 'lyric_url', 'preview_cached', 'chart_id')}
                for it in (old_ch.get('items') or [])
            ]
            new_charts.append({
                'id': cid,
                'name': cdef['name'],
                'platform': cdef['platform'],
                'platform_label': cdef['platform_label'],
                'source_id': cdef['source_id'],
                'updated_at': old_ch.get('updated_at'),
                'count': len(old_items),
                'items': old_items,
            })
            kept_previous.append(cid)

    payload = {
        'updated_at': now_iso if refreshed else previous.get('updated_at'),
        'charts': new_charts,
    }
    if refreshed:
        with _CACHE_LOCK:
            _MEMORY_CACHE = payload
            _atomic_write_json(charts_cache_path(), payload)

    decorated = _decorate_charts_for_api(payload)
    return {
        'updated_at': decorated['updated_at'],
        'refreshed': refreshed,
        'kept_previous': kept_previous,
        'errors': errors,
        'fallback': bool(kept_previous),
        'total_tracks': decorated['total_tracks'],
        'charts': decorated['charts'],
    }


def get_chart_item(chart_id: str, item_id: str) -> dict[str, Any] | None:
    """从当前缓存中定位指定排行榜与曲目对象。"""
    if chart_id not in CHART_DEF_MAP:
        return None
    cache = load_charts_cache()
    for ch in cache.get('charts', []):
        if ch['id'] == chart_id:
            for item in ch.get('items', []):
                if item.get('item_id') == item_id:
                    return item
    return None


def _get_preview_lock(key: str) -> threading.Lock:
    """获取单曲试听下载互斥锁，防止并发点击重复下载同一首临时音频。"""
    with _PREVIEW_LOCKS_GUARD:
        lock = _PREVIEW_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _PREVIEW_LOCKS[key] = lock
        return lock


def _is_valid_audio_song(song: Any) -> bool:
    """校验候选 SongInfo 为合法 HTTP 纯音频且非视频/MV。"""
    url = getattr(song, 'download_url', None)
    if not isinstance(url, str) or not url.startswith(('http://', 'https://')):
        return False
    protocol = str(getattr(song, 'protocol', 'HTTP') or 'HTTP').upper()
    if protocol not in ('HTTP', 'HTTPS', ''):
        return False
    ext = str(getattr(song, 'ext', '') or '').lower().lstrip('.')
    if ext in VIDEO_EXTS or (ext and not is_allowed_audio_ext(ext)):
        return False
    lower_url = url.lower().split('?', 1)[0]
    if any(lower_url.endswith('.' + v) for v in VIDEO_EXTS):
        return False
    return True


def _parse_size_bytes(song: Any) -> int:
    """提取候选曲目的字节大小（优先 file_size_bytes，回退解析 file_size 文本）。"""
    raw_num = getattr(song, 'file_size_bytes', None)
    if isinstance(raw_num, (int, float)) and raw_num > 0:
        return int(raw_num)
    text = str(getattr(song, 'file_size', '') or '').strip().upper()
    m = re.match(r'^([\d.]+)\s*(GB|MB|KB|B)?$', text)
    if not m:
        return 0
    val = float(m.group(1))
    unit = m.group(2) or 'B'
    factor = {'B': 1, 'KB': 1024, 'MB': 1024 ** 2, 'GB': 1024 ** 3}.get(unit, 1)
    return int(val * factor)


def _match_score_for_item(song: Any, target_name: str, target_singer: str) -> float:
    """计算候选在线结果与榜单曲目（歌名 + 歌手）的匹配度（0~100）。"""
    t_name = normalize_text(target_name)
    t_singer = normalize_text(target_singer)
    c_name = normalize_text(getattr(song, 'song_name', ''))
    c_singer = normalize_text(getattr(song, 'singers', ''))
    if not c_name:
        return 0.0
    score = 0.0
    if c_name == t_name:
        score += 60.0
    elif t_name and (t_name in c_name or c_name in t_name):
        score += 42.0
    else:
        return 0.0
    # 尽量避开非原版的伴奏/DJ/铃声，除非目标歌名本身包含对应词
    raw_title = str(getattr(song, 'song_name', '') or '').lower()
    target_lower = target_name.lower()
    for bad in ('伴奏', '铃声', '纯音乐版', '试听版', 'live', 'dj'):
        if bad in raw_title and bad not in target_lower:
            score -= 18.0
    if t_singer and c_singer:
        singer_parts = [normalize_text(p) for p in re.split(r'[/,&、，]+', target_singer) if p.strip()]
        if any(p and p in c_singer for p in singer_parts):
            score += 35.0
        elif c_singer in t_singer:
            score += 25.0
    return score


def _quality_rank_score(ext: str, size_bytes: int, preference: str) -> tuple[int, int]:
    """按 preference（best=最高音质优先，low=低音质试听优先）对合法纯音频排序打分。"""
    ext_l = (ext or 'mp3').lower().lstrip('.')
    is_lossless = ext_l in LOSSLESS_EXTS
    # 过小文件（< 300KB）极可能是 15-30 秒残片或提示音，压低优先级
    likely_full = 1 if (size_bytes == 0 or size_bytes >= 300_000) else 0
    if preference == 'low':
        # 试听优先完整有损音频（MP3/M4A/AAC/OGG），且同等有损下优先体积更小的低码率音频以加快下载
        if not is_lossless:
            tier = 2 if likely_full else 0
            size_key = -(size_bytes if size_bytes > 0 else 5_000_000)
        else:
            tier = 1 if likely_full else 0
            size_key = -(size_bytes if size_bytes > 0 else 30_000_000)
        return (tier, size_key)

    # 正式下载默认最高品质自动顺序降级：无损 (FLAC/WAV) > 320k/高码率 MP3 > 标准 MP3/M4A > 其他
    if not likely_full:
        return (0, size_bytes)
    if is_lossless:
        return (4, size_bytes)
    if ext_l == 'mp3':
        return (3 if size_bytes >= 6_000_000 else 2, size_bytes)
    return (1, size_bytes)


def _search_candidates_for_item(item: dict[str, Any], preference: str) -> list[dict[str, Any]]:
    """跨国内免登录主力源并发搜索并保留歌手供补下载核对，命中理想品质后提前返回，否则按匹配度与目标品质降级排序。"""
    platform = item.get('platform', 'kuwo')
    source_ids = list(_CN_FALLBACK_SOURCES.get(platform, ['KuwoMusicClient', 'NeteaseMusicClient', 'MiguMusicClient', 'QQMusicClient']))
    song_name = str(item.get('song_name') or '').strip()
    singers = str(item.get('singers') or '').strip()
    primary_singer = re.split(r'[/,&、，]+', singers)[0].strip() if singers and singers != '未知艺人' else ''
    keyword = f'{song_name} {primary_singer}'.strip() if primary_singer else song_name

    candidates: list[dict[str, Any]] = []
    cand_lock = threading.Lock()
    ready_event = threading.Event()
    remaining = [len(source_ids)]

    def _is_ideal(cand: dict[str, Any]) -> bool:
        """判断是否已命中目标品质的理想候选（low: 完整有损 MP3/M4A；best: 无损 FLAC/WAV）。"""
        if cand['match_score'] < 75.0:
            return False
        sbytes = cand['size_bytes']
        is_lossless = cand['ext'] in LOSSLESS_EXTS
        if preference == 'low':
            return (not is_lossless) and (sbytes == 0 or 300_000 <= sbytes <= 15_000_000)
        return is_lossless and (sbytes == 0 or sbytes >= 8_000_000)

    def search_one(source_id: str) -> None:
        try:
            client, overrides = build_isolated_client(source_id, _work_dir(), search_size=4)
            urls = client._constructsearchurls(keyword=keyword, rule={}, request_overrides=dict(overrides))
            if not urls:
                return
            bucket: list[Any] = []
            try:
                client._search(
                    keyword=keyword,
                    search_url=urls[0],
                    request_overrides=dict(overrides),
                    song_infos=bucket,
                    progress=_NullChartProgress(),
                    progress_id=0,
                )
            except TypeError:
                client._search(
                    keyword=keyword,
                    search_url=urls[0],
                    request_overrides=dict(overrides),
                    song_infos=bucket,
                    progress=_NullChartProgress(),
                )
            headers = dict(getattr(client, 'default_download_headers', {}) or {})
            cookies = dict(getattr(client, 'default_download_cookies', {}) or {})
            meta = SOURCE_MAP.get(source_id, {})
            for song in bucket:
                if not _is_valid_audio_song(song):
                    continue
                mscore = _match_score_for_item(song, song_name, singers)
                if mscore < 35.0:
                    continue
                ext = str(getattr(song, 'ext', '') or 'mp3').lower().lstrip('.')
                sbytes = _parse_size_bytes(song)
                s_headers = dict(headers)
                s_headers.update(dict(getattr(song, 'default_download_headers', {}) or {}))
                s_cookies = dict(cookies)
                s_cookies.update(dict(getattr(song, 'default_download_cookies', {}) or {}))
                cand = {
                    'source_id': source_id,
                    'source_short': meta.get('short', source_id),
                    'region': meta.get('region', 'cn'),
                    'song_name': str(getattr(song, 'song_name', '') or ''),
                    'singers': str(getattr(song, 'singers', '') or ''),
                    'url': str(getattr(song, 'download_url')),
                    'ext': ext if is_allowed_audio_ext(ext) else 'mp3',
                    'size_bytes': sbytes,
                    'lyric': str(getattr(song, 'lyric', '') or '').strip(),
                    'headers': s_headers,
                    'cookies': s_cookies,
                    'match_score': mscore,
                    'quality_score': _quality_rank_score(ext, sbytes, preference),
                }
                with cand_lock:
                    candidates.append(cand)
                    if _is_ideal(cand):
                        ready_event.set()
        except Exception:
            logging.debug('榜单曲目跨源解析失败 (%s / %s)', source_id, keyword, exc_info=True)
        finally:
            with cand_lock:
                remaining[0] -= 1
                if remaining[0] <= 0:
                    ready_event.set()

    for sid in source_ids:
        threading.Thread(target=search_one, args=(sid,), daemon=True).start()

    ready_event.wait(timeout=22.0)
    with cand_lock:
        snapshot = list(candidates)

    # 优先确保高匹配度，再按目标音质档位（low 选低音质，best 选最高无损->高品->标准）排序
    snapshot.sort(
        key=lambda c: (
            1 if c['match_score'] >= 75.0 else 0,
            c['quality_score'],
            c['match_score'],
        ),
        reverse=True,
    )
    return snapshot


class _NullChartProgress:
    """替代 musicdl 内部进度对象的空实现。"""

    def add_task(self, *args: Any, **kwargs: Any) -> int:
        return 0

    def update(self, *args: Any, **kwargs: Any) -> None:
        return None

    def advance(self, *args: Any, **kwargs: Any) -> None:
        return None

    def __getattr__(self, _name: str):
        return lambda *args, **kwargs: None


def _stream_download_to_part(candidate: dict[str, Any], part_path: Path, on_progress=None, should_cancel=None) -> int:
    """将候选纯音频流式下载到临时 .part 文件并校验非视频与非空字节，支持中途取消检查，返回写入字节数。"""
    proxy = httpx_proxy_for_region(candidate.get('region', 'cn'))
    headers = {str(k): str(v) for k, v in (candidate.get('headers') or {}).items() if v is not None}
    cookies = candidate.get('cookies') or {}
    part_path.parent.mkdir(parents=True, exist_ok=True)
    with httpx.Client(proxy=proxy, trust_env=False, verify=False, follow_redirects=True, timeout=httpx.Timeout(10.0, read=60.0)) as client:
        with client.stream('GET', candidate['url'], headers=headers, cookies=cookies) as resp:
            resp.raise_for_status()
            ct = (resp.headers.get('content-type') or '').lower()
            if ct.startswith('video/') or ct.startswith('text/html'):
                raise ValueError(f'上游返回非音频内容: {ct}')
            total = int(float(resp.headers.get('content-length') or 0)) or int(candidate.get('size_bytes') or 0)
            done = 0
            last_t = time.monotonic()
            last_b = 0
            with part_path.open('wb') as fp:
                for chunk in resp.iter_bytes(chunk_size=131072):
                    if should_cancel and should_cancel():
                        raise RuntimeError('下载任务已取消')
                    if not chunk:
                        continue
                    fp.write(chunk)
                    done += len(chunk)
                    if on_progress:
                        now = time.monotonic()
                        if now - last_t >= 0.25:
                            speed = (done - last_b) / max(now - last_t, 0.001)
                            on_progress(done, total, speed)
                            last_t, last_b = now, done
            if done <= 0:
                raise ValueError('下载音频字节为空')
            return done


def ensure_preview_audio(chart_id: str, item: dict[str, Any]) -> Path:
    """确保排行榜曲目的低音质试听音频已缓存于 source/music/tmp/preview，不存在时自动下载。"""
    item_id = item['item_id']
    cached = _find_preview_file(chart_id, item_id)
    if cached is not None:
        return cached

    lock = _get_preview_lock(f'{chart_id}:{item_id}')
    with lock:
        cached = _find_preview_file(chart_id, item_id)
        if cached is not None:
            return cached

        pdir = preview_tmp_dir()
        pdir.mkdir(parents=True, exist_ok=True)
        candidates = _search_candidates_for_item(item, preference='low')
        if not candidates:
            raise RuntimeError('暂未找到该曲目的免登录可试听音频')

        last_err: Exception | None = None
        for cand in candidates[:4]:
            ext = cand['ext']
            target = pdir / f'{chart_id}_{item_id}.{ext}'
            part = pdir / f'.{chart_id}_{item_id}.{int(time.time() * 1000)}.part'
            try:
                _stream_download_to_part(cand, part)
                os.replace(part, target)
                # 若候选顺带返回了歌词，顺手写入临时歌词文件供同步滚动展示
                if cand.get('lyric'):
                    lrc_path = pdir / f'{chart_id}_{item_id}.lrc'
                    if not lrc_path.is_file():
                        _atomic_write_bytes(lrc_path, cand['lyric'].encode('utf-8'))
                return target
            except Exception as exc:
                part.unlink(missing_ok=True)
                last_err = exc
                continue
        raise RuntimeError(f'低音质试听音频下载失败: {last_err}')


_FAILED_CHART_LYRIC_LOCK = threading.Lock()
_FAILED_CHART_LYRIC_KEYS: set[str] = set()


async def fetch_chart_track_lyric(chart_id: str, item: dict[str, Any]) -> str:
    """获取排行榜曲目歌词：优先读临时缓存 .lrc，缺失时自动拉取一次；若失败则记录标记不再继续重试。"""
    pdir = preview_tmp_dir()
    item_id = item['item_id']
    lrc_path = pdir / f'{chart_id}_{item_id}.lrc'
    if lrc_path.is_file():
        return lrc_path.read_text(encoding='utf-8', errors='replace')
    fail_key = f'{chart_id}:{item_id}'
    with _FAILED_CHART_LYRIC_LOCK:
        if fail_key in _FAILED_CHART_LYRIC_KEYS:
            return ''
    dur_sec = None
    raw_dur = str(item.get('duration') or '').strip()
    if ':' in raw_dur:
        try:
            parts = [float(p) for p in raw_dur.split(':')]
            dur_sec = parts[0] * 60 + parts[1] if len(parts) == 2 else (parts[0] * 3600 + parts[1] * 60 + parts[2] if len(parts) == 3 else None)
        except ValueError:
            dur_sec = None
    try:
        lrc, _ = await online_fetch_lyric(item.get('song_name') or '', item.get('singers') or '', duration_sec=dur_sec)
    except Exception:
        lrc = ''
    if lrc:
        try:
            pdir.mkdir(parents=True, exist_ok=True)
            _atomic_write_bytes(lrc_path, lrc.encode('utf-8'))
        except Exception:
            pass
        return lrc
    with _FAILED_CHART_LYRIC_LOCK:
        if len(_FAILED_CHART_LYRIC_KEYS) > 2000:
            _FAILED_CHART_LYRIC_KEYS.clear()
        _FAILED_CHART_LYRIC_KEYS.add(fail_key)
    return ''


def resolve_best_quality_candidates(item: dict[str, Any]) -> list[dict[str, Any]]:
    """按最高音质自动降级顺序（无损 FLAC/WAV -> 320k MP3 -> 标准音质）解析榜单曲目候选列表。"""
    return _search_candidates_for_item(item, preference='best')


def delete_preview_cache(
    chart_id: str | None = None,
    item_id: str | None = None,
    song_name: str = '',
    singers: str = '',
) -> int:
    """点击下载某首歌曲时，立即删除 tmp/preview 中对应的低音质试听音频与临时歌词缓存。"""
    pdir = preview_tmp_dir()
    if not pdir.is_dir():
        return 0
    prefixes: set[str] = set()
    if chart_id and item_id:
        prefixes.add(f'{chart_id}_{item_id}.')

    target_name = normalize_text(song_name)
    target_singer = normalize_text(singers)
    if target_name:
        cache_data: dict[str, Any] | None = None
        cache_file = charts_cache_path()
        if cache_file.is_file():
            try:
                cache_data = json.loads(cache_file.read_text(encoding='utf-8'))
            except Exception:
                cache_data = None
        elif _MEMORY_CACHE is not None:
            cache_data = _MEMORY_CACHE
        for ch in (cache_data or {}).get('charts', []):
            cid = ch.get('id')
            for it in ch.get('items', []):
                if normalize_text(it.get('song_name')) != target_name:
                    continue
                it_singer = normalize_text(it.get('singers'))
                if target_singer and it_singer and target_singer != it_singer and target_singer not in it_singer and it_singer not in target_singer:
                    continue
                if cid and it.get('item_id'):
                    prefixes.add(f"{cid}_{it['item_id']}.")

    if not prefixes:
        return 0
    deleted = 0
    for path in list(pdir.iterdir()):
        if not path.is_file():
            continue
        if any(path.name.startswith(pref) for pref in prefixes):
            try:
                path.unlink(missing_ok=True)
                deleted += 1
            except OSError:
                pass
    return deleted


def cleanup_music_tmp_files(max_age_hours: float = 0.0) -> dict[str, Any]:
    """清理 source/music/tmp/preview 中的试听临时音频与歌词，以及超过 1 小时的孤儿 .part 文件。"""
    now = time.time()
    preview_cutoff = now - max(0.0, float(max_age_hours)) * 3600.0
    orphan_part_cutoff = now - 3600.0

    deleted_files = 0
    freed_bytes = 0
    remaining_files = 0

    pdir = preview_tmp_dir()
    if pdir.is_dir():
        for path in list(pdir.iterdir()):
            if not path.is_file():
                continue
            try:
                st = path.stat()
            except OSError:
                continue
            if path.suffix == '.part' and st.st_mtime > orphan_part_cutoff:
                remaining_files += 1
                continue
            if max_age_hours <= 0 or st.st_mtime <= preview_cutoff:
                size = st.st_size
                try:
                    path.unlink(missing_ok=True)
                    deleted_files += 1
                    freed_bytes += size
                except OSError:
                    remaining_files += 1
            else:
                remaining_files += 1

    # 同步清理 tmp 根目录下超过 1 小时未完成的孤儿 .part 文件（不影响正在进行中的下载/上传）
    troot = _tmp_root_dir()
    if troot.is_dir():
        for path in list(troot.iterdir()):
            if not path.is_file() or path.suffix != '.part':
                continue
            try:
                st = path.stat()
            except OSError:
                continue
            if st.st_mtime <= orphan_part_cutoff:
                size = st.st_size
                try:
                    path.unlink(missing_ok=True)
                    deleted_files += 1
                    freed_bytes += size
                except OSError:
                    pass

    return {
        'deleted_files': deleted_files,
        'freed_bytes': freed_bytes,
        'remaining_files': remaining_files,
        'max_age_hours': float(max_age_hours),
        'tmp_dir': str(pdir),
    }
