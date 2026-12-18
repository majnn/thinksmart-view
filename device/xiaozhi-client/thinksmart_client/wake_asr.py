"""Second look at a wake word hit with a real offline speech recogniser, on this device only.

r87 (2026-12-18). The wake word model (kws.py, kws-zh 3.3M) is tuned to catch 你好缪斯 easily, so
it also fires on everyday talk: about 45 times in one evening of family conversation on 12-17.
The old second look decoded the hit again with that same tiny model and judged the pinyin by
hand-written rules. It was wrong both ways: it let through hits where it heard nothing at all
("short_unclear", dismissed by hand within seconds at noon on 12-17) and it turned away real calls
it misheard (你好别死 / 你好不一思 / 你好那个死, each followed by a retry).

Here the hit window (about 1.5 s) is transcribed by Paraformer-zh-small (int8, 82 MB, sherpa-onnx
asr-models release "sherpa-onnx-paraformer-zh-small-2024-03-09"): about 0.2 s on four A53 cores,
about 140 MB of memory, loaded once in the background. The text is then matched by sound
(toneless pinyin, pinyin.txt): the name must be 缪 / 谬 / 妙 / 谋 (miu, miao, mou) or 慕 / 木 /
穆 (mu) followed by 斯-like s/z/c/sh + i, right after a greeting (你好, 您好, 哈喽, 嗨, hello), or the
English word Muse. 秘书, 密室, 迷失, 木偶, 母子, 牛市 and ordinary sentences are turned away.

r88 (2026-12-18): from a metre or more the user's own voice came out as 你好 miss / mise / mills, 你好名死 /
命斯 or 你好没有事 / 没有四, and 26 of 38 real calls were turned away. Those forms now count too, but only
right after a whole 你好 / 您好 / 哈喽 / hello (not 好 / 还 alone); 没有X only when nothing follows it,
and miss after an English hello only when it ends there (English lessons: "Hello, Miss Wang").

User rule (2026-12-18): 唤醒不要离开设备. Nothing here talks to the network; the audio and the
text stay in this process. Only a few characters of the text go to the journal, for tuning.

Without the model directory (ROOT/models/asr-verify: model.int8.onnx + tokens.txt), or while it is
still loading after a start, callers fall back to kws.Kws.verify_local_hit.
"""
from __future__ import annotations

import logging
import pathlib
import re
import threading
import time

import numpy as np

from . import wake_verify

log = logging.getLogger(__name__)

MODEL_DIRNAME = 'asr-verify'
THREADS = 4             # decoding a 1.5 s window: ~0.2 s with 4 threads, ~0.3 s with 2
LEAD = 0.50             # seconds kept before the first keyword token (its time stamp comes late)
TAIL = 0.45             # and after the last one (the last syllable goes on after its token)
FALLBACK = 2.4          # without time stamps: the last seconds before the hit
PAD_HEAD = 4000         # samples of silence before (0.25 s) and after (0.4 s) the window
PAD_TAIL = 6400
LEVEL = 0.1             # loudest 100 ms brought to this RMS ...
MAX_GAIN = 31.6         # ... with at most +30 dB, peaks kept under 0.95
LOG_CHARS = 16          # characters of the recognised text written to the journal

MUSE_LABEL = '你好缪斯'
XIAOZHI_LABEL = '你好小智'
_NAME1_STRONG = frozenset({'miu', 'miao', 'mou'})
_NAME1_SOFT = frozenset({'mu', 'liu', 'you'})    # 慕斯; from across the room the m fades: 六思 / 幼思 / 又思 / 有思
_SI_WORDS = frozenset({'xiang', 'lu', 'kao', 'wei', 'suo', 'xu'})   # 思想 / 思路 / 思考 / 思维 / 思索 / 思绪: real words
_NAME2 = frozenset({'si', 'zi', 'ci', 'shi'})
_GREET_SYL = frozenset({'hao', 'ha', 'hai', 'hei'})   # 你好 / 您好 / 哈喽 / 嗨 / 嘿, as heard before the name
_GREET_EN = frozenset({'hello', 'hi', 'hey', 'hallo', 'halo', 'nihao', 'neo'})
# A spoken English "Muse" comes out as news / muws / moser / musit / user ... (r87 corpus, 你好 + Muse
# from 13 voices); only taken right after a greeting, and never these real words.
_MUSE_EN = frozenset({'muse', 'muses', 'mews', 'muze', 'moose', 'user', 'users'})
_MUSE_EN_RE = re.compile(r'^(?:m[uo]o?|mew|miu|n[eu])w?[szc]')
_EN_NOT_MUSE = frozenset({'music', 'musics', 'musical', 'museum', 'moss', 'most', 'mostly', 'necessary', 'neck'})
_TOKEN_RE = re.compile(r'[a-zA-Z]+|[一-鿿]')
# r88 (12-18): the user's own 你好缪斯 from 1-3 m away came out as 你好 miss / mise / milse / mills /
# milws / mil 斯, 你好名死 / 命斯 and 你好没有事 / 没有四 / 没有死 (26 of 38 calls turned away,
# journal 08:19-08:41). These looser forms count only right after a whole 你好 / 您好 / 哈喽 / hello.
_GREET_PAIRS = frozenset({('ni', 'hao'), ('nin', 'hao'), ('ha', 'lou'), ('ha', 'luo')})
_FILLER_CHARS = frozenset('啊呀哇啦')
_MI_EN_RE = re.compile(r'^mi[lwu]{0,2}[aeiou]?[sz]{1,2}e?$')     # miss / mise / milse / mills / milws
_M_EN_HEAD_RE = re.compile(r'^m[iu][lwu]{0,2}$')                 # mil / miu / mu ... with 斯 after it
_NAME1_MI = frozenset({'mi', 'ming', 'min'})                      # 名死 / 命斯 / 米斯, never 名字 / 密室 / 迷失
_MEIYOU_END = frozenset({'si', 'shi'})                            # 没有事 / 没有四, nothing after it


def model_dir(root) -> pathlib.Path | None:
    p = pathlib.Path(root) / 'models' / MODEL_DIRNAME
    if (p / 'model.int8.onnx').is_file() and (p / 'tokens.txt').is_file():
        return p
    return None


def window(audio, hit_meta=None):
    """The stretch of the hit audio that holds the wake word (stream time stamps from Kws)."""
    arr = np.asarray(audio, dtype=np.float32)
    n = len(arr)
    if hit_meta and len(hit_meta) == 2:
        ts, st = hit_meta
        try:
            ts = [float(x) for x in (ts or ())]
            st = float(st)
        except (TypeError, ValueError):
            ts, st = [], 0.0
        if len(ts) >= 2 and st >= ts[-1] >= ts[0]:
            e = n - int(max(0.0, st - ts[-1] - TAIL) * 16000)
            s = max(0, n - int((st - ts[0] + LEAD) * 16000))
            if e - s >= 8000:
                return arr[s:e]
    return arr[-int(FALLBACK * 16000):]


def _level(seg):
    if len(seg) == 0:
        return seg
    win = [float(np.sqrt(np.mean(seg[i:i + 1600] ** 2))) for i in range(0, max(1, len(seg) - 1599), 800)]
    loud = max(win) if win else 0.0
    peak = float(np.max(np.abs(seg)))
    if not np.isfinite(loud) or not np.isfinite(peak) or peak <= 1e-6:
        return np.zeros_like(seg)
    gain = min(LEVEL / max(loud, 1e-6), MAX_GAIN, 0.95 / peak)
    return np.clip(seg * gain, -0.98, 0.98).astype(np.float32)


def _tokens(text):
    """[(token, toneless pinyin or lowercase English word)] for Chinese characters and Latin words."""
    out = []
    for tok in _TOKEN_RE.findall(text or ''):
        if tok.isascii():
            out.append((tok, tok.lower()))
        else:
            py = wake_verify.pinyin(tok)
            out.append((tok, py[0] if py else None))
    return out


def _muse_like(word):
    return word in _MUSE_EN or (word not in _EN_NOT_MUSE and bool(_MUSE_EN_RE.match(word)))


def judge_muse(text):
    """(wake?, why) for what the recogniser heard in a 你好缪斯 hit window."""
    toks = _tokens(text)
    if not toks:
        return False, 'asr_nothing'
    sy = [p for _t, p in toks]

    def greeted(i):
        # a greeting right before the name: 你好 / 您好 / 好 (start cut off) / 哈喽 / hello; one filler allowed
        for j in range(i - 1, max(-1, i - 4), -1):
            if sy[j] in _GREET_SYL or sy[j] in _GREET_EN:
                return True
        return False

    def greeted_whole(i):
        # r88: the whole greeting right before the name (one 啊 / 呀 allowed): 'zh' for 你好 / 您好 / 哈喽,
        # 'en' for hello / hi / hey, None otherwise
        j = i - 1
        if j >= 0 and toks[j][0] in _FILLER_CHARS:
            j -= 1
        if j >= 0 and toks[j][0].isascii():
            return 'en' if sy[j] in _GREET_EN else None
        if j >= 1 and not toks[j - 1][0].isascii() and (sy[j - 1], sy[j]) in _GREET_PAIRS:
            return 'zh'
        return None

    for i, (t, p) in enumerate(toks):
        if t.isascii() and _muse_like(p):
            if greeted(i):
                return True, 'asr_muse_en'
            continue
        if i + 1 >= len(sy) or sy[i + 1] not in _NAME2:
            continue
        if p in _NAME1_STRONG and greeted(i):
            return True, 'asr_name'
        if (p in _NAME1_SOFT and sy[i + 1] == 'si' and toks[i + 1][0] != '四' and greeted(i)
                and (i + 2 >= len(sy) or sy[i + 2] not in _SI_WORDS)
                and not (p == 'you' and i > 0 and sy[i - 1] == 'mei')):      # 没有四个 / 没有思路
            return True, 'asr_name_mu' if p == 'mu' else 'asr_name_far'
    # r88: only when none of the forms above matched, the far-voice forms (whole greeting required)
    n = len(sy)
    for i, (t, p) in enumerate(toks):
        g = greeted_whole(i) if p else None
        if not g:
            continue
        nxt = sy[i + 1] if i + 1 < n else None
        if t.isascii():
            # after an English hello it has to end there: English lessons say "Hello, Miss Wang"
            ends = g == 'zh' or i + 1 == n or (nxt == 'si' and i + 2 == n)
            if ends and p not in _EN_NOT_MUSE and (_MI_EN_RE.match(p) or (_M_EN_HEAD_RE.match(p) and nxt == 'si')):
                return True, 'asr_far_en'
        elif p in _NAME1_MI and nxt == 'si' and (i + 2 >= n or sy[i + 2] not in _SI_WORDS):
            return True, 'asr_far_mi'
        elif g == 'zh' and p == 'mei' and i + 3 == n and nxt == 'you' and sy[i + 2] in _MEIYOU_END:
            return True, 'asr_far_meiyou'      # 没有事的 / 没有四个 / 没有时间 still turned away
    if any(p in _GREET_SYL for p in sy[:3]) and len(sy) <= 4:
        return False, 'asr_greeting_other'
    return False, 'asr_other'


class AsrVerifier:
    """Loads the recogniser once in the background; check() is thread safe (one decode at a time)."""

    def __init__(self, mdir, threads=THREADS):
        self.dir = pathlib.Path(mdir)
        self.threads = int(threads)
        self._rec = None
        self._lock = threading.Lock()
        self._loading = False
        self._failed = False
        self.last_text = ''
        self.last_ms = 0
        self._xz = None
        self._custom_specs: tuple[str, ...] = ()
        self._custom_matcher = None

    def set_wake_words(self, wake_words) -> None:
        specs = tuple(str(w).strip() for w in (wake_words or ()) if str(w).strip())
        if specs != self._custom_specs:
            self._custom_specs = specs
            self._custom_matcher = wake_verify.Matcher(list(specs)) if specs else None

    def start(self):
        """Begin loading (about 10 s on this device) unless loaded, loading or failed."""
        if self._rec is not None or self._loading or self._failed:
            return
        self._loading = True
        threading.Thread(target=self._load, name='wake-asr-load', daemon=True).start()

    def _load(self):
        t0 = time.monotonic()
        try:
            import sherpa_onnx
            rec = sherpa_onnx.OfflineRecognizer.from_paraformer(
                paraformer=str(self.dir / 'model.int8.onnx'),
                tokens=str(self.dir / 'tokens.txt'),
                num_threads=self.threads,
                decoding_method='greedy_search',
                provider='cpu',
            )
            st = rec.create_stream()
            st.accept_waveform(16000, np.zeros(8000, np.float32))
            rec.decode_stream(st)
            self._rec = rec
            log.info('wake asr ready: %s in %.1f s', self.dir.name, time.monotonic() - t0)
        except Exception as exc:
            self._failed = True
            log.warning('wake asr unavailable (%s): %s', self.dir, exc)
        finally:
            self._loading = False

    def ready(self) -> bool:
        return self._rec is not None

    def supports(self, label) -> bool:
        if label in (MUSE_LABEL, XIAOZHI_LABEL):
            return True
        if self._custom_matcher is not None and label:
            return any('\u4e00' <= ch <= '\u9fff' for ch in str(label))
        return False

    def transcribe(self, audio, hit_meta=None) -> str:
        rec = self._rec
        if rec is None:
            raise RuntimeError('wake asr not loaded')
        seg = _level(window(audio, hit_meta))
        wav = np.concatenate([np.zeros(PAD_HEAD, np.float32), seg, np.zeros(PAD_TAIL, np.float32)])
        t0 = time.monotonic()
        with self._lock:
            st = rec.create_stream()
            st.accept_waveform(16000, wav)
            rec.decode_stream(st)
            text = str(st.result.text or '').strip()
        self.last_ms = round((time.monotonic() - t0) * 1000)
        self.last_text = text
        return text

    def check(self, label, audio, hit_meta=None):
        """(wake?, why, text). Raises when not loaded; the caller then uses the old check."""
        text = self.transcribe(audio, hit_meta)
        if label == MUSE_LABEL:
            ok, why = judge_muse(text)
        elif label == XIAOZHI_LABEL:
            if self._xz is None:
                self._xz = wake_verify.Matcher(['n ǐ h ǎo x iǎo zh ì @你好小智'])
            ok, why = self._xz.judge(text, expected_label=XIAOZHI_LABEL)
            ok = bool(ok) and wake_verify.label_matches(XIAOZHI_LABEL, why) and why not in ('unclear', 'empty')
            why = f'asr_{why}'.replace(' ', '_')
        elif self._custom_matcher is not None:
            ok, why = self._custom_matcher.judge(text, expected_label=label)
            ok = bool(ok) and wake_verify.label_matches(label, why) and why not in ('unclear', 'empty')
            why = f'asr_{why}'.replace(' ', '_')
        else:
            return True, 'asr_other_label', text
        return ok, why, text


def short(text) -> str:
    """What the journal gets of the recognised text."""
    s = re.sub(r'\s+', ' ', str(text or '')).strip()
    return (s[:LOG_CHARS] + '…') if len(s) > LOG_CHARS else (s or '-')
