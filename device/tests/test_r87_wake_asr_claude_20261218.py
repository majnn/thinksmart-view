#!/opt/thinksmart/client/current/.venv/bin/python
"""r87 (Claude, 2026-12-18): the second look at 你好缪斯 is a real offline recogniser on this device.

User 2026-12-18: 你好缪斯 woke the screen far too often, and calls were still missed; the wake must
never leave the device. The wake word model (kws-zh, 3.3M) keeps catching the phrase; its hit
window is now transcribed by Paraformer-zh-small (int8, sherpa-onnx, models/asr-verify) and the
text is matched by sound (wake_asr.judge_muse). Until the recogniser is loaded, or if it is
missing, the old check (kws.Kws.verify_local_hit) still runs.

- judge_muse wakes for 你好缪斯 as the recogniser writes it (缪斯 / 谬斯 / 妙斯 / 慕斯 / Muse ...) and
  turns away look-alikes (秘书, 密室, 迷失, 木偶, 母子, 牧师, 牛市) and ordinary sentences;
- the window follows the keyword's time stamps and falls back to the last 2.4 s;
- AsrVerifier loads once in the background, decodes one window at a time and pads it;
- the client uses it for every local check once it is ready, falls back otherwise, logs only a
  few characters, and never reaches for the network;
- on the device: the model loads and judges silence as nothing heard, quickly.
"""
from __future__ import annotations

import ast
import os
from pathlib import Path
import sys
import threading
import time
import types
import unittest
from unittest import mock

sys.dont_write_bytecode = True

TESTS_DIR = Path(__file__).resolve().parent
DEV_DIR = TESTS_DIR.parent
IS_REPO = (DEV_DIR / 'home' / 'thinksmart-home.py').is_file()
CLIENT_ROOT = (
    (DEV_DIR / 'xiaozhi-client') if IS_REPO
    else (Path('/opt/thinksmart/client/1.0.0-self') if Path('/opt/thinksmart/client/1.0.0-self').is_dir()
          else Path('/opt/thinksmart/client/current'))
)
PKG = CLIENT_ROOT / 'thinksmart_client'
if str(CLIENT_ROOT) not in sys.path:
    sys.path.insert(0, str(CLIENT_ROOT))

try:
    import numpy as np
except ImportError:   # the Mac checkout has no numpy: the pure text rules still run
    np = None


def _load_wake_asr():
    if np is not None:
        from thinksmart_client import wake_asr as mod
        return mod
    # no numpy here: import with a throwaway stub that does not stay in sys.modules (repo lint rule)
    import importlib
    with mock.patch.dict(sys.modules, {'numpy': types.ModuleType('numpy')}):
        return importlib.import_module('thinksmart_client.wake_asr')


wake_asr = _load_wake_asr()


WAKE = [
    '你好缪斯', '你好，缪斯。', '你好， 缪斯。', '你好谬斯', '你好缪思', '你好妙斯', '你好妙思', '你好谋斯',
    '你好慕斯', '你好木斯', '你好穆斯', '你好呀缪斯', '你好缪斯帮我看看任务进度', '你好缪斯，今天天气怎么样？',
    '好缪斯', '您好缪斯', '嗨缪斯', '哈喽缪斯', '你好 muse.', '你好muse', 'hello muse', '你好，Muse，帮我看看',
    '你好 news', '你好 news 帮我', '你好 moser', '你好 musit work', '你好 muws 帮我', '你好 user', '你好 mosn\'t',
    'neo news', '你好 mu 斯', '你好六思', '你好幼思帮我看', '你好又思', '你好有思提醒我吧',
]
NOT_WAKE = [
    '', '嗯', '你好', '缪斯', 'muse', '你好秘书', '你好密室', '你好迷失', '你好木偶', '你好母子', '你好牧师', '你好牛市',
    '你好老师', '你好小智', '你好没有思路', '你好没有', '我说咱们要不对我说我呢', '那个慕斯蛋糕好吃吗',
    '缪斯是希腊神话里的女神', '木丝做的手工很好看', '他说这个音乐很有意思', '你好护士', '你好客是吧', '你好那个死',
    '当然话说这个你好没有', 'music', '你好 music', 'news', '今天的 news', '你好 guess', '你好 loser', '你好 mi 室',
    '母子俩一起去买菜', '你好就是', '你好刘氏', '你好名字', '你好没有四个', '你好的有四个',
    '你好有思路', '你好有思想啊', '你好六十岁', '你好有事吗', '我有思路了',
]
# r88 (12-18): 你好米思 and 你好没有事 moved out of NOT_WAKE on purpose. That is how the user's own
# 你好缪斯 comes out from a metre away (see test_r88_wake_far_claude_20261218.py).
# r111 (12-23): 你好六十 as well: 41 recorded calls with a fan or the television running were written like that.


class JudgeMuseTest(unittest.TestCase):
    def test_wakes(self):
        for text in WAKE:
            with self.subTest(text=text):
                ok, why = wake_asr.judge_muse(text)
                self.assertTrue(ok, f'{text!r} -> {why}')
                self.assertTrue(why.startswith('asr_'))

    def test_turns_away(self):
        for text in NOT_WAKE:
            with self.subTest(text=text):
                ok, why = wake_asr.judge_muse(text)
                self.assertFalse(ok, f'{text!r} -> {why}')

    def test_short_log_text(self):
        self.assertEqual(wake_asr.short(''), '-')
        self.assertEqual(wake_asr.short('你好 缪斯'), '你好 缪斯')
        long = '我说咱们要不对我说我呢今天晚上吃什么好呢'
        self.assertEqual(wake_asr.short(long), long[:wake_asr.LOG_CHARS] + '…')


@unittest.skipIf(np is None, 'numpy missing')
class WindowTest(unittest.TestCase):
    def test_window_follows_time_stamps(self):
        audio = np.arange(48000, dtype=np.float32)          # 3 s; the hit came at stream time 10.0
        ts, st = [8.6, 8.8, 9.0, 9.2, 9.4], 10.0
        w = wake_asr.window(audio, (ts, st))
        start = 48000 - int((st - ts[0] + wake_asr.LEAD) * 16000)
        end = 48000 - int((st - ts[-1] - wake_asr.TAIL) * 16000)
        self.assertEqual(int(w[0]), start)
        self.assertEqual(len(w), end - start)

    def test_window_falls_back_to_the_last_seconds(self):
        audio = np.zeros(64000, dtype=np.float32)
        for meta in (None, ([], 1.0), ([1.0, 2.0], 0.5), ([2.0, 1.0], 3.0), (['x', 1.0], 2.0), ([1.0], 1.2)):
            with self.subTest(meta=meta):
                self.assertEqual(len(wake_asr.window(audio, meta)), int(wake_asr.FALLBACK * 16000))
        # a very short keyword span still keeps the lead-in and the tail around it
        w = wake_asr.window(audio, ([1.0, 1.02], 1.05))
        self.assertEqual(len(w), int((1.05 - 1.0 + wake_asr.LEAD) * 16000))
        # audio shorter than half a second: the whole buffer
        self.assertEqual(len(wake_asr.window(np.zeros(4000, np.float32), ([0.1, 0.2], 0.25))), 4000)

    def test_level_and_silence(self):
        quiet = (np.sin(np.arange(16000) / 5.0) * 0.003).astype(np.float32)
        out = wake_asr._level(quiet)
        self.assertLessEqual(float(np.max(np.abs(out))), 0.98)
        self.assertGreater(float(np.max(np.abs(out))), 0.05)
        self.assertEqual(float(np.max(np.abs(wake_asr._level(np.zeros(800, np.float32))))), 0.0)


class _FakeStream:
    def __init__(self, owner):
        self.owner = owner
        self.result = types.SimpleNamespace(text='')
        self.n = 0

    def accept_waveform(self, rate, wav):
        assert rate == 16000
        self.n += len(wav)
        self.owner.fed.append(len(wav))


class _FakeRec:
    text = '你好，缪斯。'

    def __init__(self):
        self.fed = []
        self.busy = 0
        self.max_busy = 0

    def create_stream(self):
        return _FakeStream(self)

    def decode_stream(self, st):
        self.busy += 1
        self.max_busy = max(self.max_busy, self.busy)
        time.sleep(0.01)
        st.result.text = self.text if st.n > 9000 else ''
        self.busy -= 1


@unittest.skipIf(np is None, 'numpy missing')
class AsrVerifierTest(unittest.TestCase):
    def _loaded(self, text='你好，缪斯。'):
        made = []

        def from_paraformer(**kw):
            made.append(kw)
            rec = _FakeRec()
            rec.text = text
            return rec

        fake = types.ModuleType('sherpa_onnx')
        fake.OfflineRecognizer = types.SimpleNamespace(from_paraformer=from_paraformer)
        av = wake_asr.AsrVerifier('/fake/asr-verify', threads=2)
        with mock.patch.dict(sys.modules, {'sherpa_onnx': fake}):
            av.start()
            for _ in range(200):
                if av.ready():
                    break
                time.sleep(0.01)
        self.assertTrue(av.ready())
        self.assertEqual(made[0]['num_threads'], 2)
        self.assertTrue(made[0]['paraformer'].endswith('model.int8.onnx'))
        return av

    def test_not_loaded_raises_for_the_fallback(self):
        av = wake_asr.AsrVerifier('/fake/asr-verify')
        self.assertFalse(av.ready())
        with self.assertRaises(RuntimeError):
            av.check('你好缪斯', np.zeros(16000, np.float32))

    def test_load_failure_is_final(self):
        fake = types.ModuleType('sherpa_onnx')

        def broken(**kw):
            raise RuntimeError('bad model')
        fake.OfflineRecognizer = types.SimpleNamespace(from_paraformer=broken)
        av = wake_asr.AsrVerifier('/fake/asr-verify')
        with mock.patch.dict(sys.modules, {'sherpa_onnx': fake}):
            av.start()
            for _ in range(200):
                if not av._loading:
                    break
                time.sleep(0.01)
        self.assertFalse(av.ready())
        self.assertTrue(av._failed)
        av.start()                       # no second attempt
        self.assertFalse(av._loading)

    def test_check_pads_and_judges(self):
        av = self._loaded()
        audio = (np.sin(np.arange(24000) / 7.0) * 0.05).astype(np.float32)
        ok, why, text = av.check('你好缪斯', audio, ([0.2, 0.4, 0.6, 0.8, 1.0], 1.4))
        self.assertTrue(ok, why)
        self.assertEqual(text, '你好，缪斯。')
        fed = av._rec.fed[-1]
        self.assertEqual(fed, wake_asr.PAD_HEAD + len(wake_asr.window(audio, ([0.2, 0.4, 0.6, 0.8, 1.0], 1.4))) + wake_asr.PAD_TAIL)
        self.assertGreaterEqual(av.last_ms, 0)

    def test_check_turns_away_other_speech(self):
        av = self._loaded('我说咱们要不对我说我呢')
        ok, why, _ = av.check('你好缪斯', np.full(24000, 0.05, np.float32))
        self.assertFalse(ok)
        self.assertEqual(why, 'asr_other')

    def test_xiaozhi_label(self):
        av = self._loaded('你好，小智。')
        self.assertTrue(av.check('你好小智', np.full(24000, 0.05, np.float32))[0])
        av._rec.text = '你好小芝麻'
        self.assertFalse(av.check('你好小智', np.full(24000, 0.05, np.float32))[0])
        av._rec.text = ''
        self.assertFalse(av.check('你好小智', np.full(24000, 0.05, np.float32))[0])

    def test_one_decode_at_a_time(self):
        av = self._loaded()
        audio = np.full(24000, 0.05, np.float32)
        th = [threading.Thread(target=av.check, args=('你好缪斯', audio)) for _ in range(4)]
        for t in th:
            t.start()
        for t in th:
            t.join(5)
        self.assertEqual(av._rec.max_busy, 1)

    def test_model_dir(self):
        with mock.patch.object(Path, 'is_file', return_value=False):
            self.assertIsNone(wake_asr.model_dir('/opt/x'))
        with mock.patch.object(Path, 'is_file', return_value=True):
            self.assertEqual(wake_asr.model_dir('/opt/x'), Path('/opt/x/models/asr-verify'))


def _method_src(name):
    src = (PKG / 'app.py').read_text(encoding='utf-8')
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == 'Client':
            for item in node.body:
                if isinstance(item, ast.FunctionDef) and item.name == name:
                    return ast.get_source_segment(src, item)
    raise AssertionError(f'Client.{name} not found')


class ClientWiringTest(unittest.TestCase):
    def setUp(self):
        self.src = (PKG / 'app.py').read_text(encoding='utf-8')

    def test_every_local_check_goes_through_the_helper(self):
        self.assertNotIn('kws_obj.verify_local_hit, verify_audio', self.src)
        # r111: the three places (trial call, during a reply, idle) share one second look
        self.assertEqual(self.src.count('self._local_wake_check, kws_obj, '), 1)
        self.assertEqual(self.src.count('await self._second_look('), 3)
        self.assertIn('or self._asr_ready(label)', self.src)
        self.assertIn('self.asr_verify = wake_asr.AsrVerifier(asr_dir) if asr_dir is not None else None', self.src)
        self.assertEqual(self.src.count('self._maybe_start_asr(cfg, eff_words)'), 3)

    def test_nothing_leaves_the_device(self):
        mod = (PKG / 'wake_asr.py').read_text(encoding='utf-8')
        for bad in ('urllib', 'requests', 'aiohttp', 'socket', 'http://', 'https://', 'hub_http'):
            self.assertNotIn(bad, mod.split('"""', 2)[-1], bad)

    def _client_ns(self):
        ns = {'log': mock.Mock(), 'wake_asr': wake_asr, 'assistant': mock.Mock()}
        code = '\n'.join(_method_src(n) for n in ('_asr_ready', '_local_wake_check', '_maybe_start_asr'))
        code = '\n'.join(line[4:] if line.startswith('    ') else line for line in code.splitlines())
        exec(compile(code, 'app_methods', 'exec'), ns)
        return ns

    def test_helper_prefers_the_recogniser_and_falls_back(self):
        ns = self._client_ns()

        class Fake:
            _asr_ready = ns['_asr_ready']
            _local_wake_check = ns['_local_wake_check']

            def _local_strict_level(self):
                return 1

            def _words_on(self):
                return frozenset({'你好小智', '你好缪斯'})

        kws_obj = types.SimpleNamespace(last_local_heard='', verify_local_hit=mock.Mock(return_value=(False, 'mu_reject')))
        cli = Fake()
        cli.asr_verify = None
        self.assertEqual(cli._local_wake_check(kws_obj, 'A', '你好缪斯', 'M'), ('', 'mu_reject'))
        kws_obj.verify_local_hit.assert_called_once_with('A', '你好缪斯', 'M', 1)

        av = mock.Mock()
        av.ready.return_value = True
        av.supports.return_value = True
        av.look.return_value = ('你好缪斯', 'asr_name', '你好，缪斯。')
        av.last_ms = 180
        cli.asr_verify = av
        kws_obj.verify_local_hit.reset_mock()
        self.assertEqual(cli._local_wake_check(kws_obj, 'A', '你好缪斯', 'M'), ('你好缪斯', 'asr_name'))
        kws_obj.verify_local_hit.assert_not_called()
        self.assertEqual(kws_obj.last_local_heard, '"你好，缪斯。" 180 ms')

        av.look.side_effect = RuntimeError('boom')
        self.assertEqual(cli._local_wake_check(kws_obj, 'A', '你好缪斯', 'M'), ('', 'mu_reject'))
        av.ready.return_value = False
        av.look.side_effect = None
        av.look.reset_mock()
        cli._local_wake_check(kws_obj, 'A', '你好缪斯', 'M')
        av.look.assert_not_called()

    def test_loading_starts_only_for_a_checked_wake_word(self):
        ns = self._client_ns()
        assistant = ns['assistant']
        assistant.label_of.side_effect = lambda w: w.split('@')[-1]

        class Fake:
            _maybe_start_asr = ns['_maybe_start_asr']
        cli = Fake()
        cli.asr_verify = mock.Mock()
        assistant.local_verify_labels.return_value = frozenset({'你好缪斯'})
        cli._maybe_start_asr({}, ['n ǐ h ǎo x iǎo zh ì @你好小智'])
        cli.asr_verify.start.assert_not_called()
        cli._maybe_start_asr({}, ['n ǐ h ǎo x iǎo zh ì @你好小智', 'n ǐ h ǎo m iù s ī @你好缪斯'])
        cli.asr_verify.start.assert_called_once()
        assistant.local_verify_labels.return_value = frozenset()
        cli.asr_verify.start.reset_mock()
        cli._maybe_start_asr({}, ['n ǐ h ǎo m iù s ī @你好缪斯'])
        cli.asr_verify.start.assert_not_called()
        cli.asr_verify = None
        cli._maybe_start_asr({}, ['n ǐ h ǎo m iù s ī @你好缪斯'])   # no model: nothing to do


@unittest.skipIf(np is None, 'numpy missing')
class DeviceModelTest(unittest.TestCase):
    def test_real_model_hears_nothing_in_silence(self):
        mdir = wake_asr.model_dir(CLIENT_ROOT)
        if mdir is None or IS_REPO:
            self.skipTest('model not installed here')
        try:
            import sherpa_onnx  # noqa: F401
        except ImportError:
            self.skipTest('sherpa_onnx missing')
        av = wake_asr.AsrVerifier(mdir, threads=2)
        av.start()
        for _ in range(900):
            if av.ready() or av._failed:
                break
            time.sleep(0.1)
        self.assertTrue(av.ready(), 'model did not load in 90 s')
        rng = np.random.default_rng(1)
        hiss = (rng.standard_normal(24000) * 1e-4).astype(np.float32)
        t0 = time.monotonic()
        ok, why, text = av.check('你好缪斯', hiss, None)
        self.assertLess(time.monotonic() - t0, 3.0)
        self.assertFalse(ok, (why, text))


if __name__ == '__main__':
    unittest.main()
