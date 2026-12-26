#!/usr/bin/env python3
"""Regression suite for R47 Fast Local Time Direct-TTS Responder (2026-12-10).

Verifies `core.agent.fast_time` and its integration in `core.handle.receiveAudioHandle`:
1. Strict full-sentence classification for time / date / year / weekday / date+weekday / time+date / lunar.
2. Zero false positives on bare follow-up fragments, foreign cities, non-today dates, holiday/almanac queries,
   yes/no checks, negations, compound utterances, or control/wakeup commands.
3. Beijing-time UTC+8 timezone guard, clock-sync guard (`year < 2024` or missing timesync marker), and natural
   Chinese TTS formatting (`两点` / `12点` / `零点整` / `零X分`).
4. End-to-end `fast_time.handle` & `receiveAudioHandle.startToChat`: sends STT + TTS FIRST/TEXT/LAST directly,
   binds `turn_gen`, leaves `conn.dialogue` untouched, skips LLM (`conn.chat` / `executor.submit`), handles
   mid-STT aborts without fallthrough, and cleanly falls back on unready TTS or lunar failure.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import pathlib
import queue
import sys
import tempfile
import types
import unittest
from unittest import mock

THIS_FILE = pathlib.Path(__file__).resolve()
IS_REPO = THIS_FILE.parent.name == "tests" and THIS_FILE.parent.parent.name == "device"
DEVICE_ROOT = THIS_FILE.parent.parent if IS_REPO else None
HUB_ROOT = (
    DEVICE_ROOT / "xiaozhi-hub" / "main" / "xiaozhi-server"
    if IS_REPO and DEVICE_ROOT is not None
    else pathlib.Path("/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server")
)

if str(HUB_ROOT) not in sys.path:
    sys.path.insert(0, str(HUB_ROOT))

UTC8 = timezone(timedelta(hours=8))
FIXED_UTC8 = datetime(2026, 12, 10, 10, 37, 0, tzinfo=UTC8)  # 星期四
FIXED_UTC0 = datetime(2026, 12, 10, 2, 37, 0, tzinfo=timezone.utc)


def _install_minimal_stubs_if_needed():
    """Only stub heavy runtime libraries when running outside the Lenovo hub venv."""
    _log_ns = types.SimpleNamespace(
        bind=lambda **_kw: _DummyLogger(),
        info=lambda *a, **kw: None,
        debug=lambda *a, **kw: None,
        warning=lambda *a, **kw: None,
        error=lambda *a, **kw: None,
        opt=lambda **kw: _DummyLogger(),
        add=lambda *a, **kw: 0,
        remove=lambda *a, **kw: None,
    )
    _web_ns = types.SimpleNamespace(
        Application=object,
        Request=object,
        Response=object,
        StreamResponse=object,
        WebSocketResponse=object,
        FileResponse=object,
        AppKey=lambda name, t=None: name,
        middleware=lambda fn: fn,
        json_response=lambda *a, **k: None,
        HTTPException=Exception,
    )

    class _FakeLunar:
        def __init__(self, dt, godType="8char"):
            self.lunarYearCn = "二零二六"
            self.lunarMonthCn = "冬月月"
            self.lunarDayCn = "初二"

    specs = (
        ("opuslib_next", {"Encoder": object, "Decoder": object, "APPLICATION_VOIP": 2048}),
        ("cnlunar", {"Lunar": _FakeLunar}),
        ("yaml", {"SafeLoader": object, "SafeDumper": object, "YAMLError": Exception, "safe_load": lambda *a, **k: {}, "safe_dump": lambda *a, **k: ""}),
        ("ruamel", {"__path__": []}),
        ("ruamel.yaml", {"__path__": [], "YAML": lambda *a, **k: types.SimpleNamespace(load=lambda *x, **y: {}, dump=lambda *x, **y: None)}),
        ("ruamel.yaml.comments", {"CommentedMap": dict, "CommentedSeq": list}),
        ("numpy", {"ndarray": object, "int16": object, "float32": object}),
        ("requests", {}),
        ("httpx", {}),
        ("jinja2", {"Template": object}),
        ("aiohttp", {"ClientSession": object, "ClientTimeout": lambda *a, **k: None, "ClientError": Exception, "web": _web_ns}),
        ("aiohttp.web", _web_ns.__dict__),
        ("websockets", {"ConnectionClosed": Exception}),
        ("loguru", {"logger": _log_ns}),
    )
    for mod_name, attrs in specs:
        if mod_name in sys.modules:
            continue
        try:
            __import__(mod_name)
        except ImportError:
            m = types.ModuleType(mod_name)
            for k, v in attrs.items():
                setattr(m, k, v)
            sys.modules[mod_name] = m
    if not (HUB_ROOT / "data" / ".config.yaml").exists() and "config.logger" not in sys.modules:
        _cfg_pkg = sys.modules.setdefault("config", types.ModuleType("config"))
        setattr(_cfg_pkg, "__path__", [str(HUB_ROOT / "config")])
        _log_mod = types.ModuleType("config.logger")
        setattr(_log_mod, "setup_logging", lambda *a, **k: _DummyLogger())
        setattr(_log_mod, "create_connection_logger", lambda *a, **k: _DummyLogger())
        sys.modules["config.logger"] = _log_mod


_install_minimal_stubs_if_needed()


class _DummyLogger:
    def bind(self, **_kw):
        return self

    def info(self, *_a, **_kw):
        return None

    def warning(self, *_a, **_kw):
        return None

    def debug(self, *_a, **_kw):
        return None

    def error(self, *_a, **_kw):
        return None


class _DummyDialogue:
    def __init__(self):
        self.messages = []

    def put(self, msg):
        self.messages.append(msg)


class _DummyTts:
    def __init__(self):
        self.tts_text_queue = queue.Queue()
        self.stored_texts = []
        self.one_sentence_calls = []

    def store_tts_text(self, sid, text):
        self.stored_texts.append((sid, text))

    def tts_one_sentence(self, conn, content_type, content_detail=None, content_file=None, sentence_id=None):
        self.one_sentence_calls.append(
            {
                "conn": conn,
                "content_type": content_type,
                "content_detail": content_detail,
                "content_file": content_file,
                "sentence_id": sentence_id,
            }
        )
        from core.providers.tts.dto.dto import SentenceType, TTSMessageDTO

        self.tts_text_queue.put(
            TTSMessageDTO(
                sentence_id=sentence_id or getattr(conn, "sentence_id", None),
                sentence_type=SentenceType.MIDDLE,
                content_type=content_type,
                content_detail=content_detail or "",
                content_file=content_file,
            )
        )


def _make_fake_conn(*, tts=None):
    return types.SimpleNamespace(
        tts=_DummyTts() if tts is None else tts,
        sentence_id="old-sid",
        client_abort=False,
        client_is_speaking=False,
        need_bind=False,
        close_after_chat=False,
        config={"wakeup_words": ["你好小智"], "call_names": {"enabled": False}},
        dialogue=_DummyDialogue(),
        introduced_speakers=set(),
        current_speaker=None,
        logger=_DummyLogger(),
        executor=None,
        stop_event=None,
        turn_gen=0,
        turn_sids={},
        chat=lambda *a, **kw: None,
        clearSpeakStatus=lambda: None,
        _is_closing=lambda: False,
    )


class TestFastTimeDirectResponder(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from core.agent import fast_time
        from core.utils import current_time, turn_gen

        cls.fast_time = fast_time
        cls.current_time = current_time
        cls.turn_gen = turn_gen

    def test_01_positive_classification_all_kinds(self):
        cases = [
            # time
            ("现在几点了", "time"),
            ("几点了", "time"),
            ("你好小智，现在几点了呀？", "time"),
            ("小智同学帮我看看现在几点钟了呢", "time"),
            ("请问现在北京时间是几点几分呢", "time"),
            ("北京时间现在是几点", "time"),
            ("告诉我现在几点了", "time"),
            ("报时", "time"),
            ("喂，报一下时间呀", "time"),
            ("帮我看一下时间", "time"),
            ("查一下现在的时间", "time"),
            ("现在时间是多少", "time"),
            # date
            ("今天几号", "date"),
            ("今天是几月几号了呢", "date"),
            ("请问今天几日啊", "date"),
            ("今天的日期是多少", "date"),
            ("几月几号了", "date"),
            # date_year
            ("今天是哪年哪月哪日", "date_year"),
            ("今天几年几月几号了", "date_year"),
            # year
            ("今年是哪一年", "year"),
            ("今年几几年", "year"),
            ("现在是哪年了", "year"),
            # weekday
            ("今天星期几", "weekday"),
            ("请问今天是周几呀", "weekday"),
            ("今天礼拜几呢", "weekday"),
            ("星期几了", "weekday"),
            # date_weekday
            ("今天几号星期几", "date_weekday"),
            ("今天是星期几几月几号", "date_weekday"),
            # time_date
            ("现在几点了今天几号", "time_date"),
            ("今天星期几现在几点了", "time_date"),
            ("现在的时间和日期是多少", "time_date"),
            # lunar
            ("今天农历几号", "lunar"),
            ("农历多少？", "lunar"),
            ("农历初几", "lunar"),
            ("阴历几号", "lunar"),
            ("今天是阴历初几呀", "lunar"),
            ("今天是旧历多少号", "lunar"),
            ("今天的农历是多少", "lunar"),
            ("今天农历呢", "lunar"),
            ("今天几号农历几号", "date_lunar"),
            ("今天阳历几号农历几号", "date_lunar"),
            # device audio & display
            ("现在音量是多少", "volume"),
            ("系统声音多大", "volume"),
            ("现在闹钟音量是多少", "alarm_volume"),
            ("现在屏幕亮度是多少", "brightness"),
            ("自动亮度开了吗", "brightness"),
            ("现在是自动调光吗", "brightness"),
            ("现在光线强度是多少", "light_lux"),
            ("环境光照度多少", "light_lux"),
            # home weather numerics
            ("外面现在多少度", "weather_temp"),
            ("今天最高气温几度", "weather_high"),
            ("今天最低多少度", "weather_low"),
            ("最高气温是多少", "weather_high"),
            ("最低温度多少", "weather_low"),
            ("最高多少度", "weather_high"),
            ("今天太阳几点出来", "weather_sunrise"),
            ("今天几点日落", "weather_sunset"),
            ("当前空气湿度是多少", "weather_humidity"),
            ("外面现在湿度多少", "weather_humidity"),
            ("今天空气质量怎么样", "weather_aqi"),
            ("AQI是多少", "weather_aqi"),
            ("今天几点日出", "weather_sunrise"),
            ("太阳几点落山", "weather_sunset"),
            ("今天的日出日落时间", "weather_sun"),
            # timer / alarm / message / music / net / hardware
            ("倒计时还剩多久", "timer_left"),
            ("专注还剩多少时间", "focus_left"),
            ("秒表跑了多久", "stopwatch_elapsed"),
            ("计时器走了多久", "timer_elapsed"),
            ("倒计时跑了多久", "countdown_elapsed"),
            ("倒计时进度怎么样", "timer_status"),
            ("今天有没有闹钟", "alarm_today"),
            ("明天有没有闹钟", "alarm_tomorrow"),
            ("我设了几个闹钟", "next_alarm"),
            ("下一个闹钟几点响", "next_alarm"),
            ("帮我看一下我的闹钟", "next_alarm"),
            ("有没有新留言", "unread_messages"),
            ("有几条未读留言", "unread_messages"),
            ("现在放的是什么歌", "now_playing"),
            ("这首歌叫什么", "now_playing"),
            ("本机局域网IP是多少", "network_ip"),
            ("我的IP是什么", "network_ip"),
            ("查一下我的IP", "network_ip"),
            ("现在连的是哪个Wi-Fi", "wifi_info"),
            ("Wi-Fi信号怎么样", "wifi_info"),
            ("现在CPU温度多少", "device_temp"),
            ("设备温度高不高", "device_temp"),
            ("内存还剩多少", "device_mem"),
            ("存储空间还剩多少", "device_disk"),
            ("设备已经开机多久了", "device_uptime"),
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(self.fast_time.classify(text, now=FIXED_UTC8), expected)

    def test_02_negative_classification_zero_false_positives(self):
        negatives = [
            # Bare multi-turn follow-up fragments
            "几点",
            "几点钟",
            "几点几分",
            "什么时间",
            "星期几",
            "周几",
            "几号",
            "时间",
            # Places whose name is not enough / not a time question (r108: 「纽约现在几点了」 itself is answered on the device)
            "圣地亚哥现在几点",
            "纽约几点开盘",
            "飞纽约的航班几点到",
            "纽约",
            # Non-today / relative dates
            "明天几号",
            "昨天星期几",
            "下周几",
            "后天几月几号",
            # Holiday / festival / almanac reasoning
            "今天放假吗",
            "今天是什么日子",
            "今天农历有什么节日",
            "今天黄历宜忌是什么",
            # Compound requests (must go to LLM)
            "现在几点了帮我定个闹钟",
            "把音量调到百分之十五，顺便告诉我今天农历几月初几",
            "今天几号顺便查一下天气",
            # Yes/no verification questions
            "现在十点了吗",
            "今天星期五吗",
            # Negations
            "不要告诉我现在几点了",
            "别报时",
            "不用报时",
            # Wakeup / exit / clear / long query
            "你好小智",
            "再见",
            "清除聊天记录",
            "现在几点了这个数字对今天安排来说是不是太晚了一点点呢",
            # Device mutating commands, bare nouns, other-city/date weather, broad weather
            "声音大一点",
            "把音量调到50",
            "静音",
            "音量",
            "亮度调高",
            "打开自动亮度",
            "关闭自动亮度",
            # A follow-up could be about price, capacity or someone's schedule.
            "最高多少",
            "最低是多少",
            "今天最高多少",
            "今天几点出来",
            "今天几点下山",
            "自动亮度",
            "亮度",
            "设一个7点的闹钟",
            "取消闹钟",
            "闹钟",
            "放一首歌",
            "暂停播放",
            "下一首",
            "读一下留言",
            "留言",
            "连接一下WiFi",
            "WiFi密码是多少",
            "WiFi",
            "IP",
            "北京现在几度",
            "明天最高几度",
            "明天几点日落",
            "今天天气怎么样",
            "今天空气好吗",
            "明天有闹钟要取消吗",
            "现在音量多少帮我调大点",
        ]
        for text in negatives:
            with self.subTest(text=text):
                self.assertIsNone(self.fast_time.classify(text, now=FIXED_UTC8))

    def test_03_beijing_time_utc8_guard(self):
        # 2026-12-12 Claude r57：设备不在东八区时不再交给大模型，直接换算成北京时间回答
        self.assertEqual(self.fast_time.classify("北京时间几点了", now=FIXED_UTC0), "time_beijing")
        self.assertEqual(self.fast_time.classify("报一下现在的北京时间", now=FIXED_UTC0), "time_beijing")
        self.assertEqual(self.fast_time.classify("现在几点了", now=FIXED_UTC0), "time")
        self.assertEqual(self.fast_time.classify("北京时间几点了", now=FIXED_UTC8), "time")
        self.assertEqual(self.fast_time.classify("报一下现在的北京时间", now=FIXED_UTC8), "time")

    def test_04_format_spoken_time_and_build_reply(self):
        time_cases = [
            (datetime(2026, 12, 10, 0, 0, tzinfo=UTC8), "凌晨零点整"),
            (datetime(2026, 12, 10, 0, 5, tzinfo=UTC8), "凌晨零点零5分"),
            (datetime(2026, 12, 10, 2, 30, tzinfo=UTC8), "凌晨两点30分"),
            (datetime(2026, 12, 10, 5, 9, tzinfo=UTC8), "早上5点零9分"),
            (datetime(2026, 12, 10, 10, 0, tzinfo=UTC8), "上午10点整"),
            (datetime(2026, 12, 10, 10, 37, tzinfo=UTC8), "上午10点37分"),
            (datetime(2026, 12, 10, 12, 0, tzinfo=UTC8), "中午12点整"),
            (datetime(2026, 12, 10, 14, 0, tzinfo=UTC8), "下午两点整"),
            (datetime(2026, 12, 10, 14, 5, tzinfo=UTC8), "下午两点零5分"),
            (datetime(2026, 12, 10, 18, 0, tzinfo=UTC8), "晚上6点整"),
            (datetime(2026, 12, 10, 23, 59, tzinfo=UTC8), "晚上11点59分"),
        ]
        for dt, spoken in time_cases:
            with self.subTest(dt=dt.isoformat()):
                self.assertEqual(self.fast_time.format_spoken_time(dt), spoken)

        with tempfile.TemporaryDirectory(prefix="ts_r47_sync_") as td:
            synced = pathlib.Path(td) / "synchronized"
            synced.write_text("", encoding="utf-8")
            with mock.patch.object(self.fast_time, "_TIMESYNC_FILE", synced):
                self.assertEqual(self.fast_time.build_reply("time", now=FIXED_UTC8), "现在是上午10点37分")
                self.assertEqual(self.fast_time.build_reply("date", now=FIXED_UTC8), "今天是12月10日，星期四")
                self.assertEqual(self.fast_time.build_reply("date_weekday", now=FIXED_UTC8), "今天是12月10日，星期四")
                self.assertEqual(self.fast_time.build_reply("date_year", now=FIXED_UTC8), "今天是2026年12月10日，星期四")
                self.assertEqual(self.fast_time.build_reply("year", now=FIXED_UTC8), "今年是2026年")
                self.assertEqual(self.fast_time.build_reply("weekday", now=FIXED_UTC8), "今天是星期四")
                self.assertEqual(
                    self.fast_time.build_reply("time_date", now=FIXED_UTC8),
                    "现在是上午10点37分，今天是12月10日，星期四",
                )
                with mock.patch.object(self.current_time, "get_current_lunar_date", return_value="二零二六年冬月初二"):
                    self.assertEqual(
                        self.fast_time.build_reply("lunar", now=self.fast_time._now()),
                        "今天是农历二零二六年冬月初二",
                    )

    def test_05_clock_unsynced_guard(self):
        with tempfile.TemporaryDirectory(prefix="ts_r47_unsync_") as td:
            missing_sync = pathlib.Path(td) / "synchronized"
            with mock.patch.object(self.fast_time, "_TIMESYNC_FILE", missing_sync):
                self.assertEqual(
                    self.fast_time.build_reply("time", now=FIXED_UTC8),
                    "系统时间还在同步中，请稍后再试",
                )
            synced = pathlib.Path(td) / "synchronized"
            synced.write_text("", encoding="utf-8")
            with mock.patch.object(self.fast_time, "_TIMESYNC_FILE", synced):
                stale_dt = datetime(1970, 1, 2, 11, 55, tzinfo=UTC8)
                self.assertEqual(
                    self.fast_time.build_reply("time", now=stale_dt),
                    "系统时间还在同步中，请稍后再试",
                )

    def test_06_handle_and_startToChat_direct_tts_skips_llm_and_dialogue(self):
        from core.handle import receiveAudioHandle
        from core.providers.tts.dto.dto import ContentType, SentenceType

        conn = _make_fake_conn()
        stt_calls = []
        sync_calls = []
        intent_calls = []
        submit_calls = []

        async def _fake_send_stt(c, txt, *, gen=None):
            stt_calls.append(txt)

        async def _fake_intent(c, txt):
            intent_calls.append(txt)
            return False

        conn.executor = types.SimpleNamespace(submit=lambda *a, **kw: submit_calls.append((a, kw)))
        payload = json.dumps({"speaker": "妈妈", "content": "你好小智，现在几点了？"}, ensure_ascii=False)

        with tempfile.TemporaryDirectory(prefix="ts_r47_e2e_") as td:
            synced = pathlib.Path(td) / "synchronized"
            synced.write_text("", encoding="utf-8")
            with (
                mock.patch.object(self.fast_time, "_TIMESYNC_FILE", synced),
                mock.patch.object(self.fast_time, "_now", return_value=FIXED_UTC8),
                mock.patch("core.handle.sendAudioHandle.send_stt_message", side_effect=_fake_send_stt),
                mock.patch.object(receiveAudioHandle, "handle_user_intent", side_effect=_fake_intent),
                mock.patch("core.agent.chat_history.sync", side_effect=lambda *a, **kw: sync_calls.append(a), create=True),
            ):
                asyncio.run(receiveAudioHandle.startToChat(conn, payload))

        self.assertEqual(stt_calls, ["你好小智，现在几点了？"])
        self.assertEqual(conn.dialogue.messages, [])
        self.assertEqual(sync_calls, [])
        self.assertEqual(intent_calls, [])
        self.assertEqual(submit_calls, [])
        self.assertEqual(conn.current_speaker, "妈妈")

        sid = conn.sentence_id
        self.assertNotEqual(sid, "old-sid")
        self.assertEqual(conn.turn_sids.get(sid), conn.turn_gen)
        self.assertEqual(conn.tts.stored_texts, [(sid, "现在是上午10点37分")])
        self.assertEqual(len(conn.tts.one_sentence_calls), 1)
        self.assertEqual(conn.tts.one_sentence_calls[0]["sentence_id"], sid)
        self.assertEqual(conn.tts.one_sentence_calls[0]["content_detail"], "现在是上午10点37分")

        queued = []
        while not conn.tts.tts_text_queue.empty():
            queued.append(conn.tts.tts_text_queue.get_nowait())
        self.assertEqual([m.sentence_type for m in queued], [SentenceType.FIRST, SentenceType.MIDDLE, SentenceType.LAST])
        self.assertEqual([m.sentence_id for m in queued], [sid, sid, sid])
        self.assertEqual(queued[1].content_type, ContentType.TEXT)
        self.assertEqual(queued[1].content_detail, "现在是上午10点37分")

    def test_07_abort_during_stt_and_fallbacks(self):
        from core.handle import receiveAudioHandle

        # 7a) Abort during send_stt_message must NOT enqueue TTS or fall through to LLM
        conn_abort = _make_fake_conn()
        submit_calls = []
        conn_abort.executor = types.SimpleNamespace(submit=lambda *a, **kw: submit_calls.append((a, kw)))

        async def _aborting_stt(c, _txt, *, gen=None):
            c.client_abort = True

        with tempfile.TemporaryDirectory(prefix="ts_r47_abort_") as td:
            synced = pathlib.Path(td) / "synchronized"
            synced.write_text("", encoding="utf-8")
            with (
                mock.patch.object(self.fast_time, "_TIMESYNC_FILE", synced),
                mock.patch.object(self.fast_time, "_now", return_value=FIXED_UTC8),
                mock.patch("core.handle.sendAudioHandle.send_stt_message", side_effect=_aborting_stt),
            ):
                ret = asyncio.run(self.fast_time.handle(conn_abort, "现在几点了"))
                self.assertIsNone(ret)
                asyncio.run(receiveAudioHandle.startToChat(conn_abort, "现在几点了"))

        self.assertTrue(conn_abort.tts.tts_text_queue.empty())
        self.assertEqual(conn_abort.tts.stored_texts, [])
        self.assertEqual(submit_calls, [])

        # 7b) Unready TTS returns original text unchanged and allows startToChat fallback
        conn_no_tts = _make_fake_conn(tts=None)
        conn_no_tts.tts = None
        fallback_stt = []
        fallback_submit = []
        conn_no_tts.executor = types.SimpleNamespace(submit=lambda *a, **kw: fallback_submit.append((a, kw)))
        speaker_json = json.dumps({"speaker": "爸爸", "content": "现在几点了"}, ensure_ascii=False)

        async def _ok_stt(c, txt, *, gen=None):
            fallback_stt.append(txt)

        async def _pass_intent(c, txt):
            return False

        with tempfile.TemporaryDirectory(prefix="ts_r47_notts_") as td:
            synced = pathlib.Path(td) / "synchronized"
            synced.write_text("", encoding="utf-8")
            with (
                mock.patch.object(self.fast_time, "_TIMESYNC_FILE", synced),
                mock.patch.object(self.fast_time, "_now", return_value=FIXED_UTC8),
                mock.patch.object(self.fast_time, "TTS_WAIT_SECONDS", 0.02),
                mock.patch("core.handle.sendAudioHandle.send_stt_message", side_effect=_ok_stt),
                mock.patch.object(receiveAudioHandle, "send_stt_message", side_effect=_ok_stt),
                mock.patch.object(receiveAudioHandle, "handle_user_intent", side_effect=_pass_intent),
            ):
                ret = asyncio.run(self.fast_time.handle(conn_no_tts, speaker_json))
                self.assertEqual(ret, speaker_json)
                asyncio.run(receiveAudioHandle.startToChat(conn_no_tts, speaker_json))

        self.assertEqual(fallback_stt, [speaker_json])
        self.assertEqual(len(fallback_submit), 1)

        # 7c) Non-matching speaker JSON preserves JSON intact
        conn_other = _make_fake_conn()
        other_json = json.dumps({"speaker": "宝宝", "content": "明天几点去上学"}, ensure_ascii=False)
        self.assertEqual(asyncio.run(self.fast_time.handle(conn_other, other_json)), other_json)
        bare_followup = "几点"
        self.assertEqual(asyncio.run(self.fast_time.handle(conn_other, bare_followup)), bare_followup)

        # 7d) Lunar failure returns None from build_reply and falls through from handle()
        with tempfile.TemporaryDirectory(prefix="ts_r47_lunar_") as td:
            synced = pathlib.Path(td) / "synchronized"
            synced.write_text("", encoding="utf-8")
            with (
                mock.patch.object(self.fast_time, "_TIMESYNC_FILE", synced),
                mock.patch.object(self.fast_time, "_now", return_value=FIXED_UTC8),
                mock.patch.object(self.current_time, "get_current_lunar_date", return_value="农历获取失败"),
            ):
                self.assertIsNone(self.fast_time.build_reply("lunar", now=FIXED_UTC8))
                self.assertEqual(asyncio.run(self.fast_time.handle(conn_other, "今天农历几号")), "今天农历几号")

    def test_08_resolve_reply_local_device_weather_and_fallbacks(self):
        ft = self.fast_time

        class _FakeProc:
            def __init__(self, rc, out_bytes):
                self.returncode = rc
                self._out = out_bytes

            async def communicate(self):
                return (self._out, b"")

            def kill(self):
                pass

            async def wait(self):
                return self.returncode

        async def _fake_exec_ok(*_a, **_kw):
            return _FakeProc(0, b"Volume: 0.45\n")

        async def _fake_exec_muted(*_a, **_kw):
            return _FakeProc(0, b"Volume: 0.30 [MUTED]\n")

        with mock.patch("asyncio.create_subprocess_exec", side_effect=_fake_exec_ok):
            self.assertEqual(asyncio.run(ft.resolve_reply("volume", now=FIXED_UTC8)), "当前音量是百分之45")
        with mock.patch("asyncio.create_subprocess_exec", side_effect=_fake_exec_muted):
            self.assertEqual(asyncio.run(ft.resolve_reply("volume", now=FIXED_UTC8)), "当前音量是百分之30，已静音")

        now_epoch = FIXED_UTC8.timestamp()
        alarm = {"id": 1, "kind": "alarm", "label": "起床", "at": now_epoch + 3600}
        mock_map = {
            "http://127.0.0.1:8090/api/alarms": {
                "ok": True,
                "volume": 75,
                "items": [
                    alarm,
                    {"id": 2, "kind": "timer", "label": "煮鸡蛋", "at": now_epoch + 150},
                ],
            },
            "http://127.0.0.1:8090/api/alarms?day=all": {"ok": True, "synced": True, "items": [alarm]},
            "http://127.0.0.1:8090/api/alarms?day=tomorrow": {"ok": True, "synced": True, "items": []},
            "http://127.0.0.1:8090/api/display": {
                "auto": True,
                "level": 68,
                "lux": 8.4,
                "sensor_ok": True,
            },
            "http://127.0.0.1:8090/api/network": {"ip": "192.168.50.229"},
            "http://127.0.0.1:8090/api/wifi": {"ok": True, "ssid": "HomeWiFi-5G", "signal": 88},
            "http://127.0.0.1:8091/api/music/status?omit_heavy=1": {
                "playing": True,
                "paused": False,
                "track": {"title": "晴天", "artist": "周杰伦"},
            },
            "http://127.0.0.1:8095/api/home/state": {
                "messages": {"unread": 2},
            },
            "http://127.0.0.1:8095/api/home/timer": {
                "ok": True, "timer": {"mode": "countdown", "phase": "running", "total": 300, "remaining": 185},
            },
            "http://127.0.0.1:8093/api/study": {"focus": {"phase": "focus", "remaining": 900}},
            "http://127.0.0.1:8095/api/home/weather": {
                "ok": True,
                "city": "苏州",
                "updated": now_epoch - 60,
                "now": {"temp": "-8", "feels": "-12", "humidity": "49"},
                "daily": [{"date": "2026-12-10", "min": "-15", "max": "-6", "sunrise": "07:46", "sunset": "17:05"}],
                "air": {"aqi": "33", "category": "优"},
            },
        }

        async def _fake_fetch(url, timeout=0.6):
            return mock_map.get(url)

        with (
            mock.patch.object(ft, "_fetch_json", side_effect=_fake_fetch),
            mock.patch.object(ft.time, "time", return_value=now_epoch),
        ):
            self.assertEqual(asyncio.run(ft.resolve_reply("alarm_volume", now=FIXED_UTC8)), "当前闹钟音量是百分之75")
            self.assertEqual(asyncio.run(ft.resolve_reply("brightness", now=FIXED_UTC8)), "当前屏幕亮度是百分之68，已开启自动亮度")
            self.assertEqual(asyncio.run(ft.resolve_reply("light_lux", now=FIXED_UTC8)), "当前环境光照度约8.4勒克斯")
            self.assertEqual(
                asyncio.run(ft.resolve_reply("weather_temp", now=FIXED_UTC8)),
                "苏州现在零下8度，体感零下12度，今天零下15度到零下6度",
            )
            self.assertEqual(asyncio.run(ft.resolve_reply("weather_humidity", now=FIXED_UTC8)), "苏州当前空气湿度百分之49")
            self.assertEqual(asyncio.run(ft.resolve_reply("weather_aqi", now=FIXED_UTC8)), "苏州当前空气质量优，空气质量指数33")
            self.assertEqual(asyncio.run(ft.resolve_reply("weather_sun", now=FIXED_UTC8)), "苏州今天7点46分日出，17点零5分日落")
            self.assertEqual(
                asyncio.run(ft.resolve_reply("timer_left", now=FIXED_UTC8)),
                "倒计时还剩3分5秒，煮鸡蛋还剩2分30秒",   # 2026-12-23 r108：几个倒计时同时在走就一起报
            )
            self.assertEqual(asyncio.run(ft.resolve_reply("timer_elapsed", now=FIXED_UTC8)), "倒计时已经过了1分55秒")
            self.assertEqual(asyncio.run(ft.resolve_reply("focus_left", now=FIXED_UTC8)), "专注还剩15分钟")
            self.assertEqual(asyncio.run(ft.resolve_reply("alarm_tomorrow", now=FIXED_UTC8)), "明天没有待响的闹钟")
            self.assertEqual(
                asyncio.run(ft.resolve_reply("next_alarm", now=FIXED_UTC8)),
                "当前设置了1个闹钟，最近一个是今天上午11点37分，内容是起床",
            )
            self.assertEqual(asyncio.run(ft.resolve_reply("unread_messages", now=FIXED_UTC8)), "当前有2条未读留言")
            self.assertEqual(asyncio.run(ft.resolve_reply("now_playing", now=FIXED_UTC8)), "当前正在播放周杰伦的晴天")
            self.assertEqual(asyncio.run(ft.resolve_reply("network_ip", now=FIXED_UTC8)), "设备当前局域网IP是192点168点50点229")
            self.assertEqual(asyncio.run(ft.resolve_reply("wifi_info", now=FIXED_UTC8)), "当前连接的Wi-Fi是HomeWiFi-5G，信号强度百分之88")

            weather = mock_map["http://127.0.0.1:8095/api/home/weather"]
            weather["air"] = {"aqi": 0, "category": "优"}
            self.assertEqual(asyncio.run(ft.resolve_reply("weather_aqi", now=FIXED_UTC8)), "苏州当前空气质量优，空气质量指数0")
            for invalid in (None, False, "null", "NaN", " -1 "):
                weather["air"] = {"aqi": invalid}
                self.assertIsNone(asyncio.run(ft.resolve_reply("weather_aqi", now=FIXED_UTC8)))
            weather["now"]["temp"] = "inf"
            self.assertIsNone(asyncio.run(ft.resolve_reply("weather_temp", now=FIXED_UTC8)))
            self.assertEqual(asyncio.run(ft.resolve_reply("weather_high", now=FIXED_UTC8)), "苏州今天最高气温零下6度")
            self.assertEqual(asyncio.run(ft.resolve_reply("weather_low", now=FIXED_UTC8)), "苏州今天最低气温零下15度")
            weather["daily"][0]["sunrise"] = "25:70"
            self.assertIsNone(asyncio.run(ft.resolve_reply("weather_sunrise", now=FIXED_UTC8)))
            self.assertEqual(asyncio.run(ft.resolve_reply("weather_sunset", now=FIXED_UTC8)), "苏州今天17点零5分日落")
            weather["now"]["humidity"] = 0
            self.assertEqual(asyncio.run(ft.resolve_reply("weather_humidity", now=FIXED_UTC8)), "苏州当前空气湿度百分之0")

            # One unavailable source must not yield an authoritative empty result.
            mock_map["http://127.0.0.1:8095/api/home/timer"] = None
            mock_map["http://127.0.0.1:8090/api/alarms"]["items"] = []
            self.assertIsNone(asyncio.run(ft.resolve_reply("timer_left", now=FIXED_UTC8)))

            # Stale weather (> 5400s) returns None for safe LLM fallback
            mock_map["http://127.0.0.1:8095/api/home/weather"]["updated"] = now_epoch - 6000
            self.assertIsNone(asyncio.run(ft.resolve_reply("weather_temp", now=FIXED_UTC8)))
            self.assertIsNone(asyncio.run(ft.resolve_reply("weather_sun", now=FIXED_UTC8)))

            # sensor_ok=False rejects light_lux safely
            mock_map["http://127.0.0.1:8090/api/display"]["sensor_ok"] = False
            self.assertIsNone(asyncio.run(ft.resolve_reply("light_lux", now=FIXED_UTC8)))

            # Paused / disconnected variants
            mock_map["http://127.0.0.1:8091/api/music/status?omit_heavy=1"] = {
                "playing": False, "paused": True, "track": {"title": "夜曲", "artist": ""},
            }
            self.assertEqual(asyncio.run(ft.resolve_reply("now_playing", now=FIXED_UTC8)), "音乐当前已暂停，上一首是夜曲")
            mock_map["http://127.0.0.1:8090/api/wifi"] = {"ok": True, "ssid": ""}
            self.assertEqual(asyncio.run(ft.resolve_reply("wifi_info", now=FIXED_UTC8)), "当前未连接Wi-Fi")

        # Hardware probes (thermal / meminfo / disk / uptime) & unreachable fallback
        with tempfile.TemporaryDirectory(prefix="ts_r47_hw_") as td:
            tp = pathlib.Path(td)
            z0 = tp / "thermal_zone0"
            z0.mkdir()
            (z0 / "type").write_text("cpu0-thermal\n", encoding="utf-8")
            (z0 / "temp").write_text("41200\n", encoding="utf-8")
            memp = tp / "meminfo"
            memp.write_text("MemTotal:        2097152 kB\nMemAvailable:     524288 kB\n", encoding="utf-8")
            upp = tp / "uptime"
            upp.write_text("90065.4 12345.0\n", encoding="utf-8")
            with (
                mock.patch.object(ft, "_THERMAL_ROOT", tp),
                mock.patch.object(ft, "_MEMINFO_PATH", memp),
                mock.patch.object(ft, "_UPTIME_PATH", upp),
                mock.patch("shutil.disk_usage", return_value=types.SimpleNamespace(total=8 * 1024**3, used=3 * 1024**3, free=5 * 1024**3)),
            ):
                self.assertEqual(asyncio.run(ft.resolve_reply("device_temp", now=FIXED_UTC8)), "当前设备CPU温度约41度")
                self.assertEqual(asyncio.run(ft.resolve_reply("device_mem", now=FIXED_UTC8)), "当前内存已用1.5G，还剩约512兆")
                self.assertEqual(asyncio.run(ft.resolve_reply("device_disk", now=FIXED_UTC8)), "本机存储总计8G，已用3G，还剩约5G")
                self.assertEqual(asyncio.run(ft.resolve_reply("device_uptime", now=FIXED_UTC8)), "设备已经连续运行1天1小时1分钟")

        conn_down = _make_fake_conn()
        with mock.patch.object(ft, "_fetch_json", return_value=None):
            self.assertEqual(asyncio.run(ft.handle(conn_down, "现在放的是什么歌")), "现在放的是什么歌")

    def test_09_interruption_during_local_lookup_does_not_reach_stt_tts_or_intent(self):
        from core.handle import receiveAudioHandle

        for old_reply in ("当前屏幕亮度是百分之68", None):
            with self.subTest(reply_available=bool(old_reply)):
                conn = _make_fake_conn()

                async def slow_reply(*_args, **_kwargs):
                    await asyncio.sleep(0)
                    self.turn_gen.bump(conn)
                    return old_reply

                with (
                    mock.patch.object(self.fast_time, "resolve_reply", side_effect=slow_reply),
                    mock.patch.object(receiveAudioHandle, "handle_user_intent", new_callable=mock.AsyncMock) as intent,
                    mock.patch("core.handle.sendAudioHandle.send_stt_message", new_callable=mock.AsyncMock) as stt,
                ):
                    asyncio.run(receiveAudioHandle.startToChat(conn, "现在屏幕亮度是多少"))

                stt.assert_not_awaited()
                intent.assert_not_awaited()
                self.assertTrue(conn.tts.tts_text_queue.empty())
                self.assertEqual(conn.sentence_id, "old-sid")
                self.assertEqual(conn.turn_sids, {})

    def test_10_new_turn_during_stt_does_not_start_old_playback(self):
        conn = _make_fake_conn()
        conn.session_id = "local-test"
        frames = []

        async def send(frame):
            frames.append(json.loads(frame))
            if frames[-1]["type"] == "stt":
                self.turn_gen.bump(conn)

        conn.websocket = types.SimpleNamespace(send=send)
        with mock.patch.object(self.fast_time, "resolve_reply", return_value="当前亮度百分之68"):
            self.assertIsNone(asyncio.run(self.fast_time.handle(conn, "现在屏幕亮度是多少")))
        self.assertEqual([f["type"] for f in frames], ["stt"])
        self.assertFalse(conn.client_is_speaking)
        self.assertTrue(conn.tts.tts_text_queue.empty())

    def test_11_new_turn_during_abort_of_previous_playback_discards_old_question(self):
        from core.handle import receiveAudioHandle

        conn = _make_fake_conn()
        conn.client_is_speaking = True
        conn.llm = None
        conn.clear_queues = lambda: None
        conn.session_id = "local-test"
        conn.clearSpeakStatus = mock.Mock()

        async def send(_frame):
            self.turn_gen.bump(conn)

        conn.websocket = types.SimpleNamespace(send=send)
        with (
            mock.patch("core.handle.abortHandle.reply_progress.cut"),
            mock.patch.object(self.fast_time, "handle", new_callable=mock.AsyncMock) as direct,
        ):
            asyncio.run(receiveAudioHandle.startToChat(conn, "现在屏幕亮度是多少"))
        direct.assert_not_awaited()
        conn.clearSpeakStatus.assert_not_called()


    def test_12_spoken_status_queries(self):
        cases = {
            "time": ["这会儿几点啦", "能告诉我现在几点钟了不"],
            "weekday": ["今儿个是礼拜几来着"],
            "date": ["今天是公历几月几号"],
            "lunar": ["小智，今天农历几月初几呀？"],
            "volume": ["现在音量开的是多少", "声音开到多少了"],
            "alarm_volume": ["闹铃的音量开了多少", "闹钟响铃的音量是多少呢"],
            "brightness": ["屏幕亮度开到多少了", "自动亮度现在开着没"],
            "light_lux": ["当前环境光读数是多少"],
            "device_temp": ["处理器现在多少度了", "这台机器现在热不热"],
            "weather_temp": ["外头现在多少度啦"],
            "weather_high": ["今天气温最高能到多少度"],
            "weather_low": ["今天最冷能到几度"],
            "weather_humidity": ["外头空气湿度有多高"],
            "weather_aqi": ["今天空气质量咋样"],
            "weather_sunrise": ["今儿个太阳几点升起"],
            "weather_sunset": ["今晚太阳啥时候落山"],
            "timer_left": ["倒计时离结束还有几分钟"],
            "timer_elapsed": ["计时器过了多久了"],
            "countdown_elapsed": ["倒计时已经走了多少时间"],
            "stopwatch_elapsed": ["秒表已经跑了多长时间了"],
            "focus_left": ["专注计时得多久才结束"],
            "next_alarm": ["闹铃下次几点响啊"],
            "alarm_today": ["我今天还有几个闹钟"],
            "alarm_tomorrow": ["明天设了几个闹铃"],
            "unread_messages": ["我有没有没读的消息"],
            "now_playing": ["我现在听的这首歌叫啥", "这首歌是谁演唱的"],
            "network_ip": ["你自己的 IP 地址是什么"],
            "wifi_info": ["Wi-Fi 现在信号怎么样"],
            "device_mem": ["系统现在剩多少运行内存"],
            "device_disk": ["设备磁盘总容量是多大"],
            "device_uptime": ["开机到现在有多久了"],
        }
        for expected, phrases in cases.items():
            for text in phrases:
                with self.subTest(text=text):
                    self.assertEqual(self.fast_time.classify(text, now=FIXED_UTC8), expected)
        self.assertEqual(self.fast_time.classify("这会儿北京时间几点", now=FIXED_UTC0), "time_beijing")

    def test_13_similar_questions_must_stay_in_chat(self):
        for text in (
            "计时器一共定了多长时间", "这次专注了多久", "专注还有多久开始",
            "有没有人听过我的留言", "谁给我留过言", "先念一下未读留言",
            "昨晚太阳几点下山的", "今天几点下山", "明天太阳几点升起",
            "今天苏州的空气质量怎么样", "今天是星期三吗",
            "今天最高温和最低温分别多少", "今儿湿度多少适合晾衣服",
            "闹铃下次几点响帮我取消", "把明天的闹钟设到七点", "我今天闹钟响过几次",
            "现在是几点用英语怎么说", "存储空间还剩多少才需要清理", "机器开机要多久",
            "自动调光打开了吗没有就打开", "音量开到百分之三十", "别告诉我屏幕亮度开到多少了",
            "手机音量开了多少", "这个 WiFi 有多少人在用", "这首歌的原唱是谁",
            "下一首歌是谁唱的", "倒计时再加几分钟", "那这个呢", "来着", "几点来着",
        ):
            with self.subTest(text=text):
                self.assertIsNone(self.fast_time.classify(text, now=FIXED_UTC8))

    def test_14_spoken_query_uses_original_turn_and_falls_back_with_original_text(self):
        ft = self.fast_time
        conn = _make_fake_conn()
        sentence = "小智，闹铃下次几点响啊？"
        payload = json.dumps({"speaker": "测试", "content": sentence}, ensure_ascii=False)
        with (
            mock.patch.object(ft, "resolve_reply", side_effect=[None, "下一个闹钟是明天七点"]) as resolve,
            mock.patch.object(ft, "_speak", return_value=True) as speak,
        ):
            self.assertEqual(asyncio.run(ft.handle(conn, payload)), payload)
            speak.assert_not_awaited()
            self.assertIsNone(asyncio.run(ft.handle(conn, payload)))
            self.assertEqual([c.args[0] for c in resolve.await_args_list], ["next_alarm", "next_alarm"])
            speak.assert_awaited_once_with(conn, sentence, "下一个闹钟是明天七点", conn.turn_gen)
            self.assertEqual(conn.dialogue.messages, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
