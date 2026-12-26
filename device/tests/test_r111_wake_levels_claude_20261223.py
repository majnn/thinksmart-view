#!/opt/thinksmart/client/current/.venv/bin/python
"""2026-12-23 Claude（r111）：喊得应、少误醒；灵敏度三档。

付总 12-23：「先看怎么搭配或者怎么设置能降低误唤醒，提高正常唤醒」；「识别灵敏度有 3 个选项。中间那个以后就是默认。
前面那个防误醒后面那个高灵敏」。

唤醒模型
- 有背景声时它的时钟会从头算，时间戳落后声音 1.5～4.5 秒：复核拿到的是背景声，好的叫声也被「中间断开」那条规则丢掉；
- 复核期间它继续听：误报后面紧跟着的一声不丢；
- 高灵敏：同一个模型用另一个音量再听一遍。

复核（本机识别模型）
- 看两眼：先看这个词，不像再看最后 2.4 秒，连同后来到的声音；
- 两个唤醒词互相认错时，以听到的字为准；
- 有背景声时「你好缪斯」的新写法（你好六哥、你好 news 斯……）；日常话（你好幼稚、你好六点了……）不算；
- 防误醒：写得含糊的，要两眼都一样。

三档是同一份数据：大屏设置、管理后台、程序都读 thinksmart_wakeword.py。

全部用假数据，不碰麦克风和在跑的服务。
"""
from __future__ import annotations

import __future__
import ast
import asyncio
import collections
import functools
import importlib
import importlib.util
import logging
from pathlib import Path
import re
import sys
import threading
import time
import types
import unittest
from unittest import mock

sys.dont_write_bytecode = True

DEV = Path(__file__).resolve().parent.parent
IS_REPO = (DEV / 'home' / 'thinksmart-home.py').is_file()
CLIENT = (DEV / 'xiaozhi-client') if IS_REPO else Path('/opt/thinksmart/client/current')
SYS_BIN = (DEV / 'system' / 'bin') if IS_REPO else Path('/usr/local/bin')
ADMIN_PY = (DEV / 'admin' / 'thinksmart-admin.py') if IS_REPO else Path('/usr/local/bin/thinksmart-admin.py')
ADMIN_WEB = (DEV / 'admin' / 'web') if IS_REPO else Path('/usr/local/share/thinksmart-admin')
APP_PY = CLIENT / 'thinksmart_client' / 'app.py'
for _p in (str(SYS_BIN), str(CLIENT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

try:
    import numpy as np
except ImportError:
    np = None

XZ, MU = '你好小智', '你好缪斯'
quiet = logging.getLogger('r111')
quiet.addHandler(logging.NullHandler())
quiet.propagate = False


def one(name, cls=None, **ns):
    """One function out of app.py on its own: the file around it needs the device's libraries."""
    body = ast.parse(APP_PY.read_text('utf-8')).body
    if cls:
        body = next(n for n in body if isinstance(n, ast.ClassDef) and n.name == cls).body
    node = next(n for n in body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name)
    node.decorator_list = []
    exec(compile(ast.Module([node], []), str(APP_PY), 'exec', __future__.annotations.compiler_flag), ns)
    return ns[name]


def recogniser():
    """thinksmart_client.wake_asr; its text rules work without numpy as well."""
    if np is not None:
        return importlib.import_module('thinksmart_client.wake_asr')
    with mock.patch.dict(sys.modules, {'numpy': types.ModuleType('numpy')}):
        return importlib.import_module('thinksmart_client.wake_asr')


W = recogniser()


def spotter_module():
    """kws.py with a stand-in for the speech library."""
    numpy = np
    if numpy is None:
        numpy = types.ModuleType('numpy')
        numpy.float32 = numpy.ndarray = float
    spec = importlib.util.spec_from_file_location('r111_kws', CLIENT / 'thinksmart_client' / 'kws.py')
    mod = importlib.util.module_from_spec(spec)
    with mock.patch.dict(sys.modules, {'sherpa_onnx': types.ModuleType('sherpa_onnx'), 'numpy': numpy}):
        spec.loader.exec_module(mod)
    return mod


class TimeStamps(unittest.TestCase):
    """The model's clock starts again in a room that is never quiet."""

    def setUp(self):
        self.ts = spotter_module().true_stamps

    def near(self, got, want):
        self.assertEqual(len(got), len(want))
        for a, b in zip(got, want):
            self.assertAlmostEqual(a, b, places=2)

    def test_a_call_in_a_quiet_room_stays_as_it_is(self):
        good = [0.40, 0.52, 0.72, 0.80, 1.00, 1.20, 1.40, 1.50]
        self.near(self.ts(good, 1.8), good)
        self.near(self.ts([], 5.0), [])
        self.near(self.ts(None, 5.0), [])

    def test_a_first_syllable_heard_at_the_restart_belongs_to_the_word(self):
        got = self.ts([0.00, 0.04, 1.20, 1.28, 1.48, 1.60, 1.84, 1.92], 2.2)
        self.near(got[:2], [0.90, 0.96])
        self.near(got[2:], [1.20, 1.28, 1.48, 1.60, 1.84, 1.92])

    def test_stamps_behind_the_sound_are_moved_to_it(self):
        got = self.ts([0.40, 0.52, 0.72, 0.80, 1.00, 1.20, 1.40, 1.50], 6.0)
        self.near([got[-1], got[-1] - got[0]], [5.7, 1.10])


class Ears(unittest.TestCase):
    """The wake word model: which hits it reports, and the second ear of 高灵敏."""

    BROKEN = [0.40, 0.52, 1.60, 1.70, 1.90, 2.10, 2.30, 2.40]      # more than a second of nothing inside the word
    WHOLE = [0.40, 0.52, 0.72, 0.80, 1.00, 1.20, 1.40, 1.50]

    def ears(self, hits, twin=False, second_look=True):
        """hits: {stream name: [(label, time stamps), ...]} for the next decode."""
        kws = spotter_module()
        k = object.__new__(kws.Kws)

        class Model:
            def is_ready(self, s):
                return bool(s.todo)

            def decode_stream(self, s):
                s.now = s.todo.pop(0)

            def get_result(self, s):
                return types.SimpleNamespace(keyword=s.now[0], timestamps=s.now[1])

            def reset_stream(self, s):
                s.resets += 1
        k._spotter = types.SimpleNamespace(**{n: getattr(Model(), n) for n in ('is_ready', 'decode_stream', 'reset_stream')})
        k._spotter.keyword_spotter = Model()
        mk = lambda n: types.SimpleNamespace(todo=list(hits.get(n, ())), now=('', []), resets=0, got=[])
        k._stream, k._twin = mk('one'), (mk('two') if twin else None)
        for s in (k._stream, k._twin):
            if s is not None:
                s.accept_waveform = lambda rate, w, s=s: s.got.append(w.copy() if hasattr(w, 'copy') else w)
        k._timeline, k._stream_t, k._twin_t, k._last_hit, k._last_hit_meta, k._gain = collections.deque(), 2.7, 2.7, -99.0, None, 1.0
        k._local_verify, k._looked_twice = second_look, kws.Kws._words_with_second_look(second_look)
        k.has_local_verifier = lambda: second_look
        return k

    def spot(self, k):
        hit = k._spot(k._stream)
        return (k._spot(k._twin, twin=True) or hit) if k._twin is not None else hit

    def test_with_a_second_look_the_pause_is_not_for_the_model_to_judge(self):
        self.assertEqual(self.spot(self.ears({'one': [(XZ, self.BROKEN)]})), XZ)
        self.assertIsNone(self.spot(self.ears({'one': [(XZ, self.BROKEN)]}, second_look=False)))
        self.assertIsNone(self.spot(self.ears({'one': [('小麦小麦', self.BROKEN)]})), '自定义唤醒词没有本机复核，还照旧')
        self.assertEqual(self.spot(self.ears({'one': [('小麦小麦', self.WHOLE)]})), '小麦小麦')

    def test_switched_on_for_one_word_only(self):
        kws = spotter_module()
        self.assertEqual(kws.Kws._words_with_second_look(True), {XZ, MU})
        self.assertEqual(kws.Kws._words_with_second_look(False), frozenset())
        self.assertEqual(kws.Kws._words_with_second_look({MU}), {MU})
        self.assertEqual(kws.Kws._words_with_second_look({'小麦小麦'}), frozenset())

    def test_what_one_ear_misses_the_other_reports_once(self):
        k = self.ears({'two': [(MU, self.WHOLE)]}, twin=True)
        self.assertEqual(self.spot(k), MU)
        self.assertEqual(k._last_hit_meta[1], 2.7, '时间戳对的是第二只耳朵自己的钟')
        k = self.ears({'one': [(MU, self.WHOLE)], 'two': [(MU, self.WHOLE)]}, twin=True)
        self.assertEqual(self.spot(k), MU)
        self.assertIsNone(self.spot(k))

    @unittest.skipIf(np is None, 'numpy missing')
    def test_the_second_ear_hears_another_volume(self):
        sound = np.full(1600, 0.01, np.float32)
        for gain_db, first, second in ((10, 3.162, 1.0), (0, 1.0, 3.162)):
            with self.subTest(gain_db=gain_db):
                k = self.ears({}, twin=True)
                k._gain, k._record_wave = 10 ** (gain_db / 20), lambda *_a: None
                k._hear(sound.copy(), 16000)
                self.assertAlmostEqual(float(k._stream.got[0].mean()) / 0.01, first, places=2)
                self.assertAlmostEqual(float(k._twin.got[0].mean()) / 0.01, second, places=2)


class WhatIsACall(unittest.TestCase):
    """The text decides. Everyday phrases must not wake at any level."""

    MUSE = ('你好六哥', '你好六叔', '你好六十', '你好缪司', '你好妙夫', '你好 use', '你好 news 斯', '你好 new 西', '你好没有斯的歌')
    NOT_MUSE = ('你好六点', '你好六月', '你好六个', '你好六年级', '你好六十岁', '你好六十四', '你好妙啊', '你好妙', '你好缪老师',
                '你好 new 四个', '你好 new', '你好没有事的', '六哥你好', '我六十了')
    XIAOZHI = ('你好小智', '你好小智今天天气怎么样', '你好夏智', '你好向志', '你好小计', '你好小 g', '你好小雪放一首歌')
    NOT_XIAOZHI = ('你好幼稚', '你好幼稚啊', '你好机智', '你好理智', '你好同志', '你好志愿者', '你好精致', '你好小啊', '你好小哦', '你好小舅',
                   '你好小春', '你好小狗', '你好小朋友', '你好小姐姐', '你好小子', '你好小心')
    SAID_AT_HOME = (
        '你好可爱', '你好聪明', '你好厉害', '你好无聊', '你好小气', '你好漂亮', '你好没意思', '你好有意思啊', '你好没礼貌', '你好没有耐心',
        '你好像没有事', '你好久没来了', '你好好写字', '你好好吃饭', '你好好听话', '你好意思吗', '你好歹', '你好司机', '你好师傅', '你好秘书',
        '你好庙会', '你好有事吗', '你好没事吧', '你好没时间', '你好密室', '您好您的快递', '你好请问是谁', '你好我找小明', '哈喽大家好',
        'hello everyone', 'hello miss wang', 'hello music', '你好上海', '你好周三', '你好星期四', '你好爷爷', '你好奶奶', '你好呀', '你好啊',
        '早上好小朋友', '不好意思', '好不好', '好小子', '妈妈你好美', '你好乖啊', '你好棒啊', '你好狮子', '你好橘子', '你好校长')

    def setUp(self):
        self.av = W.AsrVerifier('/none')

    def test_the_new_spellings_of_muse(self):
        for text in self.MUSE:
            self.assertTrue(W.judge_muse(text)[0], text)
        for text in self.NOT_MUSE:
            self.assertFalse(W.judge_muse(text)[0], text)

    def test_the_first_syllable_of_the_name_counts(self):
        from thinksmart_client import wake_verify
        m = wake_verify.Matcher(['n ǐ h ǎo x iǎo zh ì @你好小智'])
        for text in self.XIAOZHI:
            self.assertTrue(W.judge_xiaozhi(text, m)[0], text)
        for text in self.NOT_XIAOZHI:
            self.assertFalse(W.judge_xiaozhi(text, m)[0], text)
        self.assertTrue(W.judge_xiaozhi('你好小雪', m)[0])
        self.assertFalse(W.judge_xiaozhi('你好小雪', m, sure=True)[0], '防误醒：雪离智太远')
        self.assertTrue(W.judge_xiaozhi('你好小计', m, sure=True)[0])

    def test_what_people_say_at_home_never_wakes(self):
        for text in (*self.SAID_AT_HOME, *self.NOT_XIAOZHI, *self.NOT_MUSE):
            for label in (XZ, MU):
                for strict in (2, 1, 0):
                    self.assertEqual(self.av._which(text, label, (XZ, MU), strict)[0], '', f'{text} {label} {strict}')


class TwoLooks(unittest.TestCase):
    """AsrVerifier.look with a recogniser that says what the test wrote."""

    def look(self, label, *texts, later=True, **kw):
        av = W.AsrVerifier('/none')
        self.seen = []

        def transcribe(audio, meta=None):
            self.seen.append((len(audio), meta))
            av.last_ms = 100
            return texts[len(self.seen) - 1]
        av.transcribe = transcribe
        got = av.look(label, [0.0] * 100, ('ts', 2.0), later=(lambda: ([0.0] * 160, ('ts', 2.1))) if later else None, **kw)
        self.ms = av.last_ms
        return got

    def test_a_clear_call_needs_one_look(self):
        self.assertEqual(self.look(XZ, '你好小智')[0], XZ)
        self.assertEqual((self.seen, self.ms), ([(100, ('ts', 2.0))], 100))

    def test_the_second_look_takes_the_last_seconds_with_the_newest_sound(self):
        word, why, text = self.look(XZ, '电视里在说话', '你好小智')
        self.assertEqual((word, text), (XZ, '你好小智'))
        self.assertTrue(why.endswith('_2'), why)
        self.assertEqual((self.seen, self.ms), ([(100, ('ts', 2.0)), (160, None)], 200))

    def test_nothing_new_to_look_at(self):
        av = W.AsrVerifier('/none')
        av.transcribe = mock.Mock(return_value='电视里在说话')
        self.assertEqual(av.look(XZ, [0.0] * 100, None)[0], '')
        self.assertEqual(av.transcribe.call_count, 1, '没有时间戳又没有新声音，第二遍还是同一段')

    def test_careful_mode_wants_a_blurred_name_twice(self):
        self.assertEqual(self.look(MU, '你好六哥', '你好没有时间', strict=2)[:2], ('', 'asr_far_miu_once'))
        self.assertEqual(self.look(MU, '你好六哥', '你好六叔', strict=2)[0], MU)
        self.assertEqual(self.look(MU, '你好六哥', strict=1)[0], MU)
        self.assertEqual(self.look(MU, '你好缪斯', strict=2)[0], MU, '写得清楚的，一眼就够')
        self.assertEqual(self.look(XZ, '你好小计', '放学了', strict=2)[0], '')
        self.assertEqual(self.look(XZ, '你好小智', strict=2)[0], XZ)

    def test_the_weakest_spelling_is_checked_twice_by_default(self):
        self.assertEqual(self.look(MU, '你好迷思', '你好迷思想', strict=1)[0], '')
        self.assertEqual(self.look(MU, '你好迷思', '你好米斯', strict=1)[0], MU)
        self.assertEqual(self.look(MU, '你好迷思', strict=0)[0], MU)

    def test_the_words_said_decide_which_of_the_two_it_was(self):
        self.assertEqual(self.look(XZ, '你好缪斯')[0], MU)
        self.assertEqual(self.look(MU, '你好小智')[0], XZ)
        self.assertEqual(self.look(XZ, '你好缪斯', '你好缪斯', words=(XZ,))[0], '', '没开的唤醒词不算')
        self.assertEqual(self.look(XZ, '你好六哥', '你好六哥', strict=1)[0], '', '含糊的，只认模型报的那个词')
        self.assertEqual(self.look(XZ, '你好六哥', strict=0)[0], MU)

    def test_check_still_answers_yes_or_no(self):
        av = W.AsrVerifier('/none')
        av.transcribe = lambda *_a: '你好小智'
        self.assertEqual(av.check(XZ, [0.0] * 100)[0], True)

    def test_the_journal_gets_a_few_characters_of_each_look(self):
        s = W.short('你好' + '说' * 40 + ' / ' + '你好' + '唱' * 40)
        self.assertEqual([len(x) for x in s.split(' / ')], [W.LOG_CHARS + 1] * 2)

    @unittest.skipIf(np is None, 'numpy missing')
    def test_a_first_time_stamp_that_is_off_does_not_stretch_the_window(self):
        audio = np.zeros(16000 * 6, np.float32)
        good = len(W.window(audio, ([3.9, 4.0, 4.2, 4.3, 4.5, 4.6, 4.8, 5.0], 5.6)))
        off = len(W.window(audio, ([0.5, 0.6, 4.2, 4.3, 4.5, 4.6, 4.8, 5.0], 5.6)))
        self.assertLess(off - good, 0.6 * 16000)


class WhileLooking(unittest.IsolatedAsyncioTestCase):
    """A second look takes 0.3 s and more. What is said meanwhile counts."""

    B = [[float(i)] * 480 for i in range(12)]       # microphone blocks of 30 ms

    def client(self, answers, more=()):
        asked, c = [], types.SimpleNamespace(_wake_more=collections.deque(more, maxlen=3), cfg={})

        def check(_kws, sound, label, meta, later=None):
            asked.append((label, len(sound), meta))
            return answers[len(asked) - 1], 'why'
        c._local_wake_check = check
        c._append_verify_tail = lambda audio, _b, meta, since=None: (audio, meta)
        c._with_more_sound = lambda audio, _b, meta, since, by: (audio, meta)
        after = one('_blocks_after')
        kws = types.SimpleNamespace(clear_refractory=mock.Mock(), hold_refractory=mock.Mock(), last_local_heard='')
        look = one('_second_look', 'Client', asyncio=asyncio, functools=functools, time=time, log=quiet, _blocks_after=after)
        return c, kws, asked, functools.partial(look, c, kws)

    async def test_a_call_right_behind_a_false_alarm(self):
        c, kws, asked, look = self.client(['', MU], [(MU, [0.0] * 70, 'm2', self.B[4])])
        backlog = collections.deque(self.B)
        word, _why, sound = await look(XZ, [0.0] * 50, 'm1', backlog)
        self.assertEqual((word, len(sound)), (MU, 70))
        self.assertEqual(asked, [(XZ, 50, 'm1'), (MU, 70, 'm2')])
        self.assertEqual(list(backlog), self.B[5:], '问题从真正那一声后面开始')
        self.assertIsNone(c._wake_more, '应答以后不再接着听唤醒词')
        kws.hold_refractory.assert_called_once()

    async def test_nothing_was_said(self):
        c, kws, asked, look = self.client([''])
        backlog = collections.deque(self.B)
        self.assertEqual((await look(XZ, [0.0] * 50, 'm1', backlog))[0], '')
        self.assertEqual((len(asked), len(backlog)), (1, 12))
        kws.hold_refractory.assert_not_called()

    async def test_answered_at_once(self):
        _c, _kws, asked, look = self.client([XZ], [(MU, [0.0] * 70, 'm2', self.B[4])])
        backlog = collections.deque(self.B)
        self.assertEqual((await look(XZ, [0.0] * 50, 'm1', backlog))[0], XZ)
        self.assertEqual((len(asked), len(backlog)), (1, 12), '后面那声是同一句话里的，问题一个字不丢')

    def mic(self, hit, **kw):
        kws = types.SimpleNamespace(feed=mock.Mock(return_value=hit), recent=lambda: [0.5], last_hit_meta=lambda: 'meta',
                                    clear_refractory=mock.Mock(), reset=mock.Mock())
        c = types.SimpleNamespace(
            kws=kws, _kws_obj=kws, _kws_is_native=False, audio=types.SimpleNamespace(want_mic_level=False), remote_mic=None, uploading=False,
            vad_ended=False, state='idle', backlog=None, _verifying_wake=1, _kws_paused=False, cfg={}, ring=None, verifier=None,
            muse_voice=types.SimpleNamespace(), loop=types.SimpleNamespace(call_soon_threadsafe=mock.Mock()), _wake_more=None)
        for k, v in kw.items():
            setattr(c, k, v)
        return c, kws

    def test_the_model_goes_on_listening_during_a_look(self):
        src = APP_PY.read_text('utf-8')
        body = src[src.index('        more = getattr(self, \'_wake_more\', None)      # r111'):]
        body = body[:body.index('        backlog = self.backlog\n')]
        code = 'def step(self, kws, block, wake_block, wake_energy_sq):\n' + body + '        return hit, self._kws_paused\n'
        ns = {'time': time, 'log': quiet, 'assistant': None}
        exec(compile(code, 'on_block', 'exec'), ns)
        c, kws = self.mic(MU)
        self.assertEqual(ns['step'](c, kws, 'b', 'b', 0), (None, True), '没有本机复核时照旧停着')
        kws.feed.assert_not_called()
        c, kws = self.mic(MU, _wake_more=collections.deque(maxlen=3))
        self.assertEqual(ns['step'](c, kws, 'block-9', 'b', 0), (None, False), '不另起一次唤醒')
        self.assertEqual(list(c._wake_more), [(MU, [0.5], 'meta', 'block-9')])
        kws.clear_refractory.assert_called_once()
        c, kws = self.mic(MU, _wake_more=collections.deque(maxlen=3), uploading=True)
        self.assertEqual(ns['step'](c, kws, 'b', 'b', 0), (None, True), '正在录问题时不听唤醒词')

    def test_blocks_behind_one(self):
        after = one('_blocks_after')
        self.assertEqual(after(self.B, None), self.B)
        self.assertEqual(after(self.B, self.B[9]), self.B[10:])
        self.assertEqual(after(self.B, [9.0] * 480), self.B, '不在里面（已经挤掉了）就是全部')

    def test_the_second_try_waits_for_the_end_of_the_word_but_not_for_long(self):
        ns = {'time': time, '_blocks_after': one('_blocks_after')}
        wait = one('_with_more_sound', 'Client', **ns)
        got = []
        c = types.SimpleNamespace(_append_verify_tail=lambda *a: got.append(a) or 'x')
        backlog = collections.deque(self.B[:2])
        threading.Timer(0.06, lambda: backlog.extend([[0.0] * 480] * 20)).start()
        t0 = time.monotonic()
        self.assertEqual(wait(c, 'audio', backlog, 'meta', None, t0 + 2.0), 'x')
        self.assertLess(time.monotonic() - t0, 1.0)
        self.assertEqual(got[0][3:], (0.45, None))
        t0 = time.monotonic()
        wait(c, 'audio', collections.deque(), 'meta', None, t0 + 0.1)
        self.assertLess(time.monotonic() - t0, 0.6, '麦克风没有新声音也不会一直等')

    def test_the_program_uses_it_everywhere(self):
        src = APP_PY.read_text('utf-8')
        self.assertEqual(src.count('await self._second_look('), 3)
        self.assertEqual(src.count(' = _build_kws(') + src.count('_build_kws, cfg'), 4, '四处建模型都按同一套设置')
        self.assertEqual(len(re.findall(r'\bKws\(', src)), 1)


class Levels(unittest.TestCase):
    """灵敏度三档：防误醒、默认、高灵敏。"""

    def setUp(self):
        spec = importlib.util.spec_from_file_location('r111_wakeword', SYS_BIN / 'thinksmart_wakeword.py')
        self.words = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.words)

    def test_the_middle_one_is_the_default(self):
        from thinksmart_client import config
        lv = self.words.WAKE_LEVELS
        self.assertEqual([x['name'] for x in lv], ['防误醒', '默认', '高灵敏'])
        self.assertEqual({k: config.DEFAULTS[k] for k in lv[1]['set']}, lv[1]['set'], '新装的机器一开始就是默认这一档')
        for x in lv:
            self.assertEqual(set(x['set']), {'kws_threshold', 'kws_gain_db', 'kws_score', 'kws_paths'})
            self.assertEqual(self.words.wake_level(x['set']['kws_threshold']), x)
            self.assertGreater(x['set']['kws_threshold'], x['above'])

    def test_the_program_follows_the_choice(self):
        from thinksmart_client import assistant
        for thr, level, strict in ((0.45, 'strict', 2), (0.35, 'strict', 2), (0.31, 'strict', 2), (0.30, 'default', 1), (0.25, 'default', 1),
                                   (0.20, 'default', 1), (0.19, 'high', 0), (0.16, 'high', 0), (0.10, 'high', 0)):
            cfg = {'kws_threshold': thr}
            self.assertEqual((assistant.wake_level(cfg), assistant.wake_strictness(cfg)), (level, strict), thr)
        for cfg in (None, {}, {'kws_threshold': None}, {'kws_threshold': 'x'}):
            self.assertEqual(assistant.wake_level(cfg), 'default', cfg)
        v = assistant.view({'wake_words': [assistant.PRESETS[0][0]], 'kws_threshold': 0.16})
        self.assertEqual((v['wake_level'], [x['id'] for x in v['wake_levels']]), ('high', ['strict', 'default', 'high']))

    def test_the_second_ear_is_for_the_last_choice(self):
        made = []
        from thinksmart_client import assistant
        build = one('_build_kws', assistant=assistant, Kws=lambda *a, **k: made.append((a, k)))
        for x in self.words.WAKE_LEVELS:
            build({**x['set'], 'wake_local_verify': True}, 'dir', ['line'], 8, True)
        self.assertEqual([k['twin'] for _a, k in made], [False, False, True])
        self.assertEqual([set(k['local_verify']) for _a, k in made], [{XZ, MU}] * 3)

    def test_the_screen_reads_the_same_list(self):
        js = (CLIENT / 'web' / 'v2' / 'settings.js').read_text('utf-8')
        self.assertIn('data-c="thr-preset"', js)
        self.assertIn('wakeLevels().map(l =>', js)
        self.assertIn("change('assistant', { ...lv.set }", js)
        self.assertNotIn('平衡推荐', js)
        self.assertNotRegex(js, r'data-v="0\.\d+"')

    def test_the_admin_page_reads_the_same_list(self):
        html = (ADMIN_WEB / 'index.html').read_text('utf-8')
        for bit in ('id="wkLevels"', 'id="wkThreshold"', '...wkLevelExtras(),', 'data-wklv='):
            self.assertIn(bit, html)
        self.assertRegex(html, r'id="wkThreshold"[^>]*dir="rtl"')
        self.assertIn("'wake_levels': list(getattr(_ts_wk, 'WAKE_LEVELS', ()))", ADMIN_PY.read_text('utf-8'))
        for name in ('防误醒', '高灵敏'):
            self.assertNotIn(f'>{name}<', html, '名字只写在一个地方')


if __name__ == '__main__':
    unittest.main()
