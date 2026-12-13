"""通过 Home Assistant 控制两台米家空调伴侣。"""
from datetime import datetime
from typing import Literal
from zoneinfo import ZoneInfo

import httpx
from fastapi import APIRouter, HTTPException, Query, Response

from .humidifier import authorization

router = APIRouter(prefix='/api/v1/home-assistant/air-conditioner', tags=['Home Assistant'])
Device = Literal['main', 'bedroom']
ENTITIES = {
    'main': 'climate.lumi_cn_876365324_mcn02',
    'bedroom': 'climate.lumi_cn_750595786_mcn02',
}


# 读取指定空调，或在确认可用后调用固定的空调服务。
def request_ac(device: Device, service: str = '', **params):
    entity = ENTITIES[device]
    try:
        with httpx.Client(base_url='http://127.0.0.1:8200/api/', headers=authorization(),
                          trust_env=False, timeout=5) as client:
            result = client.get('states/' + entity)
            result.raise_for_status()
            data = result.json()
            if not service:
                return data
            if data['state'] in ('unavailable', 'unknown'):
                raise HTTPException(503, '空调不可用或状态未知')
            result = client.post('services/climate/' + service, json={'entity_id': entity, **params})
            result.raise_for_status()
            return {'accepted': True}
    except (httpx.HTTPError, ValueError, KeyError):
        raise HTTPException(502, 'Home Assistant 空调请求未确认') from None


@router.get('/status')
def status(response: Response, device: Device = 'main'):
    """查询空调开关、模式、动作、温度、风速和扫风。main 为空调，bedroom 为主卧空调 11494。离线返回 unavailable。"""
    response.headers['Cache-Control'] = 'no-store'
    data = request_ac(device)
    attrs = data.get('attributes', {})
    mode = data['state']
    reported = data.get('last_reported')
    return {
        'device': device,
        'state': mode if mode in ('off', 'unavailable', 'unknown') else 'on',
        'mode': mode,
        'action': attrs.get('hvac_action'),
        'current_temperature': attrs.get('current_temperature'),
        'target_temperature': attrs.get('temperature'),
        'fan_mode': attrs.get('fan_mode'),
        'swing_mode': attrs.get('swing_mode'),
        'last_reported': datetime.fromisoformat(reported.replace('Z', '+00:00')).astimezone(
            ZoneInfo('Asia/Shanghai')).isoformat() if reported else None,
    }


@router.post('/turn-on')
def turn_on(device: Device = 'main'):
    """开机。控制接口返回 accepted=true 表示上游已受理，可通过 status 回读。"""
    return request_ac(device, 'turn_on')


@router.post('/turn-off')
def turn_off(device: Device = 'main'):
    """关闭指定空调。"""
    return request_ac(device, 'turn_off')


@router.post('/set-temperature')
def set_temperature(temperature: int = Query(ge=16, le=30), device: Device = 'main'):
    """设置目标温度，范围为 16 至 30 摄氏度，步长 1 度。"""
    return request_ac(device, 'set_temperature', temperature=temperature)


@router.post('/set-mode')
def set_mode(mode: Literal['auto', 'cool', 'dry', 'heat', 'fan_only'], device: Device = 'main'):
    """设置自动、制冷、除湿、制热或送风模式，可能同时开机。"""
    return request_ac(device, 'set_hvac_mode', hvac_mode=mode)


@router.post('/set-fan')
def set_fan(fan: Literal['自动', '低', '中', '高'], device: Device = 'main'):
    """设置空调风速。"""
    return request_ac(device, 'set_fan_mode', fan_mode=fan)


@router.post('/set-swing')
def set_swing(swing: Literal['off', 'vertical'], device: Device = 'main'):
    """关闭扫风或开启上下扫风。"""
    return request_ac(device, 'set_swing_mode', swing_mode=swing)
