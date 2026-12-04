"""验证语音维护配置、服务白名单与默认音色/语言回退逻辑。"""
import sys
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'services/api'))

from app import voice_maintenance as voice
from app.main import app


class VoiceMaintenanceTests(unittest.TestCase):
    """覆盖语音配置读写、单服务增删改与提醒权限/音色解析。"""

    def test_voice_config_and_service_lifecycle(self):
        store = {}

        def fake_load():
            return voice.normalize_config(store.get('cfg'))

        def fake_save(cfg):
            store['cfg'] = voice.normalize_config(cfg)
            return store['cfg']

        client = TestClient(app)
        with mock.patch('app.voice_maintenance.load_config', side_effect=fake_load), \
             mock.patch('app.voice_maintenance.save_config', side_effect=fake_save):
            r_alias = client.put('/voice/aliases/adminpage', json={'alias': '管理后台'})
            self.assertEqual(r_alias.status_code, 200)
            self.assertEqual(r_alias.json(), {'project': 'adminpage', 'alias': '管理后台'})

            r_catalog = client.get('/voice/catalog')
            self.assertEqual(r_catalog.status_code, 200)
            admin_item = next(item for item in r_catalog.json()['items'] if item['service'] == 'deploy.adminpage.succeeded')
            self.assertEqual(admin_item['alias'], '管理后台')
            self.assertEqual(admin_item['default_message'], '管理后台 部署已经完成')

            r_del_alias = client.delete('/voice/aliases/adminpage')
            self.assertEqual(r_del_alias.status_code, 200)

            r_init = client.get('/voice/config')
            self.assertEqual(r_init.status_code, 200)
            self.assertEqual(r_init.json()['default_language'], 'zh')

            r_put = client.put('/voice/config', json={
                'default_voice': 'global-default',
                'default_language': 'zh',
                'language_voices': {'zh': 'zh-xiaoxiao', 'en': 'en-jenny'},
            })
            self.assertEqual(r_put.status_code, 200)
            self.assertEqual(r_put.json()['language_voices'], {'zh': 'zh-xiaoxiao', 'en': 'en-jenny'})

            r_svc = client.put('/voice/services/frontend_deploy', json={
                'name': '前端部署', 'enabled': True, 'voice': '', 'language': 'en', 'message': 'Deployment finished'
            })
            self.assertEqual(r_svc.status_code, 200)
            self.assertEqual(r_svc.json()['message'], 'Deployment finished')

            r_check = client.get('/voice/services/frontend_deploy/check')
            self.assertEqual(r_check.status_code, 200)
            self.assertEqual(r_check.json(), {
                'service': 'frontend_deploy',
                'allowed': True,
                'language': 'en',
                'voice': 'en-jenny',
                'message': 'Deployment finished',
                'file_id': '',
                'audio_url': '',
            })

            r_mod = client.put('/voice/services/frontend_deploy', json={
                'name': '前端部署', 'enabled': True, 'voice': '', 'language': 'zh', 'message': '部署已经完成'
            })
            self.assertEqual(r_mod.status_code, 200)
            self.assertEqual(r_mod.json()['message'], '部署已经完成')

            fake_audio = {'file_id': 'a' * 64, 'voice_id': 'jarvis', 'speech_text': 'Deployment finished', 'size_bytes': 1024}
            with mock.patch('app.voice_maintenance.load_voice_file', return_value=fake_audio):
                r_bind = client.put('/voice/services/frontend_deploy', json={
                    'name': '前端部署', 'enabled': True, 'voice': 'other', 'language': 'zh', 'message': '', 'file_id': 'a' * 64
                })
            self.assertEqual(r_bind.status_code, 200)
            self.assertEqual(r_bind.json()['voice'], 'jarvis')
            self.assertEqual(r_bind.json()['language'], 'en')
            self.assertEqual(r_bind.json()['message'], 'Deployment finished')
            self.assertEqual(r_bind.json()['audio_url'], f"/voice/files/{'a' * 64}/audio")

            r_unregistered = client.get('/voice/services/unknown_svc/check')
            self.assertEqual(r_unregistered.status_code, 200)
            self.assertFalse(r_unregistered.json()['allowed'])

            r_del = client.delete('/voice/services/frontend_deploy')
            self.assertEqual(r_del.status_code, 200)
            self.assertEqual(client.delete('/voice/services/frontend_deploy').status_code, 404)

    def test_dispatch_voice_alert_rules(self):
        """无网页在线时无行为；在线时按开关返回 play 或 notify_only。"""
        import asyncio
        voice.alert_subscribers.clear()
        self.assertIsNone(voice.dispatch_voice_alert(['deploy.adminpage.succeeded'], '完成'))

        fake_q = asyncio.Queue(maxsize=4)
        voice.alert_subscribers.add(fake_q)
        try:
            cfg = voice.normalize_config({
                'default_voice': 'jarvis',
                'default_language': 'zh',
                'services': [
                    {'service': 'adminpage_deploy_ok', 'enabled': True, 'file_id': 'b' * 64, 'message': '部署完成', 'voice': 'jarvis', 'language': 'zh'},
                    {'service': 'hman_deploy_ok', 'enabled': False, 'message': 'hman 完成'},
                ],
            })
            with mock.patch('app.voice_maintenance.load_config', return_value=cfg), \
                 mock.patch('app.voice_maintenance.load_voice_file', return_value={'file_id': 'b' * 64}), \
                 mock.patch('app.voice_maintenance._broadcast_alert') as broadcast:
                res_play = voice.dispatch_voice_alert(['deploy.adminpage.succeeded', 'adminpage_deploy_ok'], '默认')
                self.assertEqual(res_play['action'], 'play')
                self.assertEqual(res_play['audio_url'], f"/voice/files/{'b' * 64}/audio")

                res_notify = voice.dispatch_voice_alert(['deploy.hman.succeeded', 'hman_deploy_ok'], '默认')
                self.assertEqual(res_notify['action'], 'notify_only')
                self.assertEqual(res_notify['audio_url'], '')
                self.assertEqual(broadcast.call_count, 2)
        finally:
            voice.alert_subscribers.clear()


if __name__ == '__main__':
    unittest.main()
