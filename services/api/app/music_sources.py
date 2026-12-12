"""musicdl 46 个免登录纯音频源清单、并发隔离客户端工厂与国内直连/海外代理分流。

上游致谢与许可声明：
本模块基于 CharlesPikachu/musicdl（PolyForm-Noncommercial-1.0.0），仅用于个人非商业内网音乐检索与试听。
严格剔除所有需登录 Cookie、仅 30 秒试听或强依赖外部视频/HLS CLI 的音源。
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

# 允许的纯音频扩展名白名单与明确禁止的视频/MV 扩展名黑名单
AUDIO_EXTS = {'mp3', 'flac', 'wav', 'm4a', 'aac', 'ogg', 'opus', 'wma'}
VIDEO_EXTS = {'mp4', 'mkv', 'webm', 'flv', 'mov', 'avi', 'm4v', 'ts', 'm3u8'}
LOSSLESS_EXTS = {'flac', 'wav', 'alac', 'ape'}

EXT_TO_MIME = {
    'mp3': 'audio/mpeg',
    'flac': 'audio/flac',
    'wav': 'audio/wav',
    'm4a': 'audio/mp4',
    'aac': 'audio/aac',
    'ogg': 'audio/ogg',
    'opus': 'audio/opus',
    'wma': 'audio/x-ms-wma',
}

# 音源分组展示顺序与中文标签
SOURCE_GROUPS = [
    {'id': 'cn_main', 'label': '国内主流平台'},
    {'id': 'aggregator', 'label': '多源聚合网关'},
    {'id': 'cn_site', 'label': '国内免费/无损站'},
    {'id': 'global', 'label': '海外免登录平台'},
    {'id': 'audio', 'label': '有声书 / 播客'},
]

# 46 个经源码审计与真实实例化验证无需登录 Cookie 的纯音频源（region='cn' 强制跳过 1087 代理直连，'global' 走 1087）
MUSIC_SOURCES: list[dict[str, Any]] = [
    # 1. 国内主流平台（10 个，全部国内直连）
    {'id': 'MiguMusicClient', 'label': '咪咕音乐', 'short': '咪咕', 'group': 'cn_main', 'region': 'cn', 'default': True},
    {'id': 'NeteaseMusicClient', 'label': '网易云音乐', 'short': '网易云', 'group': 'cn_main', 'region': 'cn', 'default': True},
    {'id': 'QQMusicClient', 'label': 'QQ 音乐', 'short': 'QQ', 'group': 'cn_main', 'region': 'cn', 'default': True},
    {'id': 'KuwoMusicClient', 'label': '酷我音乐', 'short': '酷我', 'group': 'cn_main', 'region': 'cn', 'default': True},
    {'id': 'KugouMusicClient', 'label': '酷狗音乐', 'short': '酷狗', 'group': 'cn_main', 'region': 'cn', 'default': False},
    {'id': 'BodianMusicClient', 'label': '波点音乐', 'short': '波点', 'group': 'cn_main', 'region': 'cn', 'default': False},
    {'id': 'SodaMusicClient', 'label': '汽水音乐', 'short': '汽水', 'group': 'cn_main', 'region': 'cn', 'default': False},
    {'id': 'QianqianMusicClient', 'label': '千千音乐', 'short': '千千', 'group': 'cn_main', 'region': 'cn', 'default': False},
    {'id': 'BilibiliMusicClient', 'label': 'B站音频区', 'short': 'B站音频', 'group': 'cn_main', 'region': 'cn', 'default': False},
    {'id': 'FiveSingMusicClient', 'label': '5SING 音乐', 'short': '5SING', 'group': 'cn_main', 'region': 'cn', 'default': False},
    # 2. 多源聚合网关（6 个）
    {'id': 'JBSouMusicClient', 'label': '煎饼搜', 'short': '煎饼搜', 'group': 'aggregator', 'region': 'cn', 'default': False},
    {'id': 'TuneHubMusicClient', 'label': 'TuneHub 聚合', 'short': 'TuneHub', 'group': 'aggregator', 'region': 'cn', 'default': False},
    {'id': 'XiaoBaiMusicClient', 'label': '小白音乐', 'short': '小白', 'group': 'aggregator', 'region': 'cn', 'default': False},
    {'id': 'MyFreeMP3MusicClient', 'label': 'MyFreeMP3', 'short': 'FreeMP3', 'group': 'aggregator', 'region': 'cn', 'default': False},
    {'id': 'GDStudioMusicClient', 'label': 'GD 音乐台', 'short': 'GD音乐', 'group': 'aggregator', 'region': 'global', 'default': False},
    {'id': 'MP3JuiceMusicClient', 'label': 'MP3 Juice', 'short': 'MP3Juice', 'group': 'aggregator', 'region': 'global', 'default': False},
    # 3. 国内第三方免费/无损站（14 个，全部直连且实测免登录可初始化，不启用需登录的夸克网盘解析）
    {'id': 'GequbaoMusicClient', 'label': '歌曲宝', 'short': '歌曲宝', 'group': 'cn_site', 'region': 'cn', 'default': False},
    {'id': 'GequhaiMusicClient', 'label': '歌曲海', 'short': '歌曲海', 'group': 'cn_site', 'region': 'cn', 'default': False},
    {'id': 'GequkeMusicClient', 'label': '歌曲客', 'short': '歌曲客', 'group': 'cn_site', 'region': 'cn', 'default': False},
    {'id': 'BuguyyMusicClient', 'label': '布谷音乐', 'short': '布谷', 'group': 'cn_site', 'region': 'cn', 'default': False},
    {'id': 'FangpiMusicClient', 'label': '放屁音乐', 'short': '放屁', 'group': 'cn_site', 'region': 'cn', 'default': False},
    {'id': 'MituMusicClient', 'label': '米兔音乐', 'short': '米兔', 'group': 'cn_site', 'region': 'cn', 'default': False},
    {'id': 'MGMP3MusicClient', 'label': '木瓜音乐', 'short': '木瓜', 'group': 'cn_site', 'region': 'cn', 'default': False},
    {'id': 'SgogoMusicClient', 'label': '搜歌网', 'short': '搜歌网', 'group': 'cn_site', 'region': 'cn', 'default': False},
    {'id': 'TwoT58MusicClient', 'label': '2t58 音乐', 'short': '2t58', 'group': 'cn_site', 'region': 'cn', 'default': False},
    {'id': 'XMFWAVMusicClient', 'label': '小蜜蜂无损', 'short': '小蜜蜂', 'group': 'cn_site', 'region': 'cn', 'default': False},
    {'id': 'YinyuedaoMusicClient', 'label': '音乐岛', 'short': '音乐岛', 'group': 'cn_site', 'region': 'cn', 'default': False},
    {'id': 'YinyuekuMusicClient', 'label': '音乐库', 'short': '音乐库', 'group': 'cn_site', 'region': 'cn', 'default': False},
    {'id': 'HTQYYMusicClient', 'label': '好听轻音乐', 'short': '好听轻音乐', 'group': 'cn_site', 'region': 'cn', 'default': False},
    {'id': 'LeedodoMusicClient', 'label': '乐多多轻音乐', 'short': '乐多多', 'group': 'cn_site', 'region': 'cn', 'default': False},
    # 4. 海外免登录平台（11 个，统一走 1087 代理）
    {'id': 'YouTubeMusicClient', 'label': 'YouTube Music', 'short': 'YTMusic', 'group': 'global', 'region': 'global', 'default': False},
    {'id': 'SpotifyMusicClient', 'label': 'Spotify', 'short': 'Spotify', 'group': 'global', 'region': 'global', 'default': False},
    {'id': 'QobuzMusicClient', 'label': 'Qobuz HiFi', 'short': 'Qobuz', 'group': 'global', 'region': 'global', 'default': False},
    {'id': 'JooxMusicClient', 'label': 'JOOX 海外版', 'short': 'JOOX', 'group': 'global', 'region': 'global', 'default': False},
    {'id': 'JamendoMusicClient', 'label': 'Jamendo 独立', 'short': 'Jamendo', 'group': 'global', 'region': 'global', 'default': False},
    {'id': 'AudiusMusicClient', 'label': 'Audius', 'short': 'Audius', 'group': 'global', 'region': 'global', 'default': False},
    {'id': 'FMAMusicClient', 'label': 'FMA 自由音乐', 'short': 'FMA', 'group': 'global', 'region': 'global', 'default': False},
    {'id': 'CCMixterMusicClient', 'label': 'ccMixter 混音', 'short': 'ccMixter', 'group': 'global', 'region': 'global', 'default': False},
    {'id': 'JioSaavnMusicClient', 'label': 'JioSaavn', 'short': 'JioSaavn', 'group': 'global', 'region': 'global', 'default': False},
    {'id': 'OpenGameArtMusicClient', 'label': 'OpenGameArt', 'short': 'OGA', 'group': 'global', 'region': 'global', 'default': False},
    {'id': 'WikimediaCommonsMusicClient', 'label': '维基共享音频', 'short': 'Wikimedia', 'group': 'global', 'region': 'global', 'default': False},
    # 5. 有声书 / 播客（5 个）
    {'id': 'XimalayaMusicClient', 'label': '喜马拉雅', 'short': '喜马拉雅', 'group': 'audio', 'region': 'cn', 'default': False},
    {'id': 'QingtingMusicClient', 'label': '蜻蜓 FM', 'short': '蜻蜓FM', 'group': 'audio', 'region': 'cn', 'default': False},
    {'id': 'LizhiMusicClient', 'label': '荔枝 FM', 'short': '荔枝FM', 'group': 'audio', 'region': 'cn', 'default': False},
    {'id': 'LRTSMusicClient', 'label': '懒人听书', 'short': '懒人听书', 'group': 'audio', 'region': 'cn', 'default': False},
    {'id': 'ITunesMusicClient', 'label': 'Apple 播客', 'short': '播客', 'group': 'audio', 'region': 'global', 'default': False},
]

SOURCE_MAP: dict[str, dict[str, Any]] = {item['id']: item for item in MUSIC_SOURCES}
DEFAULT_SOURCE_IDS: list[str] = [item['id'] for item in MUSIC_SOURCES if item['default']]
MAX_SOURCES_PER_SEARCH = 10
SEARCH_SIZE_PER_SOURCE = 8
PER_SOURCE_TIMEOUT = 35


def overseas_proxy_url() -> str | None:
    """获取海外音源使用的本地 HTTP 代理地址，默认指向 110 的 1087 端口。"""
    raw = os.getenv('MUSIC_OVERSEAS_PROXY', os.getenv('HTTP_PROXY', 'http://127.0.0.1:1087')).strip()
    return raw or None


def requests_proxies_for_region(region: str) -> dict[str, str]:
    """按音源区域返回 requests 代理配置：国内源显式清空以跳过环境代理，海外源走 1087。"""
    if region == 'cn':
        return {'http': '', 'https': ''}
    proxy = overseas_proxy_url()
    if proxy:
        return {'http': proxy, 'https': proxy}
    return {}


def httpx_proxy_for_region(region: str) -> str | None:
    """按音源区域返回 httpx 代理参数（配合 trust_env=False 使用）。"""
    if region == 'cn':
        return None
    return overseas_proxy_url()


def _patch_session_network(client: Any, region: str) -> None:
    """强制修正 musicdl 客户端及其内置链接探测器会话的代理继承行为。"""
    session = getattr(client, 'session', None)
    if session is not None and hasattr(session, 'trust_env'):
        session.trust_env = False
        if region == 'global':
            proxy = overseas_proxy_url()
            if proxy:
                session.proxies.update({'http': proxy, 'https': proxy})
        else:
            session.proxies.clear()
    for tester_attr in ('audio_link_tester', 'quark_audio_link_tester'):
        tester = getattr(client, tester_attr, None)
        t_sess = getattr(tester, 'session', None) if tester is not None else None
        if t_sess is not None and hasattr(t_sess, 'trust_env'):
            t_sess.trust_env = False
            if region == 'global':
                proxy = overseas_proxy_url()
                if proxy:
                    t_sess.proxies.update({'http': proxy, 'https': proxy})
            else:
                t_sess.proxies.clear()


def _isolate_musicdl_platformdirs(work_dir: Path) -> None:
    """在导入 musicdl 之前重定向 platformdirs 日志与缓存路径至项目内 source/music/work，禁止写入系统默认目录。"""
    log_dir = (work_dir / 'logs').resolve()
    cache_dir = (work_dir / 'cache').resolve()
    log_dir.mkdir(parents=True, exist_ok=True)
    cache_dir.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault('XDG_STATE_HOME', str(log_dir))
    os.environ.setdefault('XDG_CACHE_HOME', str(cache_dir))
    os.environ.setdefault('XDG_DATA_HOME', str(cache_dir))
    try:
        import platformdirs
        if not getattr(platformdirs, '_apiserver_isolated', False):
            def _redirect_log_dir(appname=None, *_a, **_k):
                target = log_dir / str(appname or 'musicdl')
                target.mkdir(parents=True, exist_ok=True)
                return str(target)

            def _redirect_cache_dir(appname=None, *_a, **_k):
                target = cache_dir / str(appname or 'musicdl')
                target.mkdir(parents=True, exist_ok=True)
                return str(target)

            platformdirs.user_log_dir = _redirect_log_dir
            platformdirs.user_cache_dir = _redirect_cache_dir
            platformdirs.user_data_dir = _redirect_cache_dir
            platformdirs._apiserver_isolated = True
    except Exception:
        pass


def build_isolated_client(source_id: str, work_dir: Path, search_size: int = SEARCH_SIZE_PER_SOURCE) -> tuple[Any, dict[str, Any]]:
    """为单次搜索按音源构造独立隔离的 musicdl 客户端实例并应用国内直连/海外代理分流。"""
    meta = SOURCE_MAP.get(source_id)
    if not meta:
        raise ValueError(f'不支持或已禁用的音乐源：{source_id}')
    region = meta['region']
    work_dir.mkdir(parents=True, exist_ok=True)
    _isolate_musicdl_platformdirs(work_dir)
    from musicdl.modules import BuildMusicClient

    cfg: dict[str, Any] = {
        'type': source_id,
        'search_size_per_source': min(search_size, 4) if meta['group'] == 'audio' else search_size,
        'search_size_per_page': min(search_size, 10),
        'strict_limit_search_size_per_page': True,
        'auto_set_proxies': False,
        'random_update_ua': False,
        'max_retries': 2,
        'maintain_session': False,
        'disable_print': True,
        'work_dir': str(work_dir),
        'default_search_cookies': {},
        'default_download_cookies': {},
        'default_parse_cookies': {},
        'quark_parser_config': {},
    }
    client = BuildMusicClient(module_cfg=cfg)
    orig_init_session = client._initsession

    def patched_init_session() -> None:
        """每次重置底层 Session 时保持区域代理策略，避免国内源误走 1087 VPN。"""
        orig_init_session()
        _patch_session_network(client, region)

    client._initsession = patched_init_session
    _patch_session_network(client, region)

    overrides: dict[str, Any] = {'proxies': requests_proxies_for_region(region)}
    return client, overrides


def is_allowed_audio_ext(ext: str | None) -> bool:
    """校验扩展名是否为允许的纯音频格式，严格拒绝所有视频/MV 后缀。"""
    clean = str(ext or '').lower().lstrip('.').strip()
    if not clean or clean in VIDEO_EXTS:
        return False
    return clean in AUDIO_EXTS
