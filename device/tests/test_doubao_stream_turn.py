"""Offline client listen/PCM → Hub inbox → Doubao wire replies → chat boundary."""
import asyncio
import gzip
import json
import runpy
import sys
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

if __package__:
    from . import test_hub_audio_inbox as hub
else:
    import test_hub_audio_inbox as hub


LOADER = runpy.run_path(str(hub.CORE.parent / "config/config_loader.py"))


def reply(*parts, last=False, text="", seq=None):
    result = {"utterances": list(parts), "text": text}
    data = gzip.compress(json.dumps({"result": result}).encode())
    flags = (2 if last else 0) | int(seq is not None)
    number = b"" if seq is None else seq.to_bytes(4, "big", signed=True)
    return bytes([0x11, 0x90 | flags, 0x11, 0]) + number + len(data).to_bytes(4, "big") + data


def segment(text, start, definite=True):
    return dict(text=text, start_time=start, end_time=start + 300, definite=definite)


class Socket:
    def __init__(self):
        self.responses = asyncio.Queue()
        self.responses.put_nowait(reply())  # initialization
        self.sent = []
        self.close = AsyncMock()

    async def send(self, packet):
        self.sent.append(packet[1])

    async def recv(self):
        item = await self.responses.get()
        if isinstance(item, Exception):
            raise item
        return item


class StreamingTurns(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.chat = AsyncMock()
        self.log = Mock()
        self.log.bind.return_value = self.log
        self.sockets = []

        async def connect(*args, **kwargs):
            self.sockets.append(Socket())
            return self.sockets[-1]

        # Load the real streaming and base providers without starting hardware or services.
        self.profile = NS(take=Mock(return_value=None), style_for=AsyncMock(return_value=None))
        turns = NS(**runpy.run_path(str(hub.CORE / "utils/turn_gen.py")))
        modules = patch.dict(sys.modules, {
            "websockets": NS(connect=connect, ConnectionClosed=ConnectionError),
            "config.logger": NS(setup_logging=lambda: self.log),
            "core.providers.asr.dto.dto": NS(InterfaceType=hub.InterfaceType),
            "core.agent": NS(asr_text=NS(doubao_hotwords=lambda *a: ([], 0))),
            "core.agent.asr_text": NS(correct_and_record=lambda c, t: t),
            "core.utils": NS(turn_gen=turns, speaker_profile=self.profile,
                             reply_echo=NS(during_reply=lambda c: False)),
            "core.utils.util": NS(remove_punctuation_and_length=lambda t: (len(t), t)),
            "core.handle.receiveAudioHandle": NS(startToChat=self.chat,
                                                handleAudioMessage=hub.handleAudioMessage),
        })
        modules.start()
        self.addCleanup(modules.stop)
        root = hub.CORE / "providers/asr"
        sys.modules["core.providers.asr.base"] = NS(**runpy.run_path(str(root / "base.py")))
        provider = runpy.run_path(str(root / "doubao_stream.py"))["ASRProvider"]
        self.r = provider({"end_window_size": 650}, True)
        self.c = c = hub.Connection()
        await c._background_initialize()
        await c._route_message(json.dumps({"type": "hello", "features": {"vad_end": True},
                                           "audio_params": {"format": "opus"}}))
        c.vad, c.asr = hub.Vad(), self.r
        c.vad.vad_threshold_low = .3
        c.audio_inbox.opened(c)
        await self.start()

    async def asyncTearDown(self):
        self.c.stop_event.set()
        self.c.audio_inbox.cancel(self.c)
        await self.r.close()

    async def start(self, mode="realtime", listen_id=1):
        await self.c.ctrl("start", mode, listen_id=listen_id)
        await self.feed(hub.VOICE, 12)
        self.ws = self.sockets[-1]
        self.reader = self.r.forward_task

    async def feed(self, frame, count):
        for _ in range(count):
            await self.c._route_message(frame)
        await self.r._handle_batch(self.c, self.c.batch())

    async def deliver(self, frame):
        self.ws.responses.put_nowait(frame)
        await asyncio.sleep(0)
        await asyncio.sleep(0)

    async def test_confirmed_sentence_does_not_end_continuous_speech(self):
        await self.deliver(reply(segment("青山", 0)))
        self.chat.assert_not_awaited()
        self.assertTrue(self.c.client_have_voice)
        self.assertEqual(self.c.vad_silent_samples, 0)
        sent = len(self.ws.sent)
        await self.feed(hub.VOICE, 8)
        self.assertEqual(len(self.ws.sent), sent + 8)
        await self.feed(hub.QUIET, 20)
        self.assertNotIn(0x22, self.ws.sent)
        await self.feed(hub.QUIET, 1)
        self.assertEqual(self.ws.sent.count(0x22), 1)
        await self.deliver(reply(segment("绿水", 700)))
        self.chat.assert_not_awaited()
        await self.deliver(reply(last=True, seq=42))
        await asyncio.wait_for(self.reader, 1)
        self.chat.assert_awaited_once_with(self.c, "青山绿水", gen=0)

    async def stop(self, mode="realtime", **fields):
        await self.c.ctrl("stop", mode, **fields)
        await self.r._handle_batch(self.c, self.c.batch())

    async def test_manual_combines_timestamped_segments_and_trailing_text_once(self):
        await self.configure_pause()
        await self.start("manual", 2)
        a, b, c = segment("甲", 200), segment("乙", 800), segment("甲", 1400)
        await self.deliver(reply(a, b, a, seq=1))
        await self.deliver(reply(b, c, segment("待改", 2000, False), seq=2))
        await self.feed(hub.QUIET, 40)  # longer than automatic endpoint
        self.assertNotIn(0x22, self.ws.sent)
        self.chat.assert_not_awaited()
        await self.stop("manual", listen_id=2)
        await self.stop("manual", listen_id=2)
        self.assertEqual(self.ws.sent.count(0x22), 1)
        # The terminal response may carry only the last text and no utterances.
        for _ in range(2):
            await self.deliver(reply(last=True, text="丙", seq=-3))
        await asyncio.wait_for(self.reader, 1)
        self.chat.assert_awaited_once_with(self.c, "甲乙甲丙", gen=0)

    async def test_no_partial_command_when_unconfirmed_tail_is_missing(self):
        await self.deliver(reply(segment("申请", 0), segment("不执行", 500, False)))
        await self.stop()
        await self.deliver(reply(last=True))
        await asyncio.wait_for(self.reader, 1)
        self.chat.assert_not_awaited()
        self.assertEqual(self.c.events()[-1]["state"], "empty")

    async def assert_cancelled(self):
        await asyncio.sleep(0)
        self.chat.assert_not_awaited()
        self.assertTrue(self.c.audio_inbox.stopped)
        self.assertEqual(self.c.events()[-1].get("reason"), "audio_processing")
        self.assertEqual(self.c.events()[-1].get("listen_id"), self.c.audio_inbox.listen_id)

    async def test_only_stop_starts_a_bounded_final_wait(self):
        self.r.FINAL_TIMEOUT = .04
        await self.deliver(reply(segment("前半句", 0)))
        await asyncio.sleep(.07)
        self.assertFalse(self.ws.close.called)
        await self.stop()
        await self.deliver(reply(segment("后半句", 700)))
        await asyncio.sleep(.09)
        await self.assert_cancelled()
        self.assertTrue(self.ws.close.called)
        await self.deliver(reply(last=True))
        self.chat.assert_not_awaited()

    async def test_disconnect_truncation_error_and_premature_terminal_discard_prefix(self):
        for index, frame in enumerate((
            ConnectionError("SENSITIVE_TEST"), reply(last=True)[:-1],
            b"\x11\xf0\x10\x00" + (45000081).to_bytes(4, "big") + bytes(4),
            reply(last=True),
        )):
            with self.subTest(index=index):
                await self.start(listen_id=10 + index)
                await self.deliver(reply(segment("SENSITIVE_TEST", 0)))
                if index != 3:
                    await self.stop()
                await self.deliver(frame)
                await self.assert_cancelled()
        self.assertNotIn("SENSITIVE_TEST", str(self.log.mock_calls))

    async def test_failed_send_never_executes_partial_command(self):
        for index, during_stop in enumerate((True, False)):
            with self.subTest(during_stop=during_stop):
                await self.start(listen_id=20 + index)
                await self.deliver(reply(segment("SENSITIVE_TEST", 0)))
                self.ws.send = AsyncMock(side_effect=ConnectionError("SENSITIVE_TEST"))
                if during_stop:
                    await self.stop()
                else:
                    await self.feed(hub.VOICE, 1)
                await self.deliver(reply(last=True))
                await self.assert_cancelled()
        self.assertNotIn("SENSITIVE_TEST", str(self.log.mock_calls))

    async def test_new_listen_ignores_old_stop_and_late_socket_result(self):
        await self.deliver(reply(segment("旧轮", 0)))
        await self.stop(listen_id=1)
        old = self.ws
        await self.start(listen_id=2)
        old.responses.put_nowait(reply(segment("迟到", 500), last=True))
        await self.stop("manual", listen_id=1)
        self.assertEqual(self.c.client_listen_mode, "realtime")
        self.assertNotIn(0x22, self.ws.sent)
        await self.feed(hub.QUIET, 21)
        await self.deliver(reply(segment("新轮", 0), last=True))
        await asyncio.wait_for(self.reader, 1)
        self.chat.assert_awaited_once_with(self.c, "新轮", gen=0)

    async def test_client_tags_stop_with_original_listen_id(self):
        if __package__:
            from .test_xiaozhi_client_latency import client
        else:
            from test_xiaozhi_client_latency import client
        c = client()
        await c.ptt_start(1, "page")
        start = c.hub.send.await_args.args[0]
        await c.ptt_stop(1, "page")
        stop = c.hub.send.await_args.args[0]
        self.assertEqual(stop.get("listen_id"), start["listen_id"])

    async def test_abort_and_inbox_gap_do_not_dispatch_or_leak_into_next_turn(self):
        await self.deliver(reply(segment("旧轮", 0)))
        hub.abort(self.c)
        await self.deliver(reply(last=True))
        await self.start(listen_id=2)
        await self.deliver(reply(segment("残句", 0)))
        self.c.audio_inbox.last_packet -= 6
        self.c.audio_inbox._watch_gap(self.c)
        await self.deliver(reply(last=True))
        self.assertEqual(self.c.events()[-1]["reason"], "audio_gap")
        self.chat.assert_not_awaited()
        await self.start(listen_id=3)
        await self.stop()
        await self.deliver(reply(segment("完整", 0), last=True))
        await asyncio.wait_for(self.reader, 1)
        self.chat.assert_awaited_once_with(self.c, "完整", gen=0)

    def enable_synthetic_style(self):
        # Use only the production bounded buffer functions, without loading credentials or HTTP.
        funcs = hub.methods("utils/speaker_profile.py", "offer take clear",
                            ENABLED=True, MAX=96000, MIN=38400)
        for name, fn in funcs.items():
            p = patch.object(hub.speaker_profile, name, fn)
            p.start()
            self.addCleanup(p.stop)
        self.profile.take = funcs["take"]

    async def test_style_capture_stops_with_audio_and_late_packets_cannot_reopen(self):
        self.enable_synthetic_style()
        await self.start(listen_id=2)
        await self.feed(hub.VOICE, 40)
        await self.deliver(reply(segment("青山", 100)))
        self.profile.style_for.assert_not_awaited()
        await self.feed(hub.QUIET, 21)
        frozen = bytes(self.c._speaker_pcm)
        self.assertGreater(len(frozen), 38400)
        await self.feed(hub.VOICE, 10)
        self.profile.style_for.return_value = "brief"
        await self.deliver(reply(segment("绿水", 800), last=True))
        await asyncio.wait_for(self.reader, 1)
        self.profile.style_for.assert_awaited_once()
        self.assertEqual(len(self.profile.style_for.await_args.args[0]), len(frozen))
        self.chat.assert_awaited_once_with(self.c, "青山绿水", gen=0, speaker_style="brief")
        before = len(self.sockets)
        await self.feed(hub.VOICE, 8)
        self.assertEqual(len(self.sockets), before)
        self.assertIsNone(self.c._speaker_pcm)

    async def test_style_failure_falls_back_to_plain_text_with_bounded_capture(self):
        self.enable_synthetic_style()
        self.profile.style_for.side_effect = RuntimeError("SENSITIVE_TEST")
        await self.start(listen_id=2)
        await self.feed(hub.VOICE, 100)
        await self.stop()
        await self.deliver(reply(segment("普通识别", 0), last=True))
        await asyncio.wait_for(self.reader, 1)
        self.assertEqual(len(self.profile.style_for.await_args.args[0]), 96000)
        self.chat.assert_awaited_once_with(self.c, "普通识别", gen=0)
        self.assertNotIn("SENSITIVE_TEST", str(self.log.mock_calls))

    async def test_new_listen_while_waiting_for_style_invalidates_old_result(self):
        started, resume = asyncio.Event(), asyncio.Event()

        async def delayed(_):
            started.set()
            await resume.wait()
            return "brief"

        self.profile.take.return_value = bytes(48000)
        self.profile.style_for.side_effect = delayed
        await self.stop()
        await self.deliver(reply(segment("旧轮", 0), last=True))
        await asyncio.wait_for(started.wait(), 1)
        self.profile.take.return_value = None
        await self.start(listen_id=2)
        resume.set()
        await self.stop()
        await self.deliver(reply(segment("新轮", 100), last=True))
        await asyncio.wait_for(self.reader, 1)
        self.chat.assert_awaited_once_with(self.c, "新轮", gen=0)

    async def configure_pause(self, local_ms=None):
        """Run the Hub's config merge and provider setup without an installed data directory."""
        defaults = LOADER["read_config"](hub.CORE.parent / "config.yaml")
        custom = {"selected_module": {"ASR": "DoubaoStreamASRV2"}}
        if local_ms is not None:
            custom["VAD"] = {"SileroVAD": {"min_silence_duration_ms": local_ms}}
        cfg = LOADER["merge_configs"](defaults, custom)
        # Pass only timing and provider selection into the offline ASR.
        asr = cfg["ASR"]["DoubaoStreamASRV2"]
        cfg["ASR"] = {"DoubaoStreamASRV2": {k: asr[k] for k in ("type", "end_window_size")}}
        ort = NS(SessionOptions=NS, InferenceSession=lambda *a, **kw: hub.Vad())
        with patch.dict(sys.modules, {
            "onnxruntime": ort,
            "core.providers.vad.base": NS(VADProviderBase=object),
            "core.agent.asr_text": NS(hotwords_supported=lambda _: False, effective_hotwords=Mock()),
        }):
            vad = runpy.run_path(str(hub.CORE / "providers/vad/silero.py"))["VADProvider"]
            sys.modules["core.utils"] = NS(
                tts=None, llm=None, intent=None, memory=None,
                vad=NS(create_instance=lambda kind, opts: vad(opts)),
                asr=NS(create_instance=lambda kind, *args: type(self.r)(*args)),
            )
            init = runpy.run_path(str(hub.CORE / "utils/modules_initialize.py"))
            providers = init["initialize_modules"](self.log, cfg, init_asr=True, init_vad=True)
        await self.r.close()
        self.c.vad = providers["vad"]
        self.c.asr = self.r = providers["asr"]
        request = self.r.construct_request("offline")["request"]
        self.assertEqual(request["result_type"], "single")
        self.assertEqual(request["end_window_size"], self.c.vad.silence_threshold_ms)

    async def test_existing_device_override_still_wins(self):
        await self.configure_pause(650)
        await self.start(listen_id=2)
        await self.feed(hub.QUIET, 20)
        self.assertNotIn(0x22, self.ws.sent)
        await self.feed(hub.QUIET, 1)
        self.assertEqual(self.c.vad_silent_samples, 21 * 512)
        self.assertEqual(self.ws.sent.count(0x22), 1)

    async def test_early_terminal_during_one_second_pause_discards_prefix(self):
        await self.configure_pause(1150)
        await self.start(listen_id=2)
        await self.deliver(reply(segment("第一段", 100)))
        await self.feed(hub.QUIET[:640], 50)
        self.assertNotIn(0x22, self.ws.sent)
        await self.deliver(reply(last=True))
        await self.assert_cancelled()

    async def test_voice_wake_to_client_transcript_and_chat(self):
        await self.voice_wake_to_chat(quiet_frames=34)

    async def test_wake_pauses_resume_and_one_final_response(self):
        await self.configure_pause()
        await self.voice_wake_to_chat(quiet_frames=58, pauses=(40, 50))
        self.assertEqual(self.c.vad.silence_threshold_ms, 1150)

    async def voice_wake_to_chat(self, quiet_frames, pauses=()):
        """Route a synthetic wake and 20 ms frames through both application entry points."""
        if __package__:
            from .test_xiaozhi_client_latency import client
        else:
            from test_xiaozhi_client_latency import client

        device = client()
        device._listen_id = 1
        device.speech_end = device.recognised = 0
        device.entry = self.c.llm_model_name = "offline"
        device.add_message = Mock()

        async def upstream(msg):
            await self.c._route_message(json.dumps(msg))
            return True

        async def downstream(msg):
            await device._on_json(json.loads(msg))

        async def keep(c, text, **kwargs):
            return text

        device.hub.send = upstream
        self.c.websocket.send.side_effect = downstream
        self.c.config = {}
        self.c.client_is_speaking = False
        self.c.chat = Mock()
        self.c.executor.submit.reset_mock()
        turns = sys.modules["core.utils"].turn_gen
        send_stt = hub.methods("handle/sendAudioHandle.py", "send_stt_message",
                               turn_gen=turns, textUtils=NS(get_string_no_punctuation_or_emoji=str),
                               send_tts_message=AsyncMock())["send_stt_message"]
        self.chat.side_effect = hub.methods(
            "handle/receiveAudioHandle.py", "startToChat", turn_gen=turns,
            handle_call_name=keep, clear_command=NS(handle=keep), fast_time=NS(handle=keep),
            handle_user_intent=AsyncMock(return_value=False), send_stt_message=send_stt,
        )["startToChat"]

        await device.wake(source="voice", chimed=True)
        await self.feed(hub.VOICE[:640], 80)
        self.ws, self.reader = self.sockets[-1], self.r.forward_task
        await self.deliver(reply(segment("第一段", 100)))
        self.assertTrue(device.uploading)
        self.assertEqual(device.state, "listening")
        self.c.executor.submit.assert_not_called()
        for count in pauses:  # 800 ms, then 1000 ms of in-sentence silence
            await self.feed(hub.QUIET[:640], count)
            self.assertNotIn(0x22, self.ws.sent)
            self.assertTrue(device.uploading)
            self.assertEqual(device.state, "listening")
            self.assertGreater(self.c.vad_silent_samples, 0)
            await self.feed(hub.VOICE[:640], 16)
            self.assertEqual(self.c.vad_silent_samples, 0)
        await self.feed(hub.VOICE[:640], 16)
        await self.feed(hub.QUIET[:640], quiet_frames - 1)
        self.assertNotIn(0x22, self.ws.sent)
        await self.feed(hub.QUIET[:640], 1)
        self.assertEqual(self.ws.sent.count(0x22), 1)
        if pauses:
            self.assertEqual(self.c.vad_silent_samples, 36 * 512)
        self.c.executor.submit.assert_not_called()
        await self.deliver(reply(segment("第二段", 3900), last=True))
        await asyncio.wait_for(self.reader, 1)
        self.assertFalse(device.uploading)
        self.assertEqual(device.state, "thinking")
        device.add_message.assert_called_once_with("user", "第一段第二段")
        self.c.executor.submit.assert_called_once_with(self.c.chat, "第一段第二段", turn=1)

    async def test_empty_wire_terminal_preserves_confirmed_segments_in_time_order(self):
        await self.deliver(reply(segment("乙", 800), segment("甲", 100)))
        await self.deliver(reply(segment("乙", 800)))
        await self.stop()
        await self.deliver(b"\x11\x92\x10\x00" + bytes(4))
        await asyncio.wait_for(self.reader, 1)
        self.chat.assert_awaited_once_with(self.c, "甲乙", gen=0)

    async def test_full_cumulative_and_multilingual_text_only(self):
        self.r.result_type = "full"
        await self.start(listen_id=2)
        await self.deliver(reply(segment("甲", 100), text="甲"))
        await self.stop()
        await self.deliver(reply(segment("甲", 100), segment("乙", 600), last=True, text="甲乙"))
        await asyncio.wait_for(self.reader, 1)
        self.chat.assert_awaited_once_with(self.c, "甲乙", gen=0)
        self.chat.reset_mock()
        self.r.result_type = "single"
        self.r.enable_multilingual = True
        await self.start(listen_id=3)
        await self.stop()
        await self.deliver(reply(text="Bonjour", last=True))
        await asyncio.wait_for(self.reader, 1)
        self.chat.assert_awaited_once_with(self.c, "Bonjour", gen=0)

    async def test_tail_response_racing_failed_end_send_cannot_commit(self):
        async def send_and_fail(_):
            await self.deliver(reply(segment("末段", 400), last=True))
            raise ConnectionError("SENSITIVE_TEST")

        self.ws.send = send_and_fail
        await self.stop()
        await self.assert_cancelled()

    async def test_reconnect_backoff_cannot_send_only_suffix(self):
        # The usual pre-roll can only restore a few hundred ms after a failed connection.
        self.r._retry_at = float("inf")
        await self.c.ctrl("start", "realtime", listen_id=2)
        await self.feed(hub.VOICE, 50)
        self.r._retry_at = 0
        await self.feed(hub.VOICE, 6)
        self.assertTrue(self.c.audio_inbox.stopped)
        self.assertEqual(len(self.sockets), 1)

    async def test_filtered_echo_allows_continued_listening_after_auto_stop(self):
        echo = sys.modules["core.utils"].reply_echo
        echo.during_reply = lambda conn: True
        echo.level_db = lambda pcm: -20
        echo.is_echo = lambda *a, **kw: True
        await self.feed(hub.QUIET, 21)
        await self.deliver(reply(segment("回声", 0), last=True))
        await asyncio.wait_for(self.reader, 1)
        self.chat.assert_not_awaited()
        self.assertEqual(self.c.events()[-1].get("state"), "empty")
        echo.during_reply = lambda conn: False
        await self.feed(hub.VOICE, 12)
        self.assertEqual(len(self.sockets), 2)
        self.ws, self.reader = self.sockets[-1], self.r.forward_task
        await self.feed(hub.QUIET, 21)
        await self.deliver(reply(segment("新问题", 0), last=True))
        await asyncio.wait_for(self.reader, 1)
        self.chat.assert_awaited_once_with(self.c, "新问题", gen=0)

    async def test_legacy_unflagged_sequence_and_empty_intermediate_are_not_endpoints(self):
        data = gzip.compress(json.dumps({"audio_info": {"duration": 2400},
                                         "result": {"text": "", "utterances": []}}).encode())
        await self.deliver(b"\x11\x90\x11\x00" + (1).to_bytes(4, "big") + len(data).to_bytes(4, "big") + data)
        self.assertFalse(self.reader.done())
        await self.feed(hub.VOICE, 10)
        await self.stop()
        await self.deliver(reply(segment("完整", 0), last=True, seq=-42))
        await asyncio.wait_for(self.reader, 1)
        self.chat.assert_awaited_once_with(self.c, "完整", gen=0)


if __name__ == "__main__":
    unittest.main()
