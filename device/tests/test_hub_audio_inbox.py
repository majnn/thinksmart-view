"""Offline WebSocket → listen → ordered ASR tests. No microphone, models or network."""
from __future__ import annotations

import ast
import asyncio
import json
import queue
import runpy
import threading
import time
import unittest
from collections import deque
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import numpy as np


CORE = Path(__file__).resolve().parents[1] / "xiaozhi-hub/main/xiaozhi-server/core"
AudioInbox = runpy.run_path(str(CORE / "utils/audio_inbox.py"))["AudioInbox"]
InterfaceType = runpy.run_path(str(CORE / "providers/asr/dto/dto.py"))["InterfaceType"]
LOG = Mock()
LOG.bind.return_value = LOG
# Ordinary audio regressions run with the optional Mac feature disabled.
speaker_profile = NS(offer=lambda *_: None, take=lambda *_: None, clear=lambda *_: None)


def methods(path, names, **deps):
    """Skip Hub startup and device imports, execute the production methods unmodified."""
    path = CORE / path
    tree = ast.parse(path.read_text(encoding="utf-8"))
    body = [node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name in names.split()]
    assert len(body) == len(names.split()), names
    env = dict(globals(), TAG="test", logger=LOG, **deps)
    exec(compile(ast.Module(body=body, type_ignores=[]), str(path), "exec"), env)
    return {name: env[name] for name in names.split()}


class Vad:
    locals().update(methods("providers/vad/silero.py", "_init_connection_state is_vad",
                            _HAS_REAL_NP=True, _VAD_INV_32768=np.float32(1 / 32768),
                            _DEFAULT_SR_TENSOR=np.array(16000, dtype=np.int64)))
    vad_threshold = .5
    vad_threshold_low = .2
    frame_window_threshold = 3
    silence_threshold_ms = 650

    def __init__(self):
        self.session = self

    def run(self, outputs, inputs):
        # Synthetic model: nonzero samples are speech.
        return np.array(float(inputs["input"][0, -1] != 0)), inputs["state"]


handleAudioMessage = methods("handle/receiveAudioHandle.py", "handleAudioMessage",
                             no_voice_close_connect=AsyncMock())["handleAudioMessage"]
asr = methods("providers/asr/base.py", "send_vad_event finish_listen _handle_batch "
              "asr_text_priority_thread open_audio_channels receive_audio _trim_audio_inplace "
              "_maybe_decode_segment handle_voice_stop",
              ASR_PREROLL_BYTES=19200, ASR_TAIL_BYTES=9600,
              turn_gen=NS(current=lambda c: 0), correct_and_record=Mock())
send_vad_event = asr["send_vad_event"]
finish_listen = asr["finish_listen"]


class Recognizer:
    locals().update(asr)
    interface_type = InterfaceType.NON_STREAM

    def __init__(self):
        self.done = asyncio.Event()
        self.results = []

    async def handle_voice_stop(self, conn, frames, **kw):
        self.results.append(b"".join(frames))
        self.done.set()


listen = methods("handle/textHandler/listenMessageHandler.py", "handle")["handle"]
hello = methods("handle/helloHandle.py", "handleHelloMessage")["handleHelloMessage"]
process = methods("handle/textMessageProcessor.py", "process_message")["process_message"]
abort = methods("handle/abortHandle.py", "_drop_pending_audio")["_drop_pending_audio"]


async def handleTextMessage(conn, message):
    registry = NS(get_handler=lambda kind: NS(
        handle=hello if kind == "hello" else lambda c, req: listen(None, c, req)))
    await process(NS(registry=registry), conn, message)


class Connection:
    locals().update(methods("connection.py", "_background_initialize _route_message "
                            "_process_mqtt_audio_message reset_audio_states"))

    def __init__(self):
        self.logger = LOG
        self.executor = Mock()
        self._initialize_components = Mock()
        self.loop = asyncio.get_running_loop()
        self.bind_completed_event = asyncio.Event()
        self.stop_event = threading.Event()
        self.client_audio_buffer = bytearray()
        self.client_voice_window = deque(maxlen=5)
        self.asr_audio = []
        self.asr_audio_queue = queue.Queue(maxsize=AudioInbox.LIVE_FRAMES + 1)
        self.client_aec = self.conn_from_mqtt_gateway = False
        self.vad = self.asr = None
        self.client_listen_mode = "auto"
        self.websocket = NS(send=AsyncMock())
        self.session_id = "s"
        self.welcome_msg = {"type": "hello"}
        self._decode_opus_packet = lambda packet: packet
        self.reset_audio_states()

    async def ctrl(self, state, mode="manual", **fields):
        await self._route_message(json.dumps({"type": "listen", "state": state, "mode": mode, **fields}))

    def batch(self):
        return [self.asr_audio_queue.get_nowait() for _ in range(self.asr_audio_queue.qsize())]

    def events(self):
        return [json.loads(args.args[0]) for args in self.websocket.send.await_args_list]


VOICE = b"\x01\x00" * 512
QUIET = bytes(1024)


class VoiceInboxTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        c = self.c = Connection()
        await c._background_initialize()
        await c._route_message(json.dumps({"type": "hello", "features": {"vad_end": True},
                                           "audio_params": {"format": "opus"}}))
        self.assertEqual(c.events()[0]["type"], "hello")
        self.r = Recognizer()

    async def asyncTearDown(self):
        c = self.c
        c.stop_event.set()
        c.audio_inbox.reset(c)
        if hasattr(c, "asr_priority_thread"):
            c.asr_audio_queue.put_nowait((-1, None))
            await asyncio.to_thread(c.asr_priority_thread.join, 2)
            self.assertFalse(c.asr_priority_thread.is_alive())

    def ready(self):
        self.c.vad, self.c.asr = Vad(), self.r
        self.c.audio_inbox.opened(self.c)

    async def test_real_consumer_and_stop_across_ready(self):
        c = self.c
        await c.ctrl("start")
        frames = [bytes([n]) * 640 for n in range(1, 18)]
        for frame in frames[:10]:
            await c._route_message(frame)
        c.asr, c.vad = self.r, Vad()
        await self.r.open_audio_channels(c)
        for frame in frames[10:]:
            await c._route_message(frame)
        await c.ctrl("stop")
        await c._route_message(QUIET)
        await asyncio.wait_for(self.r.done.wait(), 2)
        self.assertEqual(self.r.results, [b"".join(frames)])
        self.assertTrue(c.audio_inbox.stopped)

    async def test_stop_before_ready_stream_and_mqtt(self):
        c = self.c
        c.conn_from_mqtt_gateway = True
        c.audio_format = "pcm"
        self.r.interface_type = InterfaceType.STREAM
        self.r._send_stop_request = AsyncMock()
        await c.ctrl("start")
        await c._route_message(bytes(16) + VOICE + b"x")
        await c.ctrl("stop")
        await c.ctrl("stop")
        self.ready()
        await self.r._handle_batch(c, c.batch())
        self.assertEqual(c.asr_audio, [VOICE])
        self.r._send_stop_request.assert_awaited_once_with(c)

    async def test_old_batch_including_stop_and_abort(self):
        c = self.c
        await c.ctrl("start")
        await c._route_message(QUIET)
        await c.ctrl("stop")
        stale = c.batch()
        await c.ctrl("start")
        await c._route_message(QUIET)
        stale += c.batch()
        abort(c)
        await c._route_message(QUIET)
        self.assertTrue(c.asr_audio_queue.empty())
        await c.ctrl("start")
        await c._route_message(VOICE)
        await c.ctrl("stop")
        self.ready()
        await self.r._handle_batch(c, stale + c.batch())
        self.assertEqual(self.r.results, [VOICE])
        self.assertEqual(c.audio_inbox.pending_bytes, 0)

    async def test_timeout_and_explicit_restart(self):
        c = self.c
        c.audio_inbox.COLD_SECONDS = .01
        await c.ctrl("start", listen_id=42)
        await c._route_message(VOICE)
        await c.ctrl("stop")
        await asyncio.sleep(.04)
        self.ready()
        self.assertTrue(c.asr_audio_queue.empty())
        self.assertEqual(c.events()[-1]["reason"], "voice_not_ready")
        self.assertEqual(c.events()[-1]["listen_id"], 42)
        await c._route_message(VOICE)
        self.assertTrue(c.asr_audio_queue.empty())
        await c.ctrl("start")
        await c._route_message(VOICE)
        self.assertEqual(len(c.batch()), 1)

    async def test_backlog_bounded_by_bytes_and_packets(self):
        c = self.c
        for packet, count in ((bytes(640), 200), (bytes(128002), 0)):
            await c.ctrl("start")
            for _ in range(count):
                await c._route_message(packet)
            self.assertEqual(c.asr_audio_queue.qsize(), count)
            await c._route_message(packet)
            await asyncio.sleep(0)
            self.assertTrue(c.asr_audio_queue.empty())
            self.assertEqual(c.events()[-1]["reason"], "audio_backlog")
        self.assertEqual(len(c.events()), 3)

    async def test_gap_is_not_silence_or_partial_command(self):
        c = self.c
        self.ready()
        await c.ctrl("start", "realtime")
        c.audio_inbox.GAP_SECONDS = .01
        await c._route_message(VOICE * 9)
        await self.r._handle_batch(c, c.batch())
        self.assertTrue(c.client_have_voice)
        await asyncio.sleep(.04)
        self.assertEqual(c.events()[-1]["reason"], "audio_gap")
        self.assertFalse(c.client_have_voice)
        self.assertFalse(self.r.results)

    async def test_stale_failure_not_sent_and_malformed_id_not_echoed(self):
        c = self.c
        self.ready()
        await c.ctrl("start", listen_id=7)
        c.audio_inbox.fail(c, "audio_gap")
        await c.ctrl("start", listen_id=True)
        await asyncio.sleep(0)
        self.assertEqual(len(c.events()), 1)
        await c._route_message(VOICE)
        await c.ctrl("stop")
        self.r.receive_audio = AsyncMock(side_effect=RuntimeError("synthetic"))
        await self.r._handle_batch(c, c.batch())
        await asyncio.sleep(0)
        self.assertNotIn("listen_id", c.events()[-1])
        self.assertEqual(c.events()[-1]["reason"], "audio_processing")
        self.assertEqual(c.audio_inbox.pending_bytes, 0)
        self.assertFalse(self.r.results)

    async def test_streaming_connect_finishes_after_new_listen(self):
        # Preserve the real class so zero-argument super() targets the test ASR base.
        c = self.c
        path = CORE / "providers/asr/doubao_stream.py"
        cls, = [n for n in ast.parse(path.read_text()).body if isinstance(n, ast.ClassDef)]
        cls.body = [node for node in cls.body if getattr(node, "name", "") in
                    ("receive_audio", "stop_ws_connection")]
        ws = NS(close=AsyncMock(), send=AsyncMock())

        async def connect(*args, **kwargs):
            await c.ctrl("start")
            return ws

        env = dict(globals(), ASRProviderBase=Recognizer, TAG="test", logger=LOG,
                   websockets=NS(connect=connect))
        exec(compile(ast.Module(body=[cls], type_ignores=[]), str(path), "exec"), env)
        self.r = env["ASRProvider"]()
        self.r.interface_type = InterfaceType.STREAM
        self.r.asr_ws, self.r.is_processing, self.r._retry_at = None, False, 0
        self.r.auth_method, self.r.resource_id, self.r.ws_url = "", "", ""
        self.ready()
        await c.ctrl("start")
        await c._route_message(VOICE)
        await self.r._handle_batch(c, c.batch())
        ws.close.assert_awaited_once()
        ws.send.assert_not_awaited()
        self.assertTrue(c._client_listening)
        self.assertFalse(self.r.is_processing)
        self.assertIsNone(self.r.asr_ws)
        self.assertEqual(c.asr_audio, [])

    async def test_silence_in_samples_not_arrival_time(self):
        c = self.c
        self.ready()
        for mode in ("auto", "realtime"):
            await c.ctrl("start", mode)
            for _ in range(9):
                c.vad.is_vad(c, VOICE)
            c.vad_last_voice_time -= 5000  # web/network gap, not acoustic silence
            for _ in range(20):
                c.vad.is_vad(c, QUIET)
                self.assertFalse(c.client_voice_stop)
            c.vad.is_vad(c, QUIET[:640])
            self.assertFalse(c.client_voice_stop)
            c.vad.is_vad(c, QUIET[640:])
            self.assertTrue(c.client_voice_stop)
            self.assertEqual(c.vad_silent_samples, 21 * 512)
        await c.ctrl("start")
        self.assertTrue(c.vad.is_vad(c, QUIET * 30))
        self.assertEqual(c.vad_silent_samples, 0)

    async def test_auto_client_can_continue_after_natural_vad_endpoint(self):
        c = self.c
        self.ready()
        for _ in range(2):
            for frame in [VOICE] * 12 + [QUIET] * 21:
                await c._route_message(frame)
            await self.r._handle_batch(c, c.batch())
            self.assertFalse(c.audio_inbox.stopped)
        self.assertEqual(len(self.r.results), 2)
        self.assertEqual([e.get("state") for e in c.events()[1:]], ["end", "end"])

    async def test_new_start_during_asr_discards_result_before_recording(self):
        c = self.c
        self.ready()
        await c.ctrl("start")

        async def late(*args):
            await c.ctrl("start")
            return "late", None

        self.r.speech_to_text_wrapper = late
        await asr["handle_voice_stop"](self.r, c, [VOICE])
        asr["handle_voice_stop"].__globals__["correct_and_record"].assert_not_called()
        self.assertEqual(len(c.events()), 1)


if __name__ == "__main__":
    unittest.main()
