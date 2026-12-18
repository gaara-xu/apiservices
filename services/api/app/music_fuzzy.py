"""音乐本地三层模糊搜索（精确子串 + 容错编辑距离 + 拼音谐音）与免登录在线歌词反查。"""
from __future__ import annotations

import asyncio
from difflib import SequenceMatcher
import json
import os
import re
from typing import Any

import httpx

try:
    from pypinyin import Style, lazy_pinyin
except Exception:  # pragma: no cover - 缺少可选拼音库时优雅降级
    Style = None
    lazy_pinyin = None

_TIME_TAG_RE = re.compile(r'\[(?:(\d{1,2}):)?(\d{1,2}):(\d{2})(?:[.:](\d{1,3}))?\]')
_META_TAG_RE = re.compile(r'^\[(ti|ar|al|by|offset|re|ve):.*\]$', re.IGNORECASE)
_CLEAN_RE = re.compile(r'[\s\-_~`!@#$%^&*()+=[\]{}|\\;:\'",.<>/?，。！？、；：“”‘’（）【】《》·…—]+')
_HTML_TAG_RE = re.compile(r'<[^>]+>')
_DEFAULT_UA = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
    'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36'
)


def normalize_text(text: str | None) -> str:
    """将文本转为小写并去除空白与中英文标点，便于统一子串与模糊比对。"""
    if not text:
        return ''
    return _CLEAN_RE.sub('', str(text).lower())


def to_pinyin_pair(text: str | None) -> tuple[str, str]:
    """将中文/混合文本转换为无声调全拼与首字母串；缺少 pypinyin 时返回空串。"""
    raw = str(text or '').strip()
    if not raw or lazy_pinyin is None or Style is None:
        return '', ''
    try:
        full_tokens = lazy_pinyin(raw, style=Style.NORMAL, errors='default')
        init_tokens = lazy_pinyin(raw, style=Style.FIRST_LETTER, errors='default')
        full = normalize_text(''.join(full_tokens))
        initials = normalize_text(''.join(init_tokens))
        return full, initials
    except Exception:
        return '', ''


def parse_lrc_lines(lrc_text: str | None) -> list[list[Any]]:
    """解析 LRC 歌词为按时间排序的 [秒数或None, 歌词原文] 列表，兼容无时间轴纯文本。"""
    if not lrc_text:
        return []
    text = str(lrc_text).replace('\r\n', '\n').replace('\r', '\n')
    timed: list[tuple[float, str]] = []
    plain: list[str] = []
    for raw_line in text.split('\n'):
        line = raw_line.strip('\ufeff\u200b\u200c\u200d\u2060\u00a0 \t')
        if not line or _META_TAG_RE.match(line):
            continue
        matches = list(_TIME_TAG_RE.finditer(line))
        content = _TIME_TAG_RE.sub('', line).strip()
        if not content:
            continue
        if matches:
            for m in matches:
                hh = int(m.group(1) or 0)
                mm = int(m.group(2) or 0)
                ss = int(m.group(3) or 0)
                frac = m.group(4) or ''
                frac_sec = int(frac) / (10 ** len(frac)) if frac else 0.0
                sec = round(hh * 3600 + mm * 60 + ss + frac_sec, 2)
                timed.append((sec, content))
        else:
            plain.append(content)
    if timed:
        timed.sort(key=lambda item: item[0])
        return [[sec, content] for sec, content in timed]
    return [[None, content] for content in plain]


def build_track_index_fields(title: str, artist: str, lrc_text: str | None) -> dict[str, str]:
    """根据歌名、歌手与 LRC 文本生成入库所需的纯文本歌词、逐行 JSON 与拼音索引。"""
    lines = parse_lrc_lines(lrc_text)
    plain_lines = [item[1] for item in lines if item[1]]
    plain_lyric = '\n'.join(plain_lines)
    title_py, title_init = to_pinyin_pair(title)
    artist_py, _ = to_pinyin_pair(artist)
    # 歌词拼音按行保留换行，既便于快速初筛又便于定位命中行
    lyric_py_lines: list[str] = []
    for content in plain_lines[:400]:
        py, _ = to_pinyin_pair(content)
        if py:
            lyric_py_lines.append(py)
    return {
        'lyric_text': plain_lyric[:60000],
        'lyric_lines_json': json.dumps(lines[:600], ensure_ascii=False),
        'title_pinyin': title_py[:1000],
        'title_initials': title_init[:250],
        'artist_pinyin': artist_py[:1000],
        'lyric_pinyin': '\n'.join(lyric_py_lines)[:120000],
    }


def _bigrams(text: str) -> set[str]:
    """生成字符串二元切片集合，用于高速候选行预筛。"""
    if len(text) < 2:
        return {text} if text else set()
    return {text[i:i + 2] for i in range(len(text) - 1)}


def _best_local_ratio(query: str, target: str) -> float:
    """计算查询串在目标文本中最优局部模糊相似度（0.0 到 1.0）。"""
    if not query or not target:
        return 0.0
    if query in target:
        return 1.0
    qlen = len(query)
    tlen = len(target)
    if tlen <= qlen + 4:
        return SequenceMatcher(None, query, target).ratio()
    # 先用字符重合度快速剔除无关文本，降低长歌词遍历开销
    common_chars = len(set(query) & set(target))
    if common_chars / max(len(set(query)), 1) < 0.45:
        return 0.0
    win = qlen + 2
    step = max(1, qlen // 3)
    best = 0.0
    for start in range(0, tlen - qlen + 1, step):
        seg = target[start:start + win]
        score = SequenceMatcher(None, query, seg).ratio()
        if score > best:
            best = score
            if best >= 0.92:
                break
    # 补测末尾窗口
    tail = target[max(0, tlen - win):]
    tail_score = SequenceMatcher(None, query, tail).ratio()
    return max(best, tail_score)


def _decode_lyric_lines(raw: Any) -> list[list[Any]]:
    """安全反序列化曲目的预解析歌词行列表。"""
    if isinstance(raw, list):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            data = json.loads(raw)
            if isinstance(data, list):
                return data
        except Exception:
            return []
    return []


def score_single_track(
    track: dict[str, Any],
    raw_query: str,
    norm_query: str,
    tokens: list[str],
    q_pinyin: str,
    q_initials: str,
) -> dict[str, Any] | None:
    """对单首本地曲目执行三层融合模糊打分，未达到阈值返回 None。"""
    title = str(track.get('title') or '')
    artist = str(track.get('artist') or '')
    album = str(track.get('album') or '')
    rel_path = str(track.get('rel_path') or '')
    norm_title = normalize_text(title)
    norm_artist = normalize_text(artist)
    norm_album = normalize_text(album)
    norm_path = normalize_text(rel_path)

    best_score = 0.0
    match_field = ''
    match_type = ''
    matched_lyric = ''
    matched_time: float | None = None

    def consider(score: float, field: str, mtype: str, lyric: str = '', sec: float | None = None) -> None:
        nonlocal best_score, match_field, match_type, matched_lyric, matched_time
        if score > best_score:
            best_score = score
            match_field = field
            match_type = mtype
            matched_lyric = lyric
            matched_time = sec

    # 第 1 层：歌名 / 歌手 / 专辑 / 文件名精确子串命中
    if norm_query:
        if norm_query == norm_title:
            consider(120.0, 'title', 'exact')
        elif norm_query in norm_title:
            consider(108.0, 'title', 'exact')
        if norm_query == norm_artist:
            consider(102.0, 'artist', 'exact')
        elif norm_query in norm_artist:
            consider(96.0, 'artist', 'exact')
        if norm_query in norm_album:
            consider(88.0, 'album', 'exact')
        if norm_query in norm_path:
            consider(86.0, 'title', 'exact')

    # 多关键词组合匹配（如 "周杰伦 青花瓷"）
    if len(tokens) >= 2:
        combined_meta = f'{norm_title} {norm_artist} {norm_album} {norm_path}'
        if all(tok in combined_meta for tok in tokens):
            consider(104.0, 'title', 'exact')

    # 解析歌词行与拼音索引
    lines = _decode_lyric_lines(track.get('lyric_lines_json'))
    lyric_py_rows = str(track.get('lyric_pinyin') or '').split('\n') if track.get('lyric_pinyin') else []

    # 第 1 层歌词精确命中
    if norm_query and lines:
        for sec, content in lines:
            norm_line = normalize_text(content)
            if not norm_line:
                continue
            if norm_query in norm_line:
                consider(94.0, 'lyric', 'exact', content, sec)
                break
            if len(tokens) >= 2 and all(tok in norm_line for tok in tokens):
                consider(89.0, 'lyric', 'exact', content, sec)
                break

    # 第 2 层：歌名 / 歌手 / 歌词容错模糊匹配（错别字、漏字、多字）
    if len(norm_query) >= 2:
        title_ratio = _best_local_ratio(norm_query, norm_title)
        if title_ratio >= 0.58:
            consider(55.0 + title_ratio * 35.0, 'title', 'fuzzy')
        artist_ratio = _best_local_ratio(norm_query, norm_artist)
        if artist_ratio >= 0.62:
            consider(52.0 + artist_ratio * 32.0, 'artist', 'fuzzy')

        if lines and best_score < 92.0:
            q_bi = _bigrams(norm_query)
            q_chars = set(norm_query)
            best_line_ratio = 0.0
            best_line_item: tuple[float | None, str] | None = None
            for sec, content in lines:
                norm_line = normalize_text(content)
                if len(norm_line) < 2:
                    continue
                # 字符覆盖率快速初筛
                if len(q_chars & set(norm_line)) / max(len(q_chars), 1) < 0.45:
                    continue
                if len(norm_query) >= 3 and q_bi:
                    bi_overlap = len(q_bi & _bigrams(norm_line)) / len(q_bi)
                    if bi_overlap < 0.2 and len(q_chars & set(norm_line)) / max(len(q_chars), 1) < 0.6:
                        continue
                ratio = _best_local_ratio(norm_query, norm_line)
                if ratio > best_line_ratio:
                    best_line_ratio = ratio
                    best_line_item = (sec, content)
            if best_line_item and best_line_ratio >= 0.60:
                consider(52.0 + best_line_ratio * 34.0, 'lyric', 'fuzzy', best_line_item[1], best_line_item[0])

    # 第 3 层：拼音、首字母与谐音错字匹配
    title_py = str(track.get('title_pinyin') or '')
    title_init = str(track.get('title_initials') or '')
    artist_py = str(track.get('artist_pinyin') or '')

    if q_pinyin and len(q_pinyin) >= 2:
        if title_py and q_pinyin in title_py:
            consider(84.0, 'title', 'pinyin')
        elif title_init and norm_query.isascii() and norm_query in title_init:
            consider(81.0, 'title', 'pinyin')
        elif q_initials and len(q_initials) >= 2 and title_init and q_initials in title_init:
            consider(78.0, 'title', 'pinyin')
        elif title_py and len(q_pinyin) >= 4:
            py_ratio = _best_local_ratio(q_pinyin, title_py)
            if py_ratio >= 0.74:
                consider(50.0 + py_ratio * 28.0, 'title', 'pinyin')

        if artist_py and q_pinyin in artist_py:
            consider(77.0, 'artist', 'pinyin')

        # 歌词拼音与同音错字定位
        if lyric_py_rows and best_score < 82.0 and len(q_pinyin) >= 4:
            for idx, py_line in enumerate(lyric_py_rows):
                if not py_line:
                    continue
                if q_pinyin in py_line:
                    sec, orig = lines[idx] if idx < len(lines) else (None, '')
                    consider(79.0, 'lyric', 'pinyin', orig, sec)
                    break
            if best_score < 74.0 and len(q_pinyin) >= 6:
                best_py = 0.0
                best_idx = -1
                for idx, py_line in enumerate(lyric_py_rows):
                    if not py_line or abs(len(py_line) - len(q_pinyin)) > max(len(q_pinyin) * 3, 24):
                        continue
                    r = _best_local_ratio(q_pinyin, py_line)
                    if r > best_py:
                        best_py = r
                        best_idx = idx
                if best_idx >= 0 and best_py >= 0.76:
                    sec, orig = lines[best_idx] if best_idx < len(lines) else (None, '')
                    consider(46.0 + best_py * 30.0, 'lyric', 'pinyin', orig, sec)

    if best_score < 58.0:
        return None

    return {
        'score': round(best_score, 2),
        'match_field': match_field,
        'match_type': match_type,
        'matched_lyric': matched_lyric,
        'matched_time': matched_time,
        'raw_query': raw_query,
    }


def fuzzy_search_tracks(tracks: list[dict[str, Any]], query: str, limit: int | None = None) -> list[dict[str, Any]]:
    """对本地曲库列表执行三层融合模糊搜索并按匹配得分降序返回；limit 为 None 时不截断返回全部结果。"""
    raw_query = (query or '').strip()
    if not raw_query:
        return list(tracks[:limit]) if limit else list(tracks)
    norm_query = normalize_text(raw_query)
    tokens = [tok for tok in (normalize_text(p) for p in re.split(r'\s+', raw_query)) if tok]
    q_pinyin, q_initials = to_pinyin_pair(raw_query)
    if not q_pinyin and norm_query.isascii():
        q_pinyin = norm_query
        q_initials = norm_query

    scored: list[tuple[float, dict[str, Any]]] = []
    for item in tracks:
        hit = score_single_track(item, raw_query, norm_query, tokens, q_pinyin, q_initials)
        if not hit:
            continue
        merged = dict(item)
        merged['match_score'] = hit['score']
        merged['match_field'] = hit['match_field']
        merged['match_type'] = hit['match_type']
        merged['matched_lyric'] = hit['matched_lyric']
        merged['matched_time'] = hit['matched_time']
        scored.append((hit['score'], merged))
    scored.sort(key=lambda pair: (-pair[0], str(pair[1].get('title') or '')))
    sliced = scored[:limit] if limit else scored
    return [item for _, item in sliced]


def _extract_snippet_from_text(lyric_text: str, query: str) -> str:
    """从歌词全文中挑选与查询最相关的一行作为预览片段。"""
    lines = [line[1] for line in parse_lrc_lines(lyric_text) if line[1]]
    if not lines:
        return ''
    nq = normalize_text(query)
    for line in lines:
        if nq and nq in normalize_text(line):
            return line[:120]
    best_line = lines[0]
    best_ratio = 0.0
    for line in lines[:200]:
        ratio = _best_local_ratio(nq, normalize_text(line))
        if ratio > best_ratio:
            best_ratio = ratio
            best_line = line
    return best_line[:120]


async def _lookup_netease_lyrics(query: str) -> list[dict[str, Any]]:
    """通过网易云音乐免登录公开接口按歌词片段反查候选歌曲（国内直连）。"""
    url = 'https://music.163.com/api/search/get'
    headers = {'User-Agent': _DEFAULT_UA, 'Referer': 'https://music.163.com/'}
    data = {'s': query, 'type': '1006', 'limit': '8', 'offset': '0'}
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=6.0) as client:
            resp = await client.post(url, data=data, headers=headers)
            if resp.status_code != 200:
                return []
            payload = resp.json()
    except Exception:
        return []
    songs = ((payload or {}).get('result') or {}).get('songs') or []
    results: list[dict[str, Any]] = []
    for song in songs:
        name = str(song.get('name') or '').strip()
        if not name:
            continue
        artists = ', '.join(str(a.get('name') or '').strip() for a in (song.get('artists') or []) if a.get('name'))
        album = str((song.get('album') or {}).get('name') or '').strip()
        txt_lines = (song.get('lyrics') or {}).get('txt') or ''
        snippet = ''
        if txt_lines:
            cleaned = _HTML_TAG_RE.sub('', str(txt_lines))
            snippet = _extract_snippet_from_text(cleaned, query)
        results.append({
            'song_name': name,
            'singers': artists or '未知艺人',
            'album': album,
            'matched_lyric': snippet,
            'provider': 'netease',
            'provider_label': '网易云歌词',
        })
    return results


async def _lookup_qq_lyrics(query: str) -> list[dict[str, Any]]:
    """通过 QQ 音乐免登录公开接口按歌词片段反查候选歌曲（国内直连）。"""
    url = 'https://c.y.qq.com/soso/fcgi-bin/client_search_cp'
    params = {'w': query, 't': '7', 'format': 'json', 'n': '8', 'p': '1', 'cr': '1'}
    headers = {'User-Agent': _DEFAULT_UA, 'Referer': 'https://y.qq.com/'}
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=6.0) as client:
            resp = await client.get(url, params=params, headers=headers)
            if resp.status_code != 200:
                return []
            payload = resp.json()
    except Exception:
        return []
    items = (((payload or {}).get('data') or {}).get('lyric') or {}).get('list') or []
    results: list[dict[str, Any]] = []
    for item in items:
        name = str(item.get('songname') or '').strip()
        if not name:
            continue
        singers = ', '.join(str(s.get('name') or '').strip() for s in (item.get('singer') or []) if s.get('name'))
        album = str(item.get('albumname') or '').strip()
        content = _HTML_TAG_RE.sub('', str(item.get('content') or '')).replace('\\n', '\n')
        snippet = _extract_snippet_from_text(content, query)
        results.append({
            'song_name': name,
            'singers': singers or '未知艺人',
            'album': album,
            'matched_lyric': snippet,
            'provider': 'qq',
            'provider_label': 'QQ音乐歌词',
        })
    return results


async def _lookup_lrclib(query: str, proxy_url: str | None) -> list[dict[str, Any]]:
    """通过免费公开的 LRCLIB 歌词库按歌词或歌名反查候选歌曲（海外优先走代理）。"""
    url = 'https://lrclib.net/api/search'
    headers = {'User-Agent': _DEFAULT_UA}
    payload: Any = None
    attempts = [proxy_url, None] if proxy_url else [None]
    for proxy in attempts:
        try:
            async with httpx.AsyncClient(proxy=proxy, trust_env=False, timeout=6.0) as client:
                resp = await client.get(url, params={'q': query}, headers=headers)
                if resp.status_code == 200:
                    payload = resp.json()
                    break
        except Exception:
            continue
    if not isinstance(payload, list):
        return []
    results: list[dict[str, Any]] = []
    for item in payload[:8]:
        name = str(item.get('trackName') or '').strip()
        if not name:
            continue
        artist = str(item.get('artistName') or '').strip()
        album = str(item.get('albumName') or '').strip()
        raw_lrc = str(item.get('syncedLyrics') or item.get('plainLyrics') or '')
        snippet = _extract_snippet_from_text(raw_lrc, query)
        results.append({
            'song_name': name,
            'singers': artist or '未知艺人',
            'album': album,
            'matched_lyric': snippet,
            'provider': 'lrclib',
            'provider_label': 'LRCLIB 歌词库',
        })
    return results


async def online_lyric_lookup(query: str, proxy_url: str | None = None, limit: int = 8) -> list[dict[str, Any]]:
    """并发调用多个免登录歌词反查源，聚合去重并返回最匹配的候选歌曲列表。"""
    keyword = (query or '').strip()
    if not keyword:
        return []
    proxy = proxy_url or os.getenv('MUSIC_OVERSEAS_PROXY', 'http://127.0.0.1:1087').strip() or None
    groups = await asyncio.gather(
        _lookup_netease_lyrics(keyword),
        _lookup_qq_lyrics(keyword),
        _lookup_lrclib(keyword, proxy),
        return_exceptions=True,
    )
    merged: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    nq = normalize_text(keyword)
    for group in groups:
        if not isinstance(group, list):
            continue
        for item in group:
            key = (normalize_text(item['song_name']), normalize_text(item['singers'].split(',')[0]))
            if not key[0] or key in seen:
                continue
            seen.add(key)
            # 按命中歌词与查询相似度简单排序，让最贴切结果靠前
            lyric_score = _best_local_ratio(nq, normalize_text(item.get('matched_lyric') or ''))
            title_score = _best_local_ratio(nq, key[0])
            item['_score'] = max(lyric_score, title_score) + (0.05 if item.get('matched_lyric') else 0.0)
            merged.append(item)
    merged.sort(key=lambda x: -x.pop('_score', 0.0))
    return merged[:limit]


async def online_fetch_lyric(title: str, artist: str = '', proxy_url: str | None = None) -> tuple[str, str]:
    """根据歌名与歌手免登录在线补抓 LRC 歌词，返回 (lrc文本, 来源标识)。"""
    clean_title = (title or '').strip()
    clean_artist = (artist or '').strip()
    if not clean_title:
        return '', ''
    proxy = proxy_url or os.getenv('MUSIC_OVERSEAS_PROXY', 'http://127.0.0.1:1087').strip() or None

    # 1. 优先查国内网易云免登录搜歌 + 歌词接口（中文歌命中率最高、直连最快）
    try:
        search_q = f'{clean_title} {clean_artist}'.strip()
        headers = {'User-Agent': _DEFAULT_UA, 'Referer': 'https://music.163.com/'}
        async with httpx.AsyncClient(trust_env=False, timeout=8.0) as client:
            sr = await client.post(
                'https://music.163.com/api/search/get',
                data={'s': search_q, 'type': '1', 'limit': '5', 'offset': '0'},
                headers=headers,
            )
            if sr.status_code == 200:
                songs = ((sr.json() or {}).get('result') or {}).get('songs') or []
                for song in songs[:3]:
                    sid = song.get('id')
                    if not sid:
                        continue
                    lr = await client.get(
                        'https://music.163.com/api/song/lyric',
                        params={'id': str(sid), 'lv': '1', 'kv': '1', 'tv': '-1'},
                        headers=headers,
                    )
                    if lr.status_code != 200:
                        continue
                    lrc = str(((lr.json() or {}).get('lrc') or {}).get('lyric') or '').strip()
                    if lrc and parse_lrc_lines(lrc):
                        return lrc, 'netease'
    except Exception:
        pass

    # 2. 回退 LRCLIB 免费歌词库（优先 syncedLyrics）
    headers = {'User-Agent': _DEFAULT_UA}
    attempts = [proxy, None] if proxy else [None]
    for cur_proxy in attempts:
        try:
            async with httpx.AsyncClient(proxy=cur_proxy, trust_env=False, timeout=8.0) as client:
                params = {'track_name': clean_title}
                if clean_artist:
                    params['artist_name'] = clean_artist
                resp = await client.get('https://lrclib.net/api/get', params=params, headers=headers)
                if resp.status_code == 200:
                    data = resp.json() or {}
                    lrc = str(data.get('syncedLyrics') or data.get('plainLyrics') or '').strip()
                    if lrc and parse_lrc_lines(lrc):
                        return lrc, 'lrclib'
                resp2 = await client.get(
                    'https://lrclib.net/api/search',
                    params={'q': f'{clean_title} {clean_artist}'.strip()},
                    headers=headers,
                )
                if resp2.status_code == 200 and isinstance(resp2.json(), list):
                    for item in resp2.json()[:3]:
                        lrc = str(item.get('syncedLyrics') or item.get('plainLyrics') or '').strip()
                        if lrc and parse_lrc_lines(lrc):
                            return lrc, 'lrclib'
            break
        except Exception:
            continue
    return '', ''
