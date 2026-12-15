"""Offline voice privacy regression. No device, model, network or user data required."""
from __future__ import annotations

import ast
import json
import logging
import re
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

ROOT = Path(__file__).resolve().parents[2]
CLIENT = ROOT / "device/xiaozhi-client/thinksmart_client/app.py"
HUB = ROOT / "device/xiaozhi-hub/main/xiaozhi-server/core"
MAC = ROOT / "mac-companion/voice-server/server.py"
TEXT = "合成标记_TEST_ONLY_98765"
FIXED = "纠正标记_TEST_ONLY_43210"


def isolated(path, name, **deps):
    """Load only one method, skipping module startup and hardware imports."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    fn, = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name]
    env = dict(time=time, json=json, TAG="test", **deps)
    exec(compile(ast.Module(body=[fn], type_ignores=[]), str(path), "exec"), env)
    return env[name]


class VoiceLogTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.log = logging.getLogger("synthetic-voice")
        self.log.bind = lambda **kwargs: self.log
        self.capture = self.assertLogs(self.log, level="DEBUG")
        self.records = self.capture.__enter__()
        self.addCleanup(self.capture.__exit__, None, None, None)

    def tearDown(self):
        for line in self.records.output:
            for marker in (TEXT[:5], FIXED[:5], "TEST_ONLY"):
                self.assertNotIn(marker, line)

    def test_correction_still_returns_corrected_text(self):
        correct = isolated(MAC, "_correct_asr_homophones", logger=self.log,
                           ASR_HOMOPHONE_RULES=[(re.compile(TEXT), FIXED)])
        self.assertEqual(correct(TEXT), FIXED)
        self.assertIn(str(len(TEXT)), self.records.output[-1])

    async def test_client_records_text_but_does_not_log_it(self):
        receive = isolated(CLIENT, "_on_json", log=self.log)
        stale = isolated(CLIENT, "_stale", log=self.log)
        client = NS(_stale=lambda msg: False, listen_since=1, awaiting_text=False,
                    recognised=0, uploading=False, entry="test", add_message=Mock(), set_state=Mock())
        msg = {"type": "stt", "text": TEXT, "model": "test"}
        for client.speech_end in (0, time.monotonic()):
            await receive(client, msg)
            client.add_message.assert_called_with("user", TEXT)
            self.assertIn(str(len(TEXT)), self.records.output[-1])
        client.abort_pending = time.monotonic()
        self.assertTrue(stale(client, msg))

    async def test_tts_failures_keep_status_not_response_body_or_exception(self):
        speech = isolated(CLIENT, "_speech", log=self.log, aiohttp=NS(ClientTimeout=Mock()), TTS_TIMEOUT=1)
        response = NS(status=503, text=AsyncMock(return_value=TEXT))
        http = Mock()
        http.post.return_value = AsyncMock()
        http.post.return_value.__aenter__.return_value = response
        client = NS(_get_http_sess=lambda: http, cfg={"hub_http": "test-only"})
        self.assertIsNone(await speech(client, TEXT))
        self.assertIn("503", self.records.output[-1])
        response.text.assert_not_awaited()
        http.post.side_effect = ValueError(TEXT)
        self.assertIsNone(await speech(client, TEXT))
        self.assertIn("ValueError", self.records.output[-1])

    async def test_asr_plain_structured_and_echo(self):
        forward, vad = AsyncMock(), AsyncMock()
        echo = NS(during_reply=lambda conn: True, level_db=lambda pcm: -4, is_echo=Mock(return_value=False))
        stop = isolated(HUB / "providers/asr/base.py", "handle_voice_stop", logger=self.log,
                        turn_gen=NS(current=lambda c: 1, stale=lambda c, g: False),
                        correct_and_record=lambda c, raw: raw, reply_echo=echo,
                        speaker_profile=NS(take=lambda c: None),
                        remove_punctuation_and_length=lambda text: (len(text), text),
                        startToChat=forward, send_vad_event=vad)
        provider = NS(speech_to_text_wrapper=AsyncMock(), stop_ws_connection=Mock(),
                      _build_enhanced_text=lambda raw, speaker: raw)
        conn = NS(session_id="test")
        for raw in (TEXT, {"content": TEXT, "language": "zh"}):
            provider.speech_to_text_wrapper.return_value = (raw, None)
            await stop(provider, conn, [b""])
            self.assertIn(TEXT, forward.await_args.args[1])
            forward.reset_mock()
        echo.is_echo.return_value = True
        await stop(provider, conn, [b""])
        forward.assert_not_awaited()
        vad.assert_awaited_once_with(conn, "empty")

    def test_chat_preserves_not_ready_reply(self):
        chat = isolated(HUB / "connection.py", "_chat",
                        llm_router=NS(not_ready_reply=lambda conn: FIXED),
                        SentenceType=NS(FIRST=1, MIDDLE=2, LAST=3),
                        ContentType=NS(ACTION=1, TEXT=2), TTSMessageDTO=NS)
        queue = Mock()
        conn = NS(logger=self.log, tts=NS(tts_text_queue=queue), dialogue=None, llm=None,
                  _superseded=lambda sid: False)
        chat(conn, TEXT, sentence_id="test")
        self.assertEqual(queue.put.call_args_list[1].args[0].content_detail, FIXED)
        self.assertIn(str(len(TEXT)), self.records.output[0])

    async def test_hub_routes_message_but_never_logs_payload(self):
        process = isolated(HUB / "handle/textMessageProcessor.py", "process_message")
        handler = NS(handle=AsyncMock())
        obj = NS(registry=NS(get_handler=lambda kind: handler if kind == "listen" else None))
        conn = NS(logger=self.log)
        message = {"type": "listen", "text": TEXT}
        await process(obj, conn, json.dumps(message, ensure_ascii=False))
        handler.handle.assert_awaited_once_with(conn, message)
        await process(obj, conn, json.dumps({"type": TEXT, "text": TEXT}, ensure_ascii=False))
        await process(obj, conn, TEXT)

    async def test_tts_still_sends_text(self):
        send = AsyncMock()
        audio = isolated(HUB / "handle/sendAudioHandle.py", "sendAudioMessage",
                         SentenceType=NS(FIRST=1, MIDDLE=2, LAST=3), send_tts_message=send,
                         sendAudio=AsyncMock(), reply_echo=Mock(), reply_progress=Mock())
        conn = NS(logger=self.log, tts=NS(tts_audio_first_sentence=True), calling=False)
        await audio(conn, 1, [], TEXT)
        send.assert_awaited_once_with(conn, "sentence_start", TEXT)


if __name__ == "__main__":
    unittest.main()
