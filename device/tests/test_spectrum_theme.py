"""光谱。用本地双声道音频和回环 HTTP 测试，不启动播放器、声卡或麦克风。"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import tempfile
from pathlib import Path
import sys
import time
import unittest
from unittest import mock
from unittest.mock import patch

DEV = Path(__file__).resolve().parents[1]
REPO = (DEV / 'qqmusic/thinksmart-qqmusic.py').is_file()
BIN = DEV / 'system/bin' if REPO else Path('/usr/local/bin')
HOME = DEV / 'home/web' if REPO else Path('/usr/local/share/thinksmart-home')
ADMIN = DEV / 'admin/web' if REPO else Path('/usr/local/share/thinksmart-admin')
sys.path.insert(0, str(BIN))
if Path('/opt/thinksmart-addons/vendor').is_dir():
    sys.path.insert(0, '/opt/thinksmart-addons/vendor')
import thinksmart_themes as themes

try:
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer
except ImportError:
    web = None

try:
    import numpy as np
except ImportError:
    np = None


def load_service(name):
    file = (DEV / name if REPO else BIN) / f'thinksmart-{name}.py'
    spec = importlib.util.spec_from_file_location(f'spectrum_test_{name}', file)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def load_music():
    path = (DEV / 'qqmusic' if REPO else BIN) / 'thinksmart-qqmusic.py'
    spec = importlib.util.spec_from_file_location('spectrum_test_music', path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def tone(hz, gain=.2):
    a = gain * np.sin(np.arange(960) * (2 * np.pi * hz / 48000))
    return np.column_stack((a, -a)).astype('<f4').tobytes()


class Store(unittest.TestCase):
    def test_apps_follow_plugins_and_unknown_theme_falls_back(self):
        cfg = {'active_theme': 'removed', 'themes': {'removed': {'dock_order': []}}}
        self.assertEqual(themes.active_home_theme_payload(cfg)['active'], 'classic')
        self.assertIsNotNone(themes.apply_theme_update(cfg, {'active_theme': 'removed'})[1])
        store = themes.build_admin_themes_response(cfg, {'weather': False, 'qqmusic': False})
        card = next(t for t in store['themes'] if t['id'] == 'spectrum')
        self.assertEqual(card['app_extras'], ['calendar'])
        self.assertNotIn('music', [s['id'] for s in card['dock_slots'] if s['visible']])

    def test_catalog_and_roundtrip(self):
        self.assertEqual(themes.list_theme_ids()[:4], ('classic', 'gallery', 'buddy', 'spectrum'))
        cfg = {'active_theme': 'buddy', 'themes': {'gallery': {'backdrop': 'weather'}}}
        order = themes.default_dock_order('spectrum')[::-1]
        for args in [{'theme_id': 'spectrum', 'dock_order': order, 'dock_hidden': ['music']},
                     {'active_theme': 'spectrum'}]:
            cfg, err, _ = themes.apply_theme_update(cfg, args)
            self.assertFalse(err)
        self.assertEqual(themes.active_home_theme_payload(cfg),
                         {'active': 'spectrum', 'dock_order': order, 'dock_hidden': ['music']})
        self.assertEqual(cfg['themes']['gallery']['backdrop'], 'weather')


@unittest.skipIf(web is None, 'needs aiohttp')
class SpectrumIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_admin_switch_home_refresh_and_music(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = root / 'config.json'
            cfg.write_text(json.dumps({'city': '杭州', 'active_theme': 'gallery'}))
            env = {'HOME_SHARE': str(HOME), 'STATE_DIRECTORY': td, 'ADMIN_UI_DIR': str(ADMIN),
                   'ADMIN_STATE': str(root / 'admin'), 'ADMIN_HOME_STATE': td,
                   'ADMIN_MIHOMO_CFG': str(root / 'none.yaml'), 'STUDY_STATE_DIR': str(root / 'study')}
            with mock.patch.dict(os.environ, env):
                admin, home = load_service('admin'), load_service('home')
                await self.exercise(root, cfg, admin, home)

    async def exercise(self, root, cfg, admin, home):
        calls = []
        track = {'title': '光谱测试', 'artist': '本地曲库', 'mid': 'demo'}
        status = {'playing': True, 'track': track, 'elapsed': 17, 'duration': 180}

        async def player(req):
            if req.method == 'GET':
                return web.json_response(status if req.path.endswith('/status') else {})
            data = await req.json()
            calls.append((req.path, data))
            if 'sec' in data:
                status['elapsed'] = data['sec']
            return web.json_response({'ok': True, 'elapsed': status['elapsed']})

        service = web.Application()
        service.router.add_route('*', '/{path:.*}', player)
        admin_headers = {'X-TS-Peer': '127.0.0.1', 'X-TS-Admin': '1'}
        headers = {'Host': '127.0.0.1:8095'}
        async with TestClient(TestServer(service)) as upstream:
            api = f'http://127.0.0.1:{upstream.port}'
            home.MUSIC, home.STUDY, home.CLIENT_API = api + '/api/music', api, api
            h = home.make_app(home.Inbox(root / 'messages.json'))
            a = admin.make_app(admin.Admin())
            async with TestClient(TestServer(a)) as store, TestClient(TestServer(h)) as screen:
                url = '/admin/api/themes'
                before = await (await store.get(url, headers=admin_headers)).json()
                self.assertEqual(before['active_theme'], 'gallery')
                item = next(t for t in before['themes'] if t['id'] == 'spectrum')
                self.assertEqual((item['name'], item['preview_style']), ('光谱', 'spectrum'))
                order = list(reversed(item['dock_order']))
                for patch in [{'theme_id': 'spectrum', 'dock_order': order, 'dock_hidden': ['music']},
                              {'active_theme': 'spectrum'}]:
                    r = await store.post(url, headers=admin_headers, json=patch)
                    self.assertEqual(r.status, 200, await r.text())
                self.assertEqual(json.loads(cfg.read_text())['city'], '杭州')
                for asset in ('spectrum.js', 'spectrum.css'):
                    res = await screen.get('/' + asset, headers=headers)
                    self.assertEqual(res.status, 200, asset)
                    self.assertEqual(await res.read(), (HOME / asset).read_bytes())
                self.assertEqual((await screen.get('/spectrum-test.webp', headers=headers)).status, 404)
                shot = await store.get('/admin/theme-spectrum-port-dark.webp', headers=admin_headers)
                self.assertEqual(shot.status, 200)
                self.assertEqual(shot.content_type, 'image/webp')
                state = await (await screen.get('/api/home/state', headers=headers)).json()
                self.assertEqual(state['home_theme'], {'active': 'spectrum', 'dock_order': order, 'dock_hidden': ['music']})
                self.assertEqual(state['music']['track']['title'], track['title'])
                self.assertEqual(calls, [], '打开主题不能触发任何音频动作')
                for action in ('pause', 'resume', 'next', 'prev', 'seek'):
                    body = {'action': action}
                    if action == 'seek':
                        body['sec'] = 45.5
                    r = await screen.post('/api/home/music', headers=headers, json=body)
                    self.assertTrue((await r.json())['ok'])
                self.assertEqual(calls, [('/api/music/control', {'action': a}) for a in
                                         ('pause', 'resume', 'next', 'prev')] + [('/api/music/seek', {'sec': 45.5})])
                refreshed = await (await screen.get('/api/home/state', headers=headers)).json()
                self.assertEqual(refreshed['music']['elapsed'], 45.5)


@unittest.skipIf(np is None or web is None, 'numpy and aiohttp are required for the music service')
class Meter(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.music = load_music()

    def test_stereo_bands_generation_and_expiry(self):
        for band, hz in enumerate([83, 1000, 6500]):
            meter = self.music._OutputSpectrum()
            pcm = bytearray(tone(hz))
            meter.publish(1, pcm)
            self.assertFalse(meter.frames)
            meter.listeners = 1
            meter.publish(1, pcm)
            pcm[:] = bytes(len(pcm))
            ts = meter.frames[-1][1]
            levels = meter.read(np, 1, ts)
            self.assertGreater(levels[band], .9)
            self.assertEqual(max(levels[:3]), levels[band])
            self.assertEqual(meter.read(np, 2, ts), (0, 0, 0, 0))
            self.assertEqual(meter.read(np, 1, ts + .25), (0, 0, 0, 0))

    def test_late_first_read_silent_gap_and_recovery(self):
        meter = self.music._OutputSpectrum()
        meter.listeners = 1
        zero = (0, 0, 0, 0)
        with patch.object(self.music.time, 'monotonic', return_value=1) as now:
            meter.publish(1, tone(90))
            self.assertEqual(meter.read(np, 1, 1.13), zero)
            for i, data in enumerate([b'', b'bad', tone(90), bytes(7680), tone(90)]):
                now.return_value = 2 + i * .02
                meter.frames.clear()
                meter.publish(1, data)
                level = meter.read(np, 1, now.return_value)
                if i == 2:
                    self.assertGreater(level[3], .25)
                elif i == 4:
                    self.assertGreater(level[0], .8)
                    self.assertEqual(level[3], 0)
                else:
                    self.assertEqual(level, zero)
            self.assertEqual(meter.read(np, 1, 2.25), zero)

    def test_silence_sustain_and_two_tempos(self):
        # 50 blocks/s. 80 then 150 bpm against a sustained mid-frequency background.
        meter = self.music._OutputSpectrum()
        meter.listeners = 1
        hits = [20, 58, 95, 133, 170, 190, 210, 230]
        found = []
        with patch.object(self.music.time, 'monotonic', return_value=0) as now:
            for k in range(260):
                now.return_value = k * .02
                gain = .3 if any(0 <= k - h < 4 for h in hits) else .0
                mix = np.frombuffer(tone(100, gain), '<f4') + np.frombuffer(tone(900, .028), '<f4')
                meter.publish(0, mix.tobytes())
                if k % 2:
                    frame = meter.read(np, 0, k * .02)
                    if k > 10 and frame[3] > .25:
                        found.append(k)
            self.assertEqual(len(found), len(hits))
            self.assertTrue(all(0 <= a - b <= 3 for a, b in zip(found, hits)))
            for i in range(3):
                meter.publish(0, bytes(7680))
            self.assertEqual(meter.read(np, 0, now.return_value), (0, 0, 0, 0))

    async def test_live_event_stream(self):
        app = self.music.make_app()
        app.on_startup.clear()  # keep external services, login and audio watchers offline
        meter = self.music._output_spectrum
        async with TestClient(TestServer(app, host='127.0.0.1')) as client:
            origin = 'http://127.0.0.1:8095'
            resp = await client.get('/api/music/spectrum', headers={'Origin': origin})
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers['Access-Control-Allow-Origin'], origin)
            self.assertEqual(resp.content_type, 'text/event-stream')
            self.assertEqual(meter.listeners, 1)
            for _ in range(3):
                meter.publish(self.music.engine._gen, tone(90))
            for _ in range(12):
                line = await asyncio.wait_for(resp.content.readline(), .5)
                if line.startswith(b'data:'):
                    values = json.loads(line[5:])
                    self.assertEqual(len(values), 4)
                    if values[0]:
                        break
            self.assertGreater(values[0], .8)
            # No new samples. The next event should be silence, never a second kick.
            for _ in range(4):
                line = await asyncio.wait_for(resp.content.readline(), .5)
                if line.startswith(b'data:'):
                    break
            self.assertEqual(json.loads(line[5:]), [0, 0, 0, 0])
            resp.close()
            for _ in range(25):
                if not meter.listeners:
                    break
                await asyncio.sleep(.02)
            self.assertFalse(meter.listeners)
            self.assertFalse(meter.frames)

