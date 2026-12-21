"""对内网前端提供米家加湿器状态及开关操作。"""
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
from fastapi import APIRouter, HTTPException, Response

from .db import connect

router = APIRouter(tags=['Home Assistant'])
ENTITY = 'humidifier.xiaomi_cn_2091476279_p1200'


WATER_ENTITY = 'sensor.xiaomi_cn_2091476279_p1200_water_level_p_6_7'


def read_water_level(client):
    """读取剩余水量及传感器单位，传感器离线时返回空读数。"""
    try:
        result = client.get(WATER_ENTITY)
        result.raise_for_status()
        sensor = result.json()
        unit = sensor.get('attributes', {}).get('unit_of_measurement')
        try:
            return float(sensor['state']), unit
        except (KeyError, ValueError, TypeError):
            return None, unit
    except (httpx.HTTPError, ValueError):
        return None, None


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


@router.get('/api/v1/home-assistant/humidifier/status')
def humidifier_status(response: Response):
    """查询米家无雾加湿器3（1200）的开关、动作、模式、当前及目标湿度、最后上报时间及剩余水量（water_level 数值，water_level_unit 单位，无法读取时数值为 null）。"""
    response.headers['Cache-Control'] = 'no-store'
    headers = authorization()
    try:
        with httpx.Client(base_url='http://127.0.0.1:8200/api/states/', trust_env=False, timeout=5,
                          headers=headers) as client:
            state = client.get(ENTITY)
            state.raise_for_status()
            data = state.json()
            water_level, water_unit = read_water_level(client)
    except (httpx.HTTPError, ValueError):
        raise HTTPException(502, 'Home Assistant 状态查询失败') from None
    attributes = data.get('attributes', {})
    reported = data.get('last_reported')
    return {
        'state': data.get('state'),
        'water_level': water_level,
        'water_level_unit': water_unit,
        'action': attributes.get('action'),
        'mode': attributes.get('mode'),
        'current_humidity': attributes.get('current_humidity'),
        'target_humidity': attributes.get('humidity'),
        'last_reported': datetime.fromisoformat(reported.replace('Z', '+00:00')).astimezone(ZoneInfo('Asia/Shanghai')).isoformat() if reported else None,
    }


@router.get('/api/v1/home-assistant/humidifier/check-water')
def check_water(response: Response):
    """无需参数。返回检查时的开关 state、水量 water_level（百分数，未知为 null）、原因 reason 和关机受理结果 accepted。仅开机且水量低于 9% 时请求关机。"""
    result = {'state': None, 'water_level': None, 'accepted': False}
    try:
        status = humidifier_status(response)
    except HTTPException as exc:
        response.status_code = exc.status_code
        return {**result, 'reason': 'status_unavailable', 'detail': exc.detail}
    level = status['water_level']
    valid = level is not None and 0 <= level <= 100 and status['water_level_unit'] in (None, '', '%')
    result.update(state=status['state'], water_level=level if valid else None)
    if status['state'] not in ('on', 'off'):
        response.status_code = 503
        return {**result, 'reason': 'device_unavailable', 'detail': '加湿器状态不可用'}
    if status['state'] == 'off':
        return {**result, 'reason': 'already_off'}
    if not valid:
        return {**result, 'reason': 'water_unavailable'}
    if level >= 9:
        return {**result, 'reason': 'water_sufficient'}
    try:
        return {**result, **turn_off(), 'reason': 'low_water'}
    except HTTPException as exc:
        response.status_code = exc.status_code
        return {**result, 'reason': 'turn_off_failed', 'detail': exc.detail}
