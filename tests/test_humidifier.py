"""验证米家加湿器状态查询与缺水自动关机逻辑。"""
import sys
import unittest
from pathlib import Path
from unittest import mock

import httpx
from fastapi import HTTPException
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'services/api'))

from app import humidifier
from app.main import app


class FakeResponse:
    """模拟 Home Assistant HTTP 响应对象。"""

    def __init__(self, payload=None, error=None):
        """记录返回载荷或需要抛出的异常。"""
        self._payload = payload
        self._error = error

    def raise_for_status(self):
        """在配置异常时模拟上游请求失败。"""
        if self._error is not None:
            raise self._error

    def json(self):
        """返回模拟的 JSON 状态载荷。"""
        return self._payload


class FakeClient:
    """模拟复用的 Home Assistant 状态查询客户端。"""

    def __init__(self, states):
        """保存按实体 ID 映射的模拟响应字典。"""
        self._states = states

    def __enter__(self):
        """进入上下文管理器返回自身。"""
        return self

    def __exit__(self, exc_type, exc, tb):
        """退出上下文管理器不吞并异常。"""
        return False

    def get(self, entity_id):
        """按实体 ID 返回模拟响应，缺失时模拟 HTTP 异常。"""
        item = self._states.get(entity_id)
        if item is None:
            return FakeResponse(error=httpx.ConnectError('missing'))
        if isinstance(item, Exception):
            return FakeResponse(error=item)
        return FakeResponse(payload=item)


def build_states(
    power='on',
    water_level='8',
    water_unit=None,
    water_status='Normal',
    fault='无故障',
):
    """构造加湿器本体、水量、缺水状态与故障传感器的模拟 HA 状态集。"""
    return {
        humidifier.ENTITY: {
            'state': power,
            'last_reported': '2026-12-23T03:39:00+00:00',
            'attributes': {
                'action': 'humidifying' if power == 'on' else 'off',
                'mode': 'auto',
                'current_humidity': 45,
                'humidity': 55,
            },
        },
        humidifier.WATER_ENTITY: {
            'state': water_level,
            'attributes': {'unit_of_measurement': water_unit},
        },
        humidifier.WATER_STATUS_ENTITY: {'state': water_status},
        humidifier.FAULT_ENTITY: {'state': fault},
    }


class HumidifierTests(unittest.TestCase):
    """覆盖加湿器状态字段扩展、0% 阈值关机、硬件缺水兜底及异常场景。"""

    def setUp(self):
        """初始化 FastAPI 测试客户端并屏蔽无关的数据库访问统计写入。"""
        patcher = mock.patch('app.api_stats.record_visit')
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = TestClient(app)

    def test_status_returns_water_and_fault_fields(self):
        """状态接口应保留原有字段并附带缺水标记、缺水状态与故障状态。"""
        states = build_states(power='on', water_level='17', water_status='Normal', fault=' 无故障 ')
        with mock.patch('app.humidifier.authorization', return_value={'Authorization': 'Bearer test'}), \
             mock.patch('app.humidifier.httpx.Client', return_value=FakeClient(states)):
            resp = self.client.get('/api/v1/home-assistant/humidifier/status')
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data['state'], 'on')
        self.assertEqual(data['water_level'], 17.0)
        self.assertIsNone(data['water_level_unit'])
        self.assertEqual(data['water_level_state'], '17')
        self.assertFalse(data['low_water'])
        self.assertEqual(data['water_status'], 'Normal')
        self.assertEqual(data['fault'], '无故障')
        self.assertEqual(data['action'], 'humidifying')
        self.assertEqual(data['mode'], 'auto')
        self.assertEqual(data['current_humidity'], 45)
        self.assertEqual(data['target_humidity'], 55)
        self.assertTrue(data['last_reported'].endswith('+08:00'))

    def test_check_water_keeps_running_at_8_percent_when_not_low_water(self):
        """开机且运行水量为 8%、硬件未报缺水时不应提前关机。"""
        states = build_states(power='on', water_level='8', water_status='Normal', fault='无故障')
        with mock.patch('app.humidifier.authorization', return_value={'Authorization': 'Bearer test'}), \
             mock.patch('app.humidifier.httpx.Client', return_value=FakeClient(states)), \
             mock.patch('app.humidifier.turn_off') as mock_off:
            resp = self.client.get('/api/v1/home-assistant/humidifier/check-water')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {
            'state': 'on',
            'water_level': 8.0,
            'water_level_state': '8',
            'low_water': False,
            'water_status': 'Normal',
            'fault': '无故障',
            'threshold': 8.0,
            'accepted': False,
            'reason': 'water_sufficient',
        })
        mock_off.assert_not_called()

    def test_check_water_turns_off_at_0_percent(self):
        """开机且运行水量跌至 0%（低于默认 8% 阈值）时应立即请求关机。"""
        states = build_states(power='on', water_level='0', water_status='Normal', fault='无故障')
        with mock.patch('app.humidifier.authorization', return_value={'Authorization': 'Bearer test'}), \
             mock.patch('app.humidifier.httpx.Client', return_value=FakeClient(states)), \
             mock.patch('app.humidifier.turn_off', return_value={'accepted': True}) as mock_off:
            resp = self.client.get('/api/v1/home-assistant/humidifier/check-water')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {
            'state': 'on',
            'water_level': 0.0,
            'water_level_state': '0',
            'low_water': False,
            'water_status': 'Normal',
            'fault': '无故障',
            'threshold': 8.0,
            'accepted': True,
            'reason': 'low_water',
        })
        mock_off.assert_called_once()

    def test_check_water_turns_off_on_device_low_water_status_even_if_level_8_or_missing(self):
        """硬件上报 Low-water 时，即便水量仍为 8% 或未知也必须立即关机。"""
        for raw_level, expected_level in (('8', 8.0), ('unavailable', None)):
            states = build_states(power='on', water_level=raw_level, water_status='Low-water', fault='无故障')
            with mock.patch('app.humidifier.authorization', return_value={'Authorization': 'Bearer test'}), \
                 mock.patch('app.humidifier.httpx.Client', return_value=FakeClient(states)), \
                 mock.patch('app.humidifier.turn_off', return_value={'accepted': True}) as mock_off:
                resp = self.client.get('/api/v1/home-assistant/humidifier/check-water')
            self.assertEqual(resp.status_code, 200)
            body = resp.json()
            self.assertEqual(body['water_level'], expected_level)
            self.assertTrue(body['low_water'])
            self.assertEqual(body['water_status'], 'Low-water')
            self.assertTrue(body['accepted'])
            self.assertEqual(body['reason'], 'low_water')
            mock_off.assert_called_once()

    def test_check_water_turns_off_on_low_water_fault(self):
        """故障传感器上报水位偏低时应作为缺水兜底立即关机。"""
        states = build_states(power='on', water_level='8', water_status='Normal', fault='水位偏低')
        with mock.patch('app.humidifier.authorization', return_value={'Authorization': 'Bearer test'}), \
             mock.patch('app.humidifier.httpx.Client', return_value=FakeClient(states)), \
             mock.patch('app.humidifier.turn_off', return_value={'accepted': True}) as mock_off:
            resp = self.client.get('/api/v1/home-assistant/humidifier/check-water')
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body['low_water'])
        self.assertEqual(body['fault'], '水位偏低')
        self.assertTrue(body['accepted'])
        self.assertEqual(body['reason'], 'low_water')
        mock_off.assert_called_once()

    def test_check_water_turns_off_when_online_water_level_drops_to_unknown(self):
        """开机且辅助传感器正常在线，唯独水位枚举跌破 8% 上报为 unknown 时应立即关机；离线或全 unknown 不误关。"""
        # 1. 真实 0%-8% 区间场景：本体 on、water_status=Normal、fault=无故障、water_level=unknown -> 关机
        low_unknown_states = build_states(power='on', water_level='unknown', water_status='Normal', fault='无故障')
        with mock.patch('app.humidifier.authorization', return_value={'Authorization': 'Bearer test'}), \
             mock.patch('app.humidifier.httpx.Client', return_value=FakeClient(low_unknown_states)), \
             mock.patch('app.humidifier.turn_off', return_value={'accepted': True}) as mock_off:
            resp = self.client.get('/api/v1/home-assistant/humidifier/check-water')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {
            'state': 'on',
            'water_level': None,
            'water_level_state': 'unknown',
            'low_water': False,
            'water_status': 'Normal',
            'fault': '无故障',
            'threshold': 8.0,
            'accepted': True,
            'reason': 'low_water',
        })
        mock_off.assert_called_once()

        # 2. 水位传感器明确报 unavailable（离线/断连）时不能误关
        unavail_level_states = build_states(power='on', water_level='unavailable', water_status='Normal', fault='无故障')
        with mock.patch('app.humidifier.authorization', return_value={'Authorization': 'Bearer test'}), \
             mock.patch('app.humidifier.httpx.Client', return_value=FakeClient(unavail_level_states)), \
             mock.patch('app.humidifier.turn_off') as mock_off_unavail:
            resp_u = self.client.get('/api/v1/home-assistant/humidifier/check-water')
        self.assertEqual(resp_u.status_code, 200)
        self.assertEqual(resp_u.json()['reason'], 'water_unavailable')
        self.assertEqual(resp_u.json()['water_level_state'], 'unavailable')
        mock_off_unavail.assert_not_called()

        # 3. 显式传 threshold=0（仅依赖硬件 Low-water/水位偏低）时，不因 unknown 提前关机
        with mock.patch('app.humidifier.authorization', return_value={'Authorization': 'Bearer test'}), \
             mock.patch('app.humidifier.httpx.Client', return_value=FakeClient(low_unknown_states)), \
             mock.patch('app.humidifier.turn_off') as mock_off_zero:
            resp_z = self.client.get('/api/v1/home-assistant/humidifier/check-water?threshold=0')
        self.assertEqual(resp_z.status_code, 200)
        self.assertEqual(resp_z.json()['reason'], 'water_unavailable')
        mock_off_zero.assert_not_called()

    def test_check_water_supports_custom_threshold(self):
        """支持通过 threshold 查询参数覆盖默认 8% 阈值。"""
        states = build_states(power='on', water_level='8', water_status='Normal', fault='无故障')
        with mock.patch('app.humidifier.authorization', return_value={'Authorization': 'Bearer test'}), \
             mock.patch('app.humidifier.httpx.Client', return_value=FakeClient(states)), \
             mock.patch('app.humidifier.turn_off', return_value={'accepted': True}) as mock_off:
            resp = self.client.get('/api/v1/home-assistant/humidifier/check-water?threshold=9')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()['threshold'], 9.0)
        self.assertTrue(resp.json()['accepted'])
        self.assertEqual(resp.json()['reason'], 'low_water')
        mock_off.assert_called_once()

        states_zero = build_states(power='on', water_level='0', water_status='Normal', fault='无故障')
        with mock.patch('app.humidifier.authorization', return_value={'Authorization': 'Bearer test'}), \
             mock.patch('app.humidifier.httpx.Client', return_value=FakeClient(states_zero)), \
             mock.patch('app.humidifier.turn_off') as mock_off_zero:
            resp_zero = self.client.get('/api/v1/home-assistant/humidifier/check-water?threshold=0')
        self.assertEqual(resp_zero.status_code, 200)
        self.assertFalse(resp_zero.json()['accepted'])
        self.assertEqual(resp_zero.json()['reason'], 'water_sufficient')
        mock_off_zero.assert_not_called()

    def test_check_water_already_off_and_error_cases(self):
        """已关机、水量不可用、设备离线及关机失败应返回约定的原因和状态码。"""
        # 已关机即使缺水也不重复发送关机请求
        off_states = build_states(power='off', water_level='0', water_status='Low-water', fault='水位偏低')
        with mock.patch('app.humidifier.authorization', return_value={'Authorization': 'Bearer test'}), \
             mock.patch('app.humidifier.httpx.Client', return_value=FakeClient(off_states)), \
             mock.patch('app.humidifier.turn_off') as mock_off:
            resp = self.client.get('/api/v1/home-assistant/humidifier/check-water')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()['reason'], 'already_off')
        self.assertFalse(resp.json()['accepted'])
        mock_off.assert_not_called()

        # 开机且无缺水信号、水量读数不可用
        unknown_states = build_states(power='on', water_level='unknown', water_status='unknown', fault='unknown')
        with mock.patch('app.humidifier.authorization', return_value={'Authorization': 'Bearer test'}), \
             mock.patch('app.humidifier.httpx.Client', return_value=FakeClient(unknown_states)):
            resp_unknown = self.client.get('/api/v1/home-assistant/humidifier/check-water')
        self.assertEqual(resp_unknown.status_code, 200)
        self.assertEqual(resp_unknown.json()['reason'], 'water_unavailable')
        self.assertIsNone(resp_unknown.json()['water_level'])
        self.assertIsNone(resp_unknown.json()['low_water'])

        # 设备本体状态不可用
        unavail_states = build_states(power='unavailable', water_level='0', water_status='Normal', fault='无故障')
        with mock.patch('app.humidifier.authorization', return_value={'Authorization': 'Bearer test'}), \
             mock.patch('app.humidifier.httpx.Client', return_value=FakeClient(unavail_states)):
            resp_unavail = self.client.get('/api/v1/home-assistant/humidifier/check-water')
        self.assertEqual(resp_unavail.status_code, 503)
        self.assertEqual(resp_unavail.json()['reason'], 'device_unavailable')

        # 触发关机但上游关机接口失败
        zero_states = build_states(power='on', water_level='0', water_status='Normal', fault='无故障')
        with mock.patch('app.humidifier.authorization', return_value={'Authorization': 'Bearer test'}), \
             mock.patch('app.humidifier.httpx.Client', return_value=FakeClient(zero_states)), \
             mock.patch('app.humidifier.turn_off', side_effect=HTTPException(502, 'Home Assistant 关机请求未确认')):
            resp_fail = self.client.get('/api/v1/home-assistant/humidifier/check-water')
        self.assertEqual(resp_fail.status_code, 502)
        self.assertEqual(resp_fail.json()['reason'], 'turn_off_failed')
        self.assertFalse(resp_fail.json()['accepted'])

        # 辅助缺水/故障传感器读取异常时不影响主状态查询与按水量判定
        partial_states = {
            humidifier.ENTITY: build_states(power='on', water_level='8')[humidifier.ENTITY],
            humidifier.WATER_ENTITY: build_states(power='on', water_level='8')[humidifier.WATER_ENTITY],
        }
        with mock.patch('app.humidifier.authorization', return_value={'Authorization': 'Bearer test'}), \
             mock.patch('app.humidifier.httpx.Client', return_value=FakeClient(partial_states)), \
             mock.patch('app.humidifier.turn_off') as mock_off_partial:
            resp_partial = self.client.get('/api/v1/home-assistant/humidifier/check-water')
        self.assertEqual(resp_partial.status_code, 200)
        self.assertEqual(resp_partial.json()['reason'], 'water_sufficient')
        self.assertIsNone(resp_partial.json()['low_water'])
        self.assertIsNone(resp_partial.json()['water_status'])
        self.assertIsNone(resp_partial.json()['fault'])
        mock_off_partial.assert_not_called()

        # 上游 HA 主状态查询失败时返回 502 与 status_unavailable
        broken_states = {humidifier.ENTITY: httpx.ConnectError('ha down')}
        with mock.patch('app.humidifier.authorization', return_value={'Authorization': 'Bearer test'}), \
             mock.patch('app.humidifier.httpx.Client', return_value=FakeClient(broken_states)):
            resp_broken = self.client.get('/api/v1/home-assistant/humidifier/check-water')
        self.assertEqual(resp_broken.status_code, 502)
        self.assertEqual(resp_broken.json()['reason'], 'status_unavailable')
        self.assertEqual(resp_broken.json()['threshold'], 8.0)

        # threshold 越界时返回 422 参数校验错误
        resp_invalid = self.client.get('/api/v1/home-assistant/humidifier/check-water?threshold=101')
        self.assertEqual(resp_invalid.status_code, 422)


if __name__ == '__main__':
    unittest.main()
