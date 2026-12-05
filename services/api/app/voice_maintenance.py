"""语音提醒维护接口：管理允许语音提醒的服务、默认音色、项目别名及全局提醒事件流。"""
import asyncio
from datetime import datetime, timezone
import json
import logging
from typing import Literal
import uuid

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from .db import connect

router = APIRouter(prefix='/voice', tags=['语音维护'])

SETTING_SERVICE = 'voice'
SETTING_KEY = 'config'

DEFAULT_CONFIG = {
    'default_voice': '',
    'default_language': 'zh',
    'language_voices': {'zh': '', 'en': ''},
    'project_aliases': {},
    'services': [],
}

SERVICE_CATALOG = [
    {'service': 'deploy.adminpage.succeeded', 'project': 'adminpage', 'name': '{alias} 部署完成', 'default_message': '{alias} 部署已经完成', 'default_alias': 'AdminPage'},
    {'service': 'deploy.adminpage.failed', 'project': 'adminpage', 'name': '{alias} 部署失败', 'default_message': '{alias} 部署失败，请检查日志', 'default_alias': 'AdminPage'},
    {'service': 'deploy.hman.succeeded', 'project': 'hman', 'name': '{alias} 部署完成', 'default_message': '{alias} 部署已经完成', 'default_alias': 'hman'},
    {'service': 'deploy.hman.failed', 'project': 'hman', 'name': '{alias} 部署失败', 'default_message': '{alias} 部署失败，请检查日志', 'default_alias': 'hman'},
    {'service': 'deploy.apiserver.succeeded', 'project': 'apiserver', 'name': '{alias} 部署完成', 'default_message': '{alias} 部署已经完成', 'default_alias': 'apiserver'},
    {'service': 'deploy.apiserver.failed', 'project': 'apiserver', 'name': '{alias} 部署失败', 'default_message': '{alias} 部署失败，请检查日志', 'default_alias': 'apiserver'},
    {'service': 'humidifier.drying', 'project': '', 'name': '加湿器进入烘干', 'default_message': '加湿器已进入烘干模式', 'default_alias': ''},
    {'service': 'humidifier.low_water', 'project': '', 'name': '加湿器缺水提醒', 'default_message': '加湿器缺水，请及时加水', 'default_alias': ''},
]


class ProjectAliasUpdate(BaseModel):
    """单个项目的语音播报别名请求体。"""
    alias: str = Field(min_length=1, max_length=64, description='项目播报别名，如“管理后台”')


class LanguageVoices(BaseModel):
    """中英文默认音色映射。"""
    zh: str = Field(default='', max_length=128, description='中文默认音色')
    en: str = Field(default='', max_length=128, description='英文默认音色')


class VoiceServiceItem(BaseModel):
    """单个服务的语音提醒配置。"""
    service: str = Field(min_length=1, max_length=64, description='服务唯一标识')
    name: str = Field(default='', max_length=64, description='服务显示名称')
    enabled: bool = Field(default=True, description='是否允许语音提醒')
    voice: str = Field(default='', max_length=128, description='专属音色，留空则继承默认音色')
    language: Literal['', 'zh', 'en'] = Field(default='', description='专属语言（zh/en），留空则继承默认语言')
    message: str = Field(default='', max_length=500, description='该服务触发提醒时默认播放的语音内容，可随时修改')
    file_id: str = Field(default='', max_length=64, description='可选：指定播放的已生成音频 ID；传入时自动同步专属音色与语言')


class VoiceServiceUpdate(BaseModel):
    """新增或更新单个服务的语音提醒请求体。"""
    name: str = Field(default='', max_length=64, description='服务显示名称')
    enabled: bool = Field(default=True, description='是否允许语音提醒')
    voice: str = Field(default='', max_length=128, description='专属音色，留空则继承默认音色')
    language: Literal['', 'zh', 'en'] = Field(default='', description='专属语言（zh/en），留空则继承默认语言')
    message: str = Field(default='', max_length=500, description='该服务触发提醒时默认播放的语音内容，可随时修改')
    file_id: str = Field(default='', max_length=64, description='可选：指定播放的已生成音频 ID；传入时自动同步专属音色与语言')


class VoiceConfigUpdate(BaseModel):
    """更新语音全局默认配置（默认音色、默认语言、中英文音色映射及项目别名）。"""
    default_voice: str = Field(default='', max_length=128, description='全局默认音色')
    default_language: Literal['zh', 'en'] = Field(default='zh', description='默认语言：zh（中文）或 en（英文）')
    language_voices: LanguageVoices = Field(default_factory=LanguageVoices, description='中英文各自的默认音色')
    project_aliases: dict[str, str] | None = Field(default=None, description='可选：项目播报别名映射，如 {"adminpage":"管理后台"}；不传则保留现有别名')
    services: list[VoiceServiceItem] | None = Field(default=None, description='可选：整体覆盖服务列表；不传则保留现有服务列表')


def normalize_config(raw: dict | None) -> dict:
    """补齐缺失字段，保证配置结构完整。"""
    data = raw if isinstance(raw, dict) else {}
    lang = data.get('default_language') if data.get('default_language') in ('zh', 'en') else 'zh'
    lv = data.get('language_voices') if isinstance(data.get('language_voices'), dict) else {}
    raw_aliases = data.get('project_aliases') if isinstance(data.get('project_aliases'), dict) else {}
    aliases = {str(k).strip(): str(v).strip() for k, v in raw_aliases.items() if str(k).strip() and str(v).strip()}
    services = data.get('services') if isinstance(data.get('services'), list) else []
    return {
        'default_voice': str(data.get('default_voice') or ''),
        'default_language': lang,
        'language_voices': {
            'zh': str(lv.get('zh') or ''),
            'en': str(lv.get('en') or ''),
        },
        'project_aliases': aliases,
        'services': services,
    }


def load_config() -> dict:
    """从 MySQL service_settings 表读取语音维护配置。"""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT value FROM service_settings WHERE service=%s AND setting_key=%s',
            (SETTING_SERVICE, SETTING_KEY),
        )
        row = cur.fetchone()
    if not row:
        return normalize_config(DEFAULT_CONFIG)
    val = row['value']
    if isinstance(val, str):
        val = json.loads(val)
    return normalize_config(val)


def save_config(config: dict) -> dict:
    """将语音维护配置持久化到 MySQL service_settings 表。"""
    normalized = normalize_config(config)
    payload = json.dumps(normalized, ensure_ascii=False)
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            'INSERT INTO service_settings(service,setting_key,value) VALUES(%s,%s,%s) '
            'ON DUPLICATE KEY UPDATE value=VALUES(value)',
            (SETTING_SERVICE, SETTING_KEY, payload),
        )
        conn.commit()
    return normalized


@router.get('/catalog')
def get_voice_catalog():
    """列出系统内置的细粒度可提醒服务事件，自动应用已配置的项目别名。"""
    aliases = load_config().get('project_aliases', {})
    items = []
    for entry in SERVICE_CATALOG:
        proj = entry['project']
        alias = aliases.get(proj, entry['default_alias']) if proj else ''
        items.append({
            'service': entry['service'],
            'project': proj,
            'alias': alias,
            'name': entry['name'].replace('{alias}', alias) if proj else entry['name'],
            'default_message': entry['default_message'].replace('{alias}', alias) if proj else entry['default_message'],
        })
    return {'items': items}


@router.put('/aliases/{project}')
def upsert_project_alias(project: str, body: ProjectAliasUpdate):
    """设置指定项目的语音播报别名（如 adminpage -> 管理后台）。"""
    key = project.strip()
    if not 1 <= len(key) <= 64:
        raise HTTPException(422, '项目标识长度须为 1~64')
    config = load_config()
    config['project_aliases'][key] = body.alias.strip()
    save_config(config)
    return {'project': key, 'alias': config['project_aliases'][key]}


@router.delete('/aliases/{project}')
def delete_project_alias(project: str):
    """移除指定项目的语音播报别名，恢复使用默认名称。"""
    key = project.strip()
    config = load_config()
    if key not in config['project_aliases']:
        raise HTTPException(404, '未找到该项目别名')
    del config['project_aliases'][key]
    save_config(config)
    return {'deleted_project': key}


@router.get('/config')
def get_voice_config():
    """读取语音维护配置，包含默认音色、默认语言（zh/en）、中英文音色映射及各服务提醒开关。"""
    return load_config()


@router.put('/config')
def update_voice_config(body: VoiceConfigUpdate):
    """更新默认音色、默认语言（zh/en）及中英文音色映射；不传 services 时保留原服务列表。"""
    current = load_config()
    updated = {
        'default_voice': body.default_voice.strip(),
        'default_language': body.default_language,
        'language_voices': {
            'zh': body.language_voices.zh.strip(),
            'en': body.language_voices.en.strip(),
        },
        'project_aliases': body.project_aliases if body.project_aliases is not None else current['project_aliases'],
        'services': [item.model_dump() for item in body.services] if body.services is not None else current['services'],
    }
    return save_config(updated)


def detect_language(text: str) -> Literal['zh', 'en']:
    """根据文本是否包含中文字符自动识别语言（zh/en）。"""
    return 'zh' if any('\u4e00' <= ch <= '\u9fff' for ch in text) else 'en'


def load_voice_file(file_id: str) -> dict | None:
    """按 file_id 查询已生成的音频元数据。"""
    with connect() as conn, conn.cursor() as cur:
        cur.execute('SELECT file_id, voice_id, speech_text, size_bytes, created_at FROM voice_files WHERE file_id=%s', (file_id,))
        return cur.fetchone()


@router.put('/services/{service}')
def upsert_voice_service(service: str, body: VoiceServiceUpdate):
    """新增或更新单个服务的语音提醒开关、播报内容与指定音频；选择音频时自动同步专属音色与语言。"""
    key = service.strip()
    if not 1 <= len(key) <= 64:
        raise HTTPException(422, '服务标识长度须为 1~64')
    config = load_config()
    voice_id = body.voice.strip()
    language = body.language
    message = body.message.strip()
    file_id = body.file_id.strip()
    audio_url = ''
    if file_id:
        record = load_voice_file(file_id)
        if not record:
            raise HTTPException(404, '指定的音频不存在')
        voice_id = str(record.get('voice_id') or '')
        speech_text = str(record.get('speech_text') or '')
        language = detect_language(speech_text)
        if not message:
            message = speech_text
        audio_url = f'/voice/files/{file_id}/audio'
    entry = {
        'service': key,
        'name': body.name.strip() or key,
        'enabled': body.enabled,
        'voice': voice_id,
        'language': language,
        'message': message,
        'file_id': file_id,
        'audio_url': audio_url,
    }
    services = [item for item in config['services'] if item.get('service') != key]
    services.append(entry)
    config['services'] = services
    save_config(config)
    return entry


@router.delete('/services/{service}')
def delete_voice_service(service: str):
    """从语音提醒白名单中移除指定服务。"""
    key = service.strip()
    config = load_config()
    before = len(config['services'])
    config['services'] = [item for item in config['services'] if item.get('service') != key]
    if len(config['services']) == before:
        raise HTTPException(404, '未找到该服务的语音配置')
    save_config(config)
    return {'deleted_service': key}


@router.get('/services/{service}/check')
def check_voice_service(service: str):
    """检查指定服务是否允许语音提醒，并返回继承回退后的生效语言与音色。"""
    key = service.strip()
    config = load_config()
    item = next((s for s in config['services'] if s.get('service') == key), None)
    if not item or not item.get('enabled'):
        fid = str(item.get('file_id') or '') if item else ''
        return {
            'service': key,
            'allowed': False,
            'language': config['default_language'],
            'voice': config['language_voices'].get(config['default_language']) or config['default_voice'],
            'message': str(item.get('message') or '') if item else '',
            'file_id': fid,
            'audio_url': f'/voice/files/{fid}/audio' if fid else '',
        }
    language = item.get('language') or config['default_language']
    voice = item.get('voice') or config['language_voices'].get(language) or config['default_voice']
    fid = str(item.get('file_id') or '')
    return {
        'service': key,
        'allowed': True,
        'language': language,
        'voice': voice,
        'message': str(item.get('message') or ''),
        'file_id': fid,
        'audio_url': f'/voice/files/{fid}/audio' if fid else '',
    }


alert_subscribers: set[asyncio.Queue] = set()
alert_loop: asyncio.AbstractEventLoop | None = None


def _broadcast_alert(payload: dict) -> None:
    """向所有当前在线的网页订阅者广播一次提醒事件。"""
    if not alert_subscribers or alert_loop is None or alert_loop.is_closed():
        return
    frame = 'event: alert\ndata: ' + json.dumps(payload, ensure_ascii=False) + '\n\n'

    def _enqueue():
        for queue in list(alert_subscribers):
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait(frame)
            except asyncio.QueueFull:
                pass

    alert_loop.call_soon_threadsafe(_enqueue)


def dispatch_voice_alert(service_keys: list[str], fallback_message: str = '') -> dict | None:
    """后端业务事件触发入口：无网页在线时无行为；在线时按规则决定播报或仅文字提醒。"""
    if not alert_subscribers or not service_keys:
        return None
    try:
        config = load_config()
    except Exception:
        logging.exception('读取语音维护配置失败')
        return None

    services = config.get('services', [])
    matched = None
    matched_key = service_keys[0]
    for key in service_keys:
        found = next((s for s in services if s.get('service') == key), None)
        if found is not None:
            matched = found
            matched_key = key
            break

    now_iso = datetime.now(timezone.utc).isoformat()
    if not matched or not matched.get('enabled'):
        payload = {
            'id': uuid.uuid4().hex,
            'service': matched_key,
            'action': 'notify_only',
            'audio_url': '',
            'message': (str(matched.get('message') or '') if matched else '') or fallback_message,
            'language': config['default_language'],
            'voice': '',
            'created_at': now_iso,
        }
        _broadcast_alert(payload)
        return payload

    language = matched.get('language') or config['default_language']
    voice_id = matched.get('voice') or config['language_voices'].get(language) or config['default_voice'] or 'jarvis'
    message = str(matched.get('message') or '').strip() or fallback_message
    fid = str(matched.get('file_id') or '').strip()
    audio_url = ''
    if fid:
        record = load_voice_file(fid)
        if record:
            audio_url = f'/voice/files/{fid}/audio'
    if not audio_url and message:
        try:
            from .voice import Speech, generate
            res = generate(Speech(text=message, voice_id=voice_id))
            audio_url = res.get('url', '')
        except Exception:
            logging.exception('自动生成语音提醒音频失败')

    payload = {
        'id': uuid.uuid4().hex,
        'service': matched_key,
        'action': 'play' if audio_url else 'notify_only',
        'audio_url': audio_url,
        'message': message,
        'language': language,
        'voice': voice_id,
        'created_at': now_iso,
    }
    _broadcast_alert(payload)
    return payload


@router.get('/events/stream', response_class=StreamingResponse,
            responses={200: {'content': {'text/event-stream': {}}}})
async def voice_events_stream():
    """全局语音提醒 SSE 流。仅推送连接建立后实时发生的事件，绝不回放历史。前端在根组件保持单连接，收到 event: alert 按 action=play/notify_only 处理。"""
    global alert_loop
    alert_loop = asyncio.get_running_loop()
    queue: asyncio.Queue = asyncio.Queue(maxsize=32)
    alert_subscribers.add(queue)
    from . import dashboard
    dashboard.ensure_monitor()

    async def frames():
        """发送建连标记并持续推送实时提醒，每 15 秒保活。"""
        try:
            yield ': connected\n\n'
            while True:
                try:
                    yield await asyncio.wait_for(queue.get(), timeout=15)
                except asyncio.TimeoutError:
                    yield ': keepalive\n\n'
        finally:
            alert_subscribers.discard(queue)
            dashboard.maybe_stop_monitor()

    return StreamingResponse(
        frames(),
        media_type='text/event-stream',
        headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'},
    )
