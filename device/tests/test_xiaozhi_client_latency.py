"""Client turn boundaries, PTT requests and WebSocket ordering. No devices or model needed."""
from __future__ import annotations

import ast
import asyncio
import collections
import json
import logging
import time
import unittest
from collections import deque
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

ROOT = Path(__file__).resolve().parents[1] / 'xiaozhi-client' / 'thinksmart_client'
log = logging.getLogger('offline-client')
mcp = NS()
assistant = NS(label_of=lambda s: s)
WAKE_LISTEN, OUT_RATE = 8, 48000
ConnectionClosed = ConnectionError


def load_methods(file, name, methods=None):
    """Keep the installed class's actual entry points; omit native driver imports."""
    tree = ast.parse((ROOT / file).read_text())
    cls = next(x for x in tree.body if isinstance(x, ast.ClassDef) and x.name == name)
    if methods is not None:
        cls.body = [x for x in cls.body if getattr(x, 'name', '') in methods]
    env = dict(globals())
    exec(compile(ast.Module(body=[cls], type_ignores=[]), file, 'exec'), env)
    return env[name]


Client = load_methods('app.py', 'Client', {
    'stop_uploading', '_on_block', 'voice_wake', 'wake', 'in_turn', 'abort', 'start_listening',
    '_ptt_newer', 'ptt_start', 'ptt_stop', '_on_json', '_stale', '_queue_packet', '_queue_packets',
})
Hub = load_methods('hub.py', 'Hub')


def client(phase='idle'):
    c = Client()
    c.__dict__.update(
        state='listening' if phase == 'vad_end' else phase, uploading=phase == 'vad_end',
        vad_ended=phase == 'vad_end', awaiting_text=False, recognising=False, listen_mode=None,
        cfg={'follow_up_seconds': 3}, hub=NS(connected=True, send=AsyncMock(return_value=True)),
        keys=NS(mic_on=True), audio=NS(want_mic_level=False, player=NS(buffered=lambda: 0, trim=Mock())),
        _send_q=asyncio.Queue(maxsize=200), screen=NS(poke=Mock()), ring=None, preview=None,
        _ptt_latest=collections.OrderedDict(), _ptt_active=None, ptt_held=False,
        _listen_id=0, play=Mock(), _reply_gen=0, _user_gen=0, _wake_test_seq=0, _wake_test_until=0, _wake_cfg_seq=0,
        _verifying_wake=0, bot_msg=None, question=None, verifier=True, backlog=None, reply_samples=0,
        loop=asyncio.get_running_loop(), chime=Mock(), _intercom_active=lambda: False,
        mic_off_toast=lambda: not c.keys.mic_on, aborted_at=None, abort_pending=None,
        _kws_is_native=False, _kws_obj=None, events=NS(publish=Mock()),
        ensure_connected=AsyncMock(return_value=True), set_state=lambda s: setattr(c, 'state', s),
    )
    return c


class Wakes(unittest.IsolatedAsyncioTestCase):
    async def run_hit(self, c, check):
        c.kws = c._kws_obj = NS(feed=lambda _: 'keyword', recent=lambda: None)
        c._check_wake = check
        run = c.voice_wake
        completed = asyncio.Event()

        async def capture(*a, **kw):
            try:
                await run(*a, **kw)
            finally:
                completed.set()

        c.voice_wake = capture
        c._on_block(-1, -1)
        await asyncio.wait_for(completed.wait(), timeout=1)

    async def test_ten_following_frames_survive_each_phase_in_order(self):
        for phase in ('idle', 'thinking', 'speaking', 'vad_end'):
            with self.subTest(phase=phase):
                c = client(phase)

                async def verify(*_):
                    for i in range(10):
                        c._on_block(i, i)
                    return {'ok': True}

                await self.run_hit(c, verify)
                self.assertTrue(c.uploading)
                self.assertEqual(list(c.backlog), list(range(10)))
                self.assertEqual(c.hub.send.await_args.args[0]['state'], 'start')

    async def test_failed_check_or_cancel_never_restores_buffer(self):
        for cause in ('rejected', 'muted', 'intercom', 'cancelled'):
            with self.subTest(cause=cause):
                c = client('speaking')

                async def verify(*_):
                    c._on_block(1, 1)
                    if cause == 'muted':
                        c.keys.mic_on = False
                    if cause == 'intercom':
                        c._intercom_active = lambda: True
                    if cause == 'cancelled':
                        c._user_gen += 1
                    return {'ok': cause != 'rejected'}

                await self.run_hit(c, verify)
                self.assertIsNone(c.backlog)
                self.assertFalse(c.uploading)
                c.hub.send.assert_not_awaited()

    async def test_mute_while_aborting_never_restores_buffer(self):
        c = client('thinking')

        async def muted(msg):
            self.assertEqual(msg['type'], 'abort')
            c.keys.mic_on = False
            c.backlog = None
            return True

        c.hub.send = muted
        await self.run_hit(c, AsyncMock(return_value={'ok': True}))
        self.assertIsNone(c.backlog)
        self.assertFalse(c.uploading)


class InputFailure(unittest.IsolatedAsyncioTestCase):
    async def test_terminal_failure_ends_live_input_once_even_without_vad_end(self):
        for reason in ('voice_not_ready', 'audio_backlog', 'audio_gap', 'audio_processing'):
            for mode in ('manual', 'realtime'):
                with self.subTest(reason=reason, mode=mode):
                    c = client()
                    if mode == 'manual':
                        await c.ptt_start(1, 'abc')
                    else:
                        await c.start_listening('realtime')
                    c.deadline = 100
                    c.heard = True
                    ident = c.hub.send.await_args.args[0]['listen_id']
                    msg = {'type': 'vad', 'state': 'empty', 'reason': reason, 'listen_id': ident}
                    await c._on_json(msg)
                    await c._on_json(msg)
                    await c.ptt_stop(1, 'abc')
                    self.assertFalse(c.uploading or c.ptt_held or c.awaiting_text or c.listen_after_reply)
                    self.assertIsNone(c.deadline)
                    self.assertEqual(c.state, 'idle')
                    c.play.assert_called_once_with('miss')
                    self.assertIn('再说一次', c.events.publish.call_args.args[1]['text'])
                    self.assertEqual(c.hub.send.await_count, 1)

    async def test_failure_before_or_after_manual_stop_finishes(self):
        for during in (True, False):
            c = client()
            await c.ptt_start(1, 'abc')
            msg = {'type': 'vad', 'state': 'empty', 'reason': 'audio_processing', 'listen_id': c._listen_id}

            async def send(_):
                if during:
                    await c._on_json(msg)
                return True

            c.hub.send = send
            await c.ptt_stop(1, 'abc')
            if not during:
                self.assertTrue(c.awaiting_text)
                await c._on_json(msg)
            self.assertEqual(c.state, 'idle')
            self.assertFalse(c.awaiting_text or c.uploading)
            c.play.assert_called_once_with('miss')

    async def test_stale_failures_and_ordinary_empty_do_not_end_new_listen(self):
        c = client()
        c.hub.session_id = 'current'
        await c.start_listening('realtime')
        old = c._listen_id
        await c.start_listening('realtime')
        c.abort_pending = time.monotonic()
        empty = {'type': 'vad', 'state': 'empty', 'reason': 'audio_gap'}
        for extra in ({'listen_id': old}, {'session_id': 'old'}, {}, {'listen_id': True}):
            await c._on_json(dict(empty, **extra))
            self.assertTrue(c.uploading)
        c.abort_pending = None
        for reason in ('', 'other'):
            await c._on_json({'type': 'vad', 'state': 'end'})
            await c._on_json(dict(empty, reason=reason))
            self.assertTrue(c.uploading)
            self.assertFalse(c.recognising or c.vad_ended)
        c.play.assert_not_called()
        await c._on_json(empty)
        self.assertFalse(c.uploading)

    async def test_failure_during_new_wake_leaves_verification_buffer_intact(self):
        c = client('vad_end')
        c.uploading = False
        c._verifying_wake = 1
        c.backlog = deque([1, 2])
        await c._on_json({'type': 'vad', 'state': 'empty', 'reason': 'audio_gap'})
        self.assertEqual(list(c.backlog), [1, 2])
        self.assertFalse(c.uploading)
        c.play.assert_not_called()


class Press(unittest.IsolatedAsyncioTestCase):
    async def test_reloaded_page_and_stale_releases(self):
        c = client()
        for i in range(1, 4):
            await c.ptt_start(i, 'first')
            self.assertTrue(c.uploading)
            await c.ptt_stop(i, 'first')
            c.state = 'idle'
        await c.ptt_start(1, 'second')
        await c.ptt_stop(3, 'first')
        self.assertTrue(c.uploading)
        self.assertTrue(c.ptt_held)
        await c.ptt_stop(1, 'second')
        self.assertFalse(c.uploading)
        c.state = 'idle'
        await c.ptt_start(2, 'second')
        await c.ptt_stop(1, 'second')
        self.assertTrue(c.uploading)

    async def test_stop_before_start_and_duplicate_start(self):
        c = client()
        await c.ptt_stop(1, 'one')
        await c.ptt_start(1, 'one')
        self.assertFalse(c.ptt_held)
        await c.ptt_start(2, 'one')
        await c.ptt_start(2, 'one')
        self.assertEqual(c.hub.send.await_count, 1)
        for i in range(64):
            await c.ptt_stop(1, str(i))
        self.assertLessEqual(len(c._ptt_latest), 32)

    async def test_release_during_start_does_not_open_mic(self):
        c = client()
        frames = []

        async def send(msg):
            frames.append(msg['state'])
            if msg['state'] == 'start':
                await c.ptt_stop(1, 'page')
            return True

        c.hub.send = send
        await c.ptt_start(1, 'page')
        self.assertFalse(c.uploading or c.ptt_held)
        self.assertEqual(frames, ['start', 'stop'])

    async def test_release_while_start_suspended_does_not_stop_successor(self):
        for replace in (False, True):
            with self.subTest(replace=replace):
                c = client()
                entered, resume = asyncio.Event(), asyncio.Event()
                frames = []

                async def send(msg):
                    frames.append(msg['state'])
                    if len(frames) == 1:
                        entered.set()
                        await resume.wait()
                    return True

                c.hub.send = send
                first = asyncio.create_task(c.ptt_start(1, 'first'))
                await asyncio.wait_for(entered.wait(), 1)
                await c.ptt_stop(1, 'first')
                self.assertFalse(c.uploading or c.ptt_held)
                if replace:
                    await c.ptt_start(1, 'second')
                    self.assertTrue(c.uploading)
                resume.set()
                await asyncio.wait_for(first, 1)
                self.assertEqual(c.uploading, replace)
                self.assertEqual(c.ptt_held, replace)
                self.assertEqual(frames, ['start', 'start'] if replace else ['start', 'stop'])

    async def test_late_stop_completion_keeps_new_session(self):
        c = client()
        await c.ptt_start(1, 'one')

        async def send(msg):
            if msg['state'] == 'stop':
                await c.ptt_start(1, 'two')
            return True

        c.hub.send = send
        await c.ptt_stop(1, 'one')
        self.assertTrue(c.uploading)
        self.assertEqual(c.state, 'listening')


class Socket:
    def __init__(self):
        self.inbox = asyncio.Queue()
        self.sent = []

    def __aiter__(self):
        return self

    async def __anext__(self):
        packet = await self.inbox.get()
        if packet is None:
            raise StopAsyncIteration
        return packet

    def enqueue(self, item):
        self.inbox.put_nowait(json.dumps(item) if isinstance(item, dict) else item)

    def tool(self, number):
        self.enqueue({'type': 'mcp', 'payload': {'id': number, 'method': 'tools/call',
                                                 'params': {'name': 'self.music.play'}}})

    async def send(self, data):
        self.sent.append(json.loads(data))

    async def close(self):
        pass


class PttWeb(unittest.IsolatedAsyncioTestCase):
    async def test_json_route_preserves_owner_and_rejects_invalid_sequence(self):
        from aiohttp import web
        c = client()
        raw = ast.parse((ROOT / 'web.py').read_text())
        defs = [node for node in ast.walk(raw) if getattr(node, 'name', '') in
                {'_reject_json_const', '_json_dict', 'ptt_action'} and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
        env = dict(globals(), client=c, web=web)
        exec(compile(ast.Module(body=defs, type_ignores=[]), 'web.py', 'exec'), env)
        start, stop = [env['ptt_action'](fn) for fn in (c.ptt_start, c.ptt_stop)]

        async def submit(handler, payload):
            req = NS(body_exists=True, text=AsyncMock(return_value=json.dumps(payload)))
            result = await handler(req)
            await asyncio.sleep(0)
            return result.status

        press = {'page': 'abc', 'seq': 2}
        self.assertEqual(await submit(start, press), 200)
        self.assertTrue(c.uploading)
        self.assertEqual(await submit(stop, {'page': 'xyz', 'seq': 2}), 200)
        self.assertEqual(await submit(stop, {'page': 'abc', 'seq': True}), 400)
        self.assertTrue(c.uploading)
        self.assertEqual(await submit(stop, press), 200)
        self.assertFalse(c.uploading)


class ToolScheduling(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.begin, self.release = asyncio.Event(), asyncio.Event()
        self.audio, self.calls = [], []
        self.c = client()
        self.h = self.c.hub = Hub('unused', '', '', '', self.c._on_json, self.audio.append, AsyncMock())
        self.ws = self.h.ws = Socket()
        self.reader = asyncio.create_task(self.h._read(self.ws))

        async def tool(req, client=None):
            self.calls.append(req['id'])
            self.begin.set()
            await self.release.wait()
            return {'id': req['id'], 'result': {}}

        mcp.handle = tool
        self.ws.tool(1)
        await asyncio.wait_for(self.begin.wait(), timeout=1)

    async def asyncTearDown(self):
        self.release.set()
        self.ws.enqueue(None)
        await asyncio.wait_for(self.reader, 1)
        if self.h._tool_worker:
            await asyncio.wait_for(self.h._tool_worker, 1)

    async def test_audio_and_abort_ack_continue_while_tool_waits(self):
        self.ws.tool(2)
        self.c.abort_pending = time.monotonic()
        self.ws.enqueue(b'frame')
        self.ws.enqueue({'type': 'tts', 'state': 'stop', 'interrupted': True})
        await asyncio.sleep(0)
        self.assertEqual(self.audio, [b'frame'])
        self.assertIsNone(self.c.abort_pending)
        self.assertEqual(self.calls, [1])
        self.release.set()
        await asyncio.wait_for(self.h._tool_worker, 1)
        self.assertEqual(self.calls, [1, 2])
        self.assertEqual([m['payload']['id'] for m in self.ws.sent], [1, 2])

    async def test_reconnect_drops_queued_calls_and_old_results(self):
        self.ws.tool(2)
        self.ws.enqueue(None)
        await self.reader
        new = self.h.ws = Socket()
        self.release.set()
        await asyncio.wait_for(self.h._tool_worker, 1)
        self.assertEqual(self.calls, [1])
        self.assertEqual(new.sent, [])
        self.c.events.publish.assert_not_called()

    async def test_full_queue_rejects_once_without_replaying(self):
        for i in range(2, 11):
            self.ws.tool(i)
        await asyncio.sleep(0)
        self.assertEqual(len(self.h._tool_calls), 8)
        self.assertEqual(self.ws.sent[0]['payload']['id'], 10)
        self.assertIn('error', self.ws.sent[0]['payload'])
        self.release.set()
        await asyncio.wait_for(self.h._tool_worker, 1)
        self.assertEqual(self.calls, list(range(1, 10)))


if __name__ == '__main__':
    unittest.main()
