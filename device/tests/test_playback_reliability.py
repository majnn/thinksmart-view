"""Offline service regressions. No loopback server, device, real audio or music API."""
import __future__
import ast
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import time
from types import ModuleType, SimpleNamespace
import unittest
from unittest import mock

from aiohttp import web

DEVICE = Path(__file__).resolve().parents[1]


def load(relative):
    path = DEVICE / relative
    tree = ast.parse(path.read_text(encoding='utf-8'))
    # Don't initialize the music singleton, run __main__, or import hardware modules.
    tree.body = [n for n in tree.body if not (
        isinstance(n, ast.Assign) and any(getattr(t, 'id', '') == 'engine' for t in n.targets)
        or isinstance(n, ast.If) and getattr(getattr(n.test, 'left', None), 'id', '') == '__name__'
        or isinstance(n, ast.ImportFrom) and n.level
    )]
    module = ModuleType(path.stem)
    module.__file__ = str(path)
    exec(compile(tree, str(path), 'exec', flags=__future__.annotations.compiler_flag), vars(module))
    return module


Q = load('qqmusic/thinksmart-qqmusic.py')


async def request(app, path, body=None, query=None):
    method = 'GET' if body is None else 'POST'
    route = next(r for r in app.router.routes() if r.resource.canonical == path and r.method == method)
    data = mock.AsyncMock(return_value=json.dumps(body).encode())
    return await route.handler(SimpleNamespace(app=app, method=method, headers={}, query=query or {},
                                               read=data, content=SimpleNamespace(read=data)))


class Playback(unittest.TestCase):
    def setUp(self):
        e = self.engine = object.__new__(Q.QQMusicEngine)
        e._gen = e._starting_gen = 1
        e._lock, e._aec_lock = threading.Lock(), threading.Lock()
        e.paused = e.ducked = False
        e.playing = e.just_started = True
        e.aec_clients = {}
        e.elapsed_base = 2.0
        e.play_started_mono = 0.0
        e._sleep_gain_locked = lambda: 1
        e._advance_on_eof = mock.Mock()
        e.save_session = mock.Mock()
        e.queue, e.index = [{'is_local': True, 'url': '/mock/audio'}], 0
        self.pcm = b'a' * 7680 + b'b' * 7680
        self.decoder = mock.Mock(stdout=io.BytesIO(self.pcm), stdin=None, stderr=None)

    def decode(self, *outputs, on_retry=None):
        e = self.engine
        with mock.patch.object(Q, '_is_allowed_local_audio', return_value=True), \
                mock.patch.object(Q, '_build_audio_filter', return_value='anull'), \
                mock.patch.object(Q.subprocess, 'Popen', side_effect=[self.decoder, *outputs]) as start, \
                mock.patch.object(Q.time, 'sleep', side_effect=on_retry):
            e._decode_worker(1, e.queue[0], 2.0)
        self.assertIsNone(e._proc)
        self.assertIsNone(e._pacat)
        return start.call_count

    def test_missing_output_pauses_without_skipping(self):
        e = self.engine
        self.assertEqual(self.decode(*[FileNotFoundError()] * 3), 4)
        self.assertTrue(e.paused)
        self.assertEqual((e.elapsed_base, e.play_started_mono), (2, 0))
        e._advance_on_eof.assert_not_called()
        e.save_session.assert_called_once()

    def test_broken_pipe_retries_identical_pcm_once(self):
        received = []
        broken, healthy = mock.Mock(), mock.Mock()
        broken.stdin.write.return_value = 7680
        broken.stdin.flush.side_effect = BrokenPipeError()
        healthy.stdin.write.side_effect = lambda buf: received.append(bytes(buf)) or len(buf)
        self.assertEqual(self.decode(broken, healthy), 3)
        self.assertEqual(b''.join(received), self.pcm)
        self.assertAlmostEqual(self.engine.elapsed_base, 2.04)
        self.engine._advance_on_eof.assert_called_once_with(1, force_next=False)

    def test_partial_final_frame_counts_only_decoded_samples(self):
        self.decoder.stdout = io.BytesIO(b'x' * 3840)
        sock = mock.Mock()
        self.engine.aec_clients[sock] = 1
        self.decode()
        self.assertAlmostEqual(self.engine.elapsed_base, 2.01)
        self.assertEqual(bytes(sock.sendall.call_args.args[0]), b'x' * 3840 + bytes(3840))

    def test_aec_can_recover_during_retry(self):
        received = []
        sock = mock.Mock()
        sock.sendall.side_effect = lambda buf: received.append(bytes(buf))
        self.assertEqual(self.decode(OSError(), on_retry=lambda _: self.engine.aec_clients.update({sock: 1})), 2)
        self.assertEqual(b''.join(received), self.pcm)
        self.assertAlmostEqual(self.engine.elapsed_base, 2.04)

    def test_partial_write_does_not_count_and_generation_change_aborts_retry(self):
        short = mock.Mock()
        short.stdin.write.return_value = 100
        self.assertEqual(self.decode(short, on_retry=lambda _: setattr(self.engine, '_gen', 2)), 2)
        self.assertEqual(self.engine.elapsed_base, 2)
        self.assertFalse(self.engine.paused)
        self.engine._advance_on_eof.assert_not_called()


class MusicApi(unittest.IsolatedAsyncioTestCase):
    async def test_fm_first_batch_and_transport_error(self):
        app = Q.make_app()
        body = {'id': 'ncm:fm', 'first_batch': True}
        responses = [{'data': [{'id': 1}, {'id': 1}, {'id': 2}]}, {'_error': 'timeout'}, {'code': 301}]
        with mock.patch.object(Q, 'load_config', return_value={'netease_cookie': 'mock'}), \
                mock.patch.object(Q, '_netease_api', side_effect=responses) as api:
            res = await request(app, '/api/music/playlist/tracks', body)
            self.assertEqual([x['mid'] for x in json.loads(res.body)['tracks']], ['ncm:1', 'ncm:2'])
            self.assertEqual(api.call_count, 1)
            self.assertEqual((await request(app, '/api/music/playlist/tracks', body)).status, 502)
            expired = await request(app, '/api/music/playlist/tracks', body)
            self.assertEqual(json.loads(expired.body)['tracks'], [])

    async def test_legacy_fm_shares_one_budget(self):
        with mock.patch.object(Q, 'load_config', return_value={'netease_cookie': 'mock'}), \
                mock.patch.object(Q, 'time', monotonic=mock.Mock(side_effect=[0, 0, 4, 7])), \
                mock.patch.object(Q, '_netease_api', side_effect=[{'data': [{'id': 1}]}, {'data': [{'id': 2}]}]) as api:
            self.assertEqual(len(Q.netease_playlist_tracks('ncm:fm')), 2)
            self.assertEqual([c.kwargs['timeout'] for c in api.call_args_list], [6, 2])

    async def test_manual_refresh_ignores_unchanged_root_and_updates_cache(self):
        app = Q.make_app()
        scan = mock.Mock(side_effect=[[{'title': 'old'}], [{'title': 'new'}]])
        with mock.patch.object(Q, 'netease_user_playlists', return_value=[]), \
                mock.patch.object(Q, 'qq_user_playlists', return_value=[]) as qq, \
                mock.patch.object(Q, '_LOCAL_ALL_CACHE', {'sig': None, 'val': None}), \
                mock.patch.object(Q, 'local_lib_sig', return_value='root'), \
                mock.patch.object(Q, 'usb_mount_sig', return_value='usb'), \
                mock.patch.object(Q, 'search_local', scan), mock.patch.object(Q, '_ORIG_SEARCH_LOCAL', scan):
            for force, title in [(False, 'old'), (False, 'old'), (True, 'new'), (False, 'new')]:
                res = await request(app, '/api/music/playlists', query={'refresh': '1'} if force else {})
                self.assertEqual(json.loads(res.body)['usb_tracks'][0]['title'], title)
            self.assertEqual(scan.call_count, 2)
            qq.assert_any_call(force=True)


class ServiceRoutes(unittest.IsolatedAsyncioTestCase):
    async def test_voice_routes_and_cancel_use_client_not_study(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, STATE_DIRECTORY=tmp, HOME_CLIENT_URL='http://127.0.0.1:18090/'):
            h = load('home/thinksmart-home.py')
            inbox = h.Inbox(Path(tmp) / 'messages.json')
            app = h.make_app(inbox)
            app[h.SESSION] = SimpleNamespace(closed=False)
            with mock.patch.object(h, '_media_busy', return_value=False), \
                    mock.patch.object(h.SpeakerClipPlayer, 'play_timer_chime'), \
                    mock.patch.object(h, 'send_preview', None), \
                    mock.patch.object(h, '_get_json', return_value={}), \
                    mock.patch.object(h, '_post_json', return_value=(200, {})) as post:
                item = inbox.add('test', 'phone')
                await request(app, '/api/home/inbox/ack', {'id': item['id']})
                with mock.patch.object(inbox, 'fire_due', return_value=[{'due': time.time(), 'text': 'test'}]):
                    await app[h.FIRE_REMINDERS]()
                timer = app[h.DESK_TIMER]
                timer.phase = 'done'
                await timer._on_alarm('test', 60)
                await request(app, '/api/home/timer', {'action': 'stop'})
                self.assertEqual(post.await_count, 4)
                for call in post.await_args_list:
                    self.assertEqual(call.args[1], 'http://127.0.0.1:18090/api/voice/say')
                    self.assertEqual(call.args[4], {'X-TS-Internal': '1'})
                self.assertEqual(post.await_args_list[-2].args[2]['tag'], 'timer_alarm')
                self.assertEqual(post.await_args_list[-1].args[2], {'cancel_tag': 'timer_alarm'})

    async def test_absent_study_cache_expires_and_recovers(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
                os.environ, STATE_DIRECTORY=tmp, STUDY_STATE_DIR=tmp, HOME_V4L2_DIR=tmp,
                TUTOR_OPEN_SIGNAL=str(Path(tmp) / 'unused')):
            h = load('home/thinksmart-home.py')
            app = h.make_app(h.Inbox(Path(tmp) / 'messages.json'))
            app[h.SESSION] = SimpleNamespace(closed=False)
            probes = []

            async def get(_session, url, *args, **kwargs):
                if url.endswith('/api/study'):
                    probes.append(url)
                    return None if len(probes) == 1 else {'enabled': True}
                return {}

            with mock.patch.object(h, '_get_json', get), mock.patch.object(h, 'time', wraps=time) as clock:
                for now, available, calls in [(1, False, 1), (3, False, 1), (17, True, 2)]:
                    clock.monotonic.return_value = now
                    res = await request(app, '/api/home/state')
                    self.assertEqual(json.loads(res.body)['study']['available'], available)
                    self.assertEqual(len(probes), calls)

    async def test_nas_absence_not_confused_with_transient_failure(self):
        settings = load('xiaozhi-client/thinksmart_client/settings_api.py')
        for status, probe, expected in [({'nas_supported': False}, None, False),
                                        ({'volume': 1}, 404, False), ({'volume': 1}, 503, None),
                                        ({'subsonic': {'enabled': True}}, 404, None)]:
            app = web.Application()
            session = mock.Mock()

            def get(url, **kwargs):
                is_probe = url.endswith('/subsonic/config')
                r = SimpleNamespace(status=probe if is_probe else 200, headers={},
                                    json=mock.AsyncMock(return_value=status if '/status?' in url else {}))
                ctx = mock.MagicMock()
                ctx.__aenter__.return_value = r
                return ctx

            session.get.side_effect = get
            app['_ts_get_http_session'] = lambda: session
            settings.register(app, mock.Mock(), lambda *_: True)
            res = await request(app, '/api/settings', query={'part': 'music'})
            self.assertIs(json.loads(res.body)['music']['nas_supported'], expected)
            self.assertEqual(session.get.call_count, 2 if probe is None else 3)


if __name__ == '__main__':
    unittest.main()
