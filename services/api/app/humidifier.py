"""对内网前端提供米家加湿器状态及开关操作。"""
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
from fastapi import APIRouter, HTTPException, Query, Response

from .db import connect

router = APIRouter(tags=['Home Assistant'])
ENTITY = 'humidifier.xiaomi_cn_2091476279_p1200'


WATER_ENTITY = 'sensor.xiaomi_cn_2091476279_p1200_water_level_p_6_7'
WATER_STATUS_ENTITY = 'sensor.xiaomi_cn_2091476279_p1200_water_status_p_6_2'
FAULT_ENTITY = 'sensor.xiaomi_cn_2091476279_p1200_fault_p_2_2'
DEFAULT_LOW_WATER_THRESHOLD = 8.0


def read_water_level_state(client):
    """读取剩余水量数值、传感器单位及原始状态文本，传感器请求失败时返回空读数。"""
    try:
        result = client.get(WATER_ENTITY)
        result.raise_for_status()
        sensor = result.json()
        unit = sensor.get('attributes', {}).get('unit_of_measurement')
        raw_state = sensor.get('state')
        raw_text = str(raw_state).strip() if raw_state is not None else None
        try:
            return float(raw_state), unit, raw_text
        except (KeyError, ValueError, TypeError):
            return None, unit, raw_text
    except (httpx.HTTPError, ValueError):
        return None, None, None


def read_water_level(client):
    """读取剩余水量及传感器单位，传感器离线时返回空读数。"""
    level, unit, _ = read_water_level_state(client)
    return level, unit


def read_sensor_state(client, entity_id):
    """读取指定传感器状态文本，离线或未知时返回空值。"""
    try:
        result = client.get(entity_id)
        result.raise_for_status()
        state = result.json().get('state')
    except (httpx.HTTPError, ValueError, AttributeError):
        return None
    if state is None:
        return None
    text = str(state).strip()
    if not text or text.lower() in ('unknown', 'unavailable'):
        return None
    return text


def is_device_low_water(water_status, fault):
    """综合缺水状态与故障传感器判断设备是否已上报缺水或水位偏低。"""
    if (water_status or '').lower() == 'low-water' or fault == '水位偏低':
        return True
    if water_status is not None:
        return False
    return None


def authorization():
    """从数据库获取 Home Assistant 请求头。"""
    with connect() as conn, conn.cursor() as cur:
        cur.execute('SELECT credential_value FROM home_assistant_credentials WHERE credential_name=%s', ('HA_TOKEN',))
        credential = cur.fetchone()
    if not credential or not credential['credential_value']:
        raise HTTPException(503, 'Home Assistant 凭据未配置')
    return {'Authorization': 'Bearer ' + credential['credential_value']}


def set_power(service, action):
    """调用固定加湿器的开关服务并确认上游响应。"""
    headers = authorization()
    try:
        with httpx.Client(trust_env=False, timeout=5) as client:
            result = client.post(f'http://127.0.0.1:8200/api/services/humidifier/{service}',
                                 headers=headers, json={'entity_id': ENTITY})
            result.raise_for_status()
    except httpx.HTTPError:
        raise HTTPException(502, f'Home Assistant {action}请求未确认') from None
    return {'accepted': True}


@router.post('/api/v1/home-assistant/humidifier/turn-off')
def turn_off():
    """关闭米家无雾加湿器3（1200）。无需请求体，成功返回 accepted=true，实际状态可通过 status 查询。"""
    return set_power('turn_off', '关机')


@router.post('/api/v1/home-assistant/humidifier/turn-on')
def turn_on():
    """开启米家无雾加湿器3（1200）。无需请求体，成功返回 accepted=true，实际状态可通过 status 查询。"""
    return set_power('turn_on', '开机')


def is_unknown_below_min_step(water_level_state, water_status, fault):
    """判断在线加湿器是否因水位跌破 8% 进入未映射枚举区间而仅上报 unknown（排除离线 unavailable 与全传感器初始化 unknown）。"""
    if (water_level_state or '').lower() != 'unknown':
        return False
    return water_status is not None or fault is not None


@router.get('/api/v1/home-assistant/humidifier/status')
def humidifier_status(response: Response):
    """查询米家无雾加湿器3（1200）的开关、动作、模式、当前及目标湿度、最后上报时间、剩余水量（water_level 数值，water_level_unit 单位，water_level_state 原始状态）及缺水/故障状态（low_water、water_status、fault）。"""
    response.headers['Cache-Control'] = 'no-store'
    headers = authorization()
    try:
        with httpx.Client(base_url='http://127.0.0.1:8200/api/states/', trust_env=False, timeout=5,
                          headers=headers) as client:
            state = client.get(ENTITY)
            state.raise_for_status()
            data = state.json()
            water_level, water_unit, water_level_state = read_water_level_state(client)
            water_status = read_sensor_state(client, WATER_STATUS_ENTITY)
            fault = read_sensor_state(client, FAULT_ENTITY)
    except (httpx.HTTPError, ValueError):
        raise HTTPException(502, 'Home Assistant 状态查询失败') from None
    attributes = data.get('attributes', {})
    reported = data.get('last_reported')
    return {
        'state': data.get('state'),
        'water_level': water_level,
        'water_level_unit': water_unit,
        'water_level_state': water_level_state,
        'low_water': is_device_low_water(water_status, fault),
        'water_status': water_status,
        'fault': fault,
        'action': attributes.get('action'),
        'mode': attributes.get('mode'),
        'current_humidity': attributes.get('current_humidity'),
        'target_humidity': attributes.get('humidity'),
        'last_reported': datetime.fromisoformat(reported.replace('Z', '+00:00')).astimezone(ZoneInfo('Asia/Shanghai')).isoformat() if reported else None,
    }


@router.get('/api/v1/home-assistant/humidifier/check-water')
def check_water(
    response: Response,
    threshold: float = Query(default=DEFAULT_LOW_WATER_THRESHOLD, ge=0, le=100),
):
    """可选查询参数 threshold（默认 8，范围 0-100）。返回开关 state、水量 water_level（百分数，未知为 null）、原始水位状态 water_level_state、缺水标记 low_water、缺水状态 water_status、故障状态 fault、生效阈值 threshold、原因 reason 和关机受理结果 accepted。仅开机且满足任一条件时请求关机：设备上报缺水/水位偏低、水量严格低于 threshold，或 threshold>0 且设备在线辅助传感器正常而水位枚举跌破 8% 上报为 unknown。"""
    result = {
        'state': None,
        'water_level': None,
        'water_level_state': None,
        'low_water': None,
        'water_status': None,
        'fault': None,
        'threshold': threshold,
        'accepted': False,
    }
    try:
        status = humidifier_status(response)
    except HTTPException as exc:
        response.status_code = exc.status_code
        return {**result, 'reason': 'status_unavailable', 'detail': exc.detail}
    level = status['water_level']
    valid = level is not None and 0 <= level <= 100 and status['water_level_unit'] in (None, '', '%')
    low_water = status.get('low_water')
    water_level_state = status.get('water_level_state')
    water_status = status.get('water_status')
    fault = status.get('fault')
    result.update(
        state=status['state'],
        water_level=level if valid else None,
        water_level_state=water_level_state,
        low_water=low_water,
        water_status=water_status,
        fault=fault,
    )
    if status['state'] not in ('on', 'off'):
        response.status_code = 503
        return {**result, 'reason': 'device_unavailable', 'detail': '加湿器状态不可用'}
    if status['state'] == 'off':
        return {**result, 'reason': 'already_off'}
    unknown_low_water = threshold > 0 and is_unknown_below_min_step(water_level_state, water_status, fault)
    if low_water is not True and not unknown_low_water:
        if not valid:
            return {**result, 'reason': 'water_unavailable'}
        if level >= threshold:
            return {**result, 'reason': 'water_sufficient'}
    try:
        return {**result, **turn_off(), 'reason': 'low_water'}
    except HTTPException as exc:
        response.status_code = exc.status_code
        return {**result, 'reason': 'turn_off_failed', 'detail': exc.detail}
