"""管理端设置接口回归。只用临时配置和环回假服务，不加载实际音频引擎。"""
import asyncio
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import web

DEVICE = Path(__file__).resolve().parents[1]
os.environ.setdefault('ADMIN_PY', str(DEVICE / 'admin' / 'thinksmart-admin.py'))
os.environ.setdefault('ADMIN_HTML', str(DEVICE / 'admin' / 'web' / 'index.html'))
import test_admin_20261120 as fixture

A = fixture.A
SETTINGS = '/admin/api/settings'


class FastSettingsTests(fixture.Base):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.login()
        self.reloads = []
        self.requests = []
        self.trial = {'active': True, 'count': 3, 'samples': [{'text': '你好', 'alias': '你好'}]}
        self.screen = False
        self.version = 1

        async def handle(request):
            self.requests.append((request.method, request.path_qs))
            if request.path == '/kiosk/internal/reload':
                sections = (await request.json())['sections']
                self.reloads.append(sections)
                results = {'TTS': {'note': '重新连接后生效'}} if 'TTS' in sections else {}
                return web.json_response({'ok': True, 'results': results})
            if request.path == '/kiosk/internal/diag':
                return web.json_response({'ok': True, 'call_learning': self.trial, 'asr_recent': ['test']})
            if request.path == '/kiosk/internal/memory':
                return web.json_response({'devices': [{'device': 'test', 'memory': {'version': self.version}}]})
            if request.path == '/api/display/preview':
                self.screen = True
            if request.path == '/api/display':
                return web.json_response({'screen_on': self.screen})
            if request.path == '/api/study':
                return web.json_response({'enabled': True, 'focus': {'active': True}})
            return web.json_response({'ok': True})

        app = web.Application()
        app.router.add_route('*', '/{path:.*}', handle)
        A.HUB_API = A.CLIENT_API = A.MONITOR_API = A.STUDY_API = A.HOME_API = await self.fake(app)

    async def save(self, payload, section='voice'):
        r = await self.client.post(f'{SETTINGS}/{section}', json=payload, headers=self.hdr())
        self.assertEqual(r.status, 200, await r.text())
        data = await r.json()
        self.assertTrue(data['ok'])
        for key in ('llm', 'voice', 'extra', 'device', 'study', 'summary', 'apis'):
            self.assertIsInstance(data[key], dict)
        return data

    async def test_voice_only_changed_engines(self):
        form = {'asr': {'selected': 'SherpaXASR'}, 'tts': {'selected': 'EdgeTTS'}}
        await self.save(form)
        self.reloads.clear()
        with patch.object(A, 'mutate_hub_yaml', wraps=A.mutate_hub_yaml) as mutate:
            await self.save({**form, 'wakeup': {'kws_gain_db': 13}})
            mutate.assert_not_called()
        self.assertEqual(self.reloads, [])
        self.requests.clear()
        form['tts']['edge'] = {'rate': 9}
        reply = await self.save(form)
        self.assertEqual(self.reloads, [['TTS']])
        self.assertIn('重新连接', reply['note'])
        self.assertIn(('POST', '/kiosk/internal/diag'), self.requests)
        self.requests.clear()
        form['asr']['sherpa'] = {'num_threads': 3}
        await self.save(form)
        self.assertEqual(self.reloads, [['TTS'], ['ASR']])
        self.assertNotIn(('POST', '/kiosk/internal/diag'), self.requests)
        await self.save({**form, 'session': {'enable_greeting': False}})
        self.assertEqual(self.reloads[-1], ['enable_greeting'])
        await self.save({**form, 'vad': {'silence_ms': 630}})
        self.assertEqual(self.reloads[-1], ['VAD'])

    async def test_wakeup_patch_preserves_other_fields_and_selected_engines(self):
        await self.save({'asr': {'selected': 'MacASR', 'mac': {'base_url': 'http://127.0.0.1:1234/v1'}},
                         'tts': {'selected': 'IndexStreamTTS', 'index_stream': {'api_url': 'http://127.0.0.1:5678/tts'}},
                         'wakeup': {'kws_gain_db': 17, 'kws_threshold': 0.31}})
        self.reloads.clear()
        result = await self.save({'wakeup': {'follow_up_seconds': 15}})
        self.assertEqual(result['voice']['tts']['selected'], 'IndexStreamTTS')
        self.assertEqual(result['voice']['asr']['selected'], 'MacASR')
        settings = json.loads(A.CLIENT_CFG.read_text())
        self.assertEqual((settings['kws_gain_db'], settings['kws_threshold']), (17, 0.31))
        self.assertEqual(settings['follow_up_seconds'], 15)
        await self.save({'tts': {'edge': {'rate': 10}}})
        self.assertEqual(self.reloads, [])

    async def test_learning_reads_only_diag_and_reports_bad_data(self):
        r = await self.client.get(SETTINGS + '/call-learning')
        self.assertEqual(r.status, 200)
        data = await r.json()
        self.assertEqual(set(data), {'ok', 'learning'})
        self.assertEqual(data['learning']['left'], 2)
        self.assertEqual(self.requests, [('GET', '/kiosk/internal/diag?scope=call-learning')])
        self.trial = None
        r = await self.client.get(SETTINGS + '/call-learning')
        self.assertEqual(r.status, 502)
        self.assertFalse((await r.json())['ok'])

    async def test_coalesced_refresh_and_quick_actions(self):
        responses = await asyncio.gather(*(self.client.get(SETTINGS) for _ in range(3)))
        for response in responses:
            self.assertFalse((await response.json())['device']['screen_on'])
        self.assertEqual(self.requests.count(('GET', '/kiosk/internal/diag')), 1)
        self.requests.clear()
        self.version = 2
        result = await self.save({'action': 'wake_screen'}, 'device')
        self.assertEqual(result['llm']['long_memory']['version'], 2)
        self.assertTrue(result['device']['screen_on'])
        self.assertTrue(result['study']['focus']['active'])
        self.assertEqual(result['voice']['asr']['recent'], ['test'])
        await self.save({'action': 'stop_desk_timer'}, 'device')
        for path in ('/kiosk/internal/diag', '/api/study'):
            self.assertNotIn(('GET', path), self.requests)
        self.assertIn(('POST', '/api/home/timer'), self.requests)
        await (await self.client.get(SETTINGS)).read()
        self.assertIn(('GET', '/kiosk/internal/diag'), self.requests)

    async def test_memory_fallback_prefers_device_then_latest_non_test(self):
        db = A.HUB_DIR / 'data' / 'chat.db'
        db.parent.mkdir(parents=True, exist_ok=True)
        with A.sqlite3.connect(db) as connection:
            connection.execute('CREATE TABLE device_memory(device, summary, version, source, updated)')
            connection.executemany('INSERT INTO device_memory VALUES(?, ?, ?, ?, ?)', [
                ('selftest-1', '', 1, '', 30), ('screen', '', 2, '', 10), ('desk', '', 3, '', 20)])
        connection.close()
        self.assertEqual(A._sqlite_read_memory(db, 'screen')['device'], 'screen')
        self.assertEqual(A._sqlite_read_memory(db, 'missing')['device'], 'desk')
        self.assertEqual(A._sqlite_read_memory(db)['device'], 'desk')

    async def test_hub_scoped_diag_and_dict_only_reload(self):
        # Import the real Hub HTTP handlers, substituting unavailable hardware/ML dependencies.
        mods = {name: MagicMock() for name in (
            'config.logger', 'core.admin', 'core.admin.status', 'core.agent',
            'core.agent.call_names', 'core.utils.modules_initialize')}
        mods['core.agent.call_names'].learner.status.return_value = self.trial
        with patch.dict(sys.modules, mods):
            hub = fixture.load(DEVICE / 'xiaozhi-hub/main/xiaozhi-server/core/admin/admin_handler.py', 'hub_admin')
            handler = hub.AdminHandler({})
            handler._blocking = AsyncMock(return_value={'tts_audio_send_delay': 20})
            handler._apply = AsyncMock()
            app = web.Application()
            app.router.add_get('/kiosk/internal/diag', handler.handle_kiosk_internal_diag)
            app.router.add_post('/kiosk/internal/reload', handler.handle_kiosk_internal_reload)
            A.HUB_API = await self.fake(app)
            r = await self.client.get(SETTINGS + '/call-learning')
            self.assertEqual((await r.json())['learning']['left'], 2)
            handler._blocking.assert_not_called()
            for sections in ([], ['tts_audio_send_delay']):
                self.assertEqual(await self.admin._notify_hub_reload(sections), '已保存并热生效')
            self.assertEqual(handler.config['tts_audio_send_delay'], 20)
            handler._apply.assert_not_called()


if __name__ == '__main__':
    unittest.main()
