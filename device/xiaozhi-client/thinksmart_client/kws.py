"""Wake word spotting with sherpa-onnx (open vocabulary: keywords are written as pinyin tokens)."""
from __future__ import annotations
import collections
import logging
import math
import pathlib
import tempfile
import threading
import time
import unicodedata

import numpy as np
import sherpa_onnx

log = logging.getLogger(__name__)

_MODEL_TOKENS: dict[str, frozenset[str]] = {}
_LOCAL_RECOGNIZERS: dict[str, tuple[threading.Lock, object]] = {}
_LOCAL_REC_LOCK = threading.Lock()
# Updating settings must not wait for native model construction under _LOCAL_REC_LOCK.
_LOCAL_WARM_LOCK = threading.Lock()
_LOCAL_REC_WARMING: set[str] = set()
# r109: once wake_asr does the second look, these recognisers (23 MB each) are only its fallback: they leave
# memory and are loaded again if a check really needs them (five seconds, once; it has not failed yet).
_LOCAL_AT_REST = False
_EN_VETO_POOL = None
_EN_VETO_POOL_LOCK = threading.Lock()


def _get_en_veto_pool():
    global _EN_VETO_POOL
    if _EN_VETO_POOL is not None:
        return _EN_VETO_POOL
    with _EN_VETO_POOL_LOCK:
        if _EN_VETO_POOL is None:
            import concurrent.futures
            _EN_VETO_POOL = concurrent.futures.ThreadPoolExecutor(
                max_workers=1, thread_name_prefix='kws-en-veto',
            )
    return _EN_VETO_POOL
_HPF_ALPHA = 0.985
_HPF_BLK = 64
if hasattr(np, 'arange') and hasattr(np, 'zeros'):
    _HPF_DECAY = (_HPF_ALPHA ** np.arange(1, _HPF_BLK + 1, dtype=np.float32)).astype(np.float32)
    _HPF_MAT = np.zeros((_HPF_BLK, _HPF_BLK), dtype=np.float32)
    for _r in range(_HPF_BLK):
        _HPF_MAT[_r, :_r + 1] = (_HPF_ALPHA ** np.arange(_r, -1, -1, dtype=np.float32))
else:
    _HPF_DECAY = None
    _HPF_MAT = None

_INITIALS = frozenset(('zh', 'ch', 'sh', 'b', 'p', 'm', 'f', 'd', 't', 'n', 'l', 'g', 'k', 'h', 'j', 'q', 'x', 'r', 'z', 'c', 's', 'y', 'w'))
_STRIP_TONE_MAP = str.maketrans('āáǎàēéěèīíǐìōóǒòūúǔùǖǘǚǜńǹ', 'aaaaeeeeiiiioooouuuuüüüünn')
_XZ_BAD_FOLLOW_ANY = frozenset({('p', 'iao'), ('t', 'iao'), ('zh', 'u'), ('z', 'uo')})
# r106: what this small model writes for a real 智 besides zhì / zhè / shì (a fifth of the r87 test calls)
_XZ_NEAR = frozenset({('j', 'un'), ('j', 'u'), ('x', 'u'), ('d', 'ui'), ('l', 'ü')})
_XZ_BAD_FOLLOW_TONE1 = frozenset({('sh', 'i'), ('j', 'ia'), ('y', 'uan'), ('j', 'in'), ('ch', 'u'), ('m', 'a'), ('l', 'iao')})
# 缪 as the small model hears it alone (miù / mòu / mù / mò / miào) and split in two (méi + yǒu);
# 斯 is s/z/sh/c + the apical i (sh/c only after a clear m-, so 牛市 stays out; tone rules below).
# r65, from what the verifier really decoded on ~3000 synthetic clips (see test_r65).
_MU_FINALS = frozenset({'iu', 'iou', 'ou', 'u', 'o', 'iao', 'ao'})
_MU_SPLIT_HEAD_EXT = frozenset({'en', 'e', 'in', 'u', 'o'})
_MU_NEAR_M_FINALS = frozenset({'ian', 'ie', 'in', 'ing', 'i'})
_MU_LABIAL_BRIDGE = frozenset({('w', 'o'), ('w', 'u'), ('', 'o'), ('', 'u')})
_MU_YISI_BAD_FOLLOW = frozenset({
    ('m', 'a'), ('b', 'a'), ('', 'a'), ('n', 'e'), ('d', 'e'), ('m', 'e'),
    ('y', 'a'), ('l', 'a'), ('sh', 'uo'), ('zh', 'e'), ('n', 'a'),
    ('w', 'en'), ('y', 'ao'), ('q', 'u'), ('l', 'ai'),
})
_MU_EN_GLIDES = frozenset({'Y', 'IY0', 'IY1', 'IY2'})
_MU_EN_VOWELS = frozenset({'UW0', 'UW1', 'UW2', 'UH0', 'UH1', 'UH2'})
_MU_EN_CODAS = frozenset({'Z', 'S', 'ZH', 'SH'})
_MU_EN_BAD_FOLLOW_V = frozenset({'IH0', 'IH1', 'IH2', 'AH0', 'AH1', 'AH2'})
_MU_EN_BAD_FOLLOW_C = frozenset({'K', 'G', 'NG'})
_MU_EN_MUSEUM_V = frozenset({'IY0', 'IY1', 'IY2'})
_LOCAL_VERIFIED_LABELS = frozenset({'你好小智', '你好缪斯'})


def _load_model_tokens(model_dir: str) -> frozenset[str] | None:
    cached = _MODEL_TOKENS.get(model_dir)
    if cached is not None:
        return cached
    tok_path = pathlib.Path(model_dir) / 'tokens.txt'
    if not tok_path.is_file():
        return None
    toks: set[str] = set()
    for line in tok_path.read_text(encoding='utf-8').splitlines():
        s = line.strip()
        if not s:
            continue
        tok = s.split()[0]
        if tok and not tok.startswith('<') and not tok.startswith('#'):
            toks.add(tok)
    res = frozenset(toks)
    _MODEL_TOKENS[model_dir] = res
    return res


def model_supports_en_phones(model_dir: str) -> bool:
    """Return True when the KWS model vocabulary includes English CMU phones (zh-en transducer)."""
    toks = _load_model_tokens(str(model_dir))
    return bool(toks and 'M' in toks and 'UW1' in toks and 'Z' in toks)


def _find_en_veto_dir(model_dir: str) -> str:
    """Locate sibling bilingual zh-en model used only to veto English-speech false wakes on zh-only primary."""
    if not model_dir or model_supports_en_phones(model_dir):
        return ''
    cand = pathlib.Path(model_dir).parent / 'kws-zh-en'
    if all((cand / fn).is_file() for fn in ('encoder.onnx', 'decoder.onnx', 'joiner.onnx', 'tokens.txt')):
        s = str(cand)
        if model_supports_en_phones(s):
            return s
    return ''

REFRACTORY = 2.0  # seconds after a hit during which the same speech can't wake again
# Feed the model 40 ms at a time with one thread (onnxruntime's worker threads spin while waiting:
# two threads + a decode every 20 ms cost ~1.7 cores idle on this device). It decodes only once it
# has a whole chunk, so smaller batches cost little; with 100 ms the wake word was reported ~40 ms
# later on average (eval: 398 -> 361 ms after the end of the word)
BATCH = 640
# Decoding costs ~37% of a core; in a quiet room skip it. Speech starts the decoder again
# together with the quiet audio just before it (PREROLL batches, ~0.1 s), so the start of the wake
# word isn't lost.
QUIET_RMS = 10 ** (-50 / 20)
_QUIET_ENERGY_SQ = QUIET_RMS * QUIET_RMS
PREROLL = 4
# Batches (1 s) to keep decoding after the sound stops. The model needs ~0.5 s after a keyword
# to report it; with 0.5 s a quietly spoken wake word (-48 dBFS) was often reported only when the
# next sound started the decoder again (21 of 250 hits; 1 with 1 s; eval/wake)
HANGOVER = 25
RECENT = 3.0  # seconds of audio kept for a second look at a hit (wake_verify.py)

# Token-level continuity guard rejects cross-phrase accidental hits like "你好，这个小制作..."
_MAX_HARD_GAP_S = 0.85
_SPEECH_GAP_CHECK_S = 0.62
_GAP_MARGIN_HEAD_S = 0.14
_GAP_MARGIN_TAIL_S = 0.10
_GAP_SPEECH_RATIO = 0.22
_GAP_SPEECH_FLOOR = 0.006


# [Claude r111] sherpa-onnx starts its clock again whenever ~1.5 s pass without a piece of a wake word. In a room that is
# never quiet (fan, television) the stream runs on, and its time stamps are then 1.5-4.5 s behind the sound: the second look
# was handed background instead of the word. After such a restart the first syllable is also "heard" at once, at 0.00 / 0.04,
# long before the word: the continuity guard took that for a pause and threw good calls away (1 of 5 with a fan running).
_CLOCK_BEHIND_S = 1.0      # a hit is reported 0.1-0.6 s after the last piece of the word; more: the clock was restarted
_HIT_AFTER_S = 0.30        # ... and then this much is assumed
_FIRST_AT_ONCE_S = 0.08
_TWIN_GAIN = 10 ** (10 / 20)      # the second ear's volume when the first one listens without a gain


def true_stamps(timestamps, stream_t) -> list[float]:
    """Token time stamps on the same clock as stream_t (seconds of sound given to the stream so far)."""
    ts = [float(t) for t in (timestamps or ())]
    if not ts:
        return ts
    if len(ts) >= 6 and ts[1] <= _FIRST_AT_ONCE_S and ts[2] - ts[1] > _SPEECH_GAP_CHECK_S:
        ts[0], ts[1] = ts[2] - 0.30, ts[2] - 0.24        # where a first syllable spoken at normal speed would be
    behind = float(stream_t) - ts[-1]
    if behind > _CLOCK_BEHIND_S:
        ts = [t + behind - _HIT_AFTER_S for t in ts]
    return ts


def _apply_gain(arr, gain: float, *, in_place: bool = False):
    if gain == 1.0 or len(arr) == 0:
        return arr
    peak = float(np.max(np.abs(arr)))
    eff = min(gain, 0.98 / peak) if peak > 1e-6 else gain
    if in_place:
        np.multiply(arr, eff, out=arr)
        return arr
    return arr * eff


def _hpf_stateless(wave, alpha: float = _HPF_ALPHA):
    arr = np.asarray(wave, dtype=np.float32)
    n = len(arr)
    if n <= 1:
        return arr
    diff = np.empty(n, dtype=np.float32)
    diff[0] = arr[0]
    diff[1:] = arr[1:] - arr[:-1]
    if _HPF_MAT is None:
        out = np.empty(n, dtype=np.float32)
        py = 0.0
        for i in range(n):
            py = float(diff[i]) + alpha * py
            out[i] = py
        return out
    out = np.empty(n, dtype=np.float32)
    py = 0.0
    pos = 0
    while pos + _HPF_BLK <= n:
        blk = _HPF_MAT @ diff[pos:pos + _HPF_BLK]
        if py:
            blk = blk + (py * _HPF_DECAY)
        out[pos:pos + _HPF_BLK] = blk
        py = float(blk[-1])
        pos += _HPF_BLK
    rem = n - pos
    if rem:
        blk = _HPF_MAT[:rem, :rem] @ diff[pos:]
        if py:
            blk = blk + (py * _HPF_DECAY[:rem])
        out[pos:] = blk
    return out


def rest_local_recognizers():
    """wake_asr has taken over the second look: let go of the recognisers and stop loading them ahead of time."""
    global _LOCAL_AT_REST
    with _LOCAL_REC_LOCK:      # waits for one that is just being loaded
        _LOCAL_AT_REST = True
        _LOCAL_RECOGNIZERS.clear()


def _has_recognizer_files(model_dir: str) -> bool:
    p = pathlib.Path(model_dir)
    return all((p / f).is_file() for f in ('tokens.txt', 'encoder.onnx', 'decoder.onnx', 'joiner.onnx'))


def _get_local_recognizer(model_dir: str, ahead: bool = False):
    if not hasattr(sherpa_onnx, 'OnlineRecognizer'):
        return None
    cached = _LOCAL_RECOGNIZERS.get(model_dir)
    if cached is not None:
        return cached
    if not _has_recognizer_files(model_dir):
        return None
    with _LOCAL_REC_LOCK:
        cached = _LOCAL_RECOGNIZERS.get(model_dir)
        if cached is not None:
            return cached
        if ahead and _LOCAL_AT_REST:      # wake_asr took over while this thread waited for the lock
            return None
        try:
            rec = sherpa_onnx.OnlineRecognizer.from_transducer(
                tokens=f'{model_dir}/tokens.txt',
                encoder=f'{model_dir}/encoder.onnx',
                decoder=f'{model_dir}/decoder.onnx',
                joiner=f'{model_dir}/joiner.onnx',
                num_threads=1,
                decoding_method='greedy_search',
                provider='cpu',
            )
            entry = (threading.Lock(), rec)
            _LOCAL_RECOGNIZERS[model_dir] = entry
            return entry
        except Exception as exc:
            log.debug('local wake verifier init failed: %s', exc)
            return None


def _warmup_local_recognizer(model_dir: str, extra_dir: str = ''):
    dirs = [d for d in (model_dir, extra_dir) if d and d not in _LOCAL_RECOGNIZERS]
    if not dirs or _LOCAL_AT_REST or not hasattr(sherpa_onnx, 'OnlineRecognizer'):
        return
    to_warm = []
    with _LOCAL_WARM_LOCK:
        for d in dirs:
            if d not in _LOCAL_RECOGNIZERS and d not in _LOCAL_REC_WARMING:
                _LOCAL_REC_WARMING.add(d)
                to_warm.append(d)
    if not to_warm:
        return

    def _clear_warming():
        with _LOCAL_WARM_LOCK:
            _LOCAL_REC_WARMING.difference_update(to_warm)

    def _run():
        try:
            for d in to_warm:
                _get_local_recognizer(d, ahead=True)
        finally:
            _clear_warming()

    # The finite ONNX load must finish before Python unloads native libraries.
    # Keep startup asynchronous, but let normal interpreter shutdown wait for it.
    try:
        threading.Thread(target=_run, name='kws-local-ver-init', daemon=False).start()
    except (RuntimeError, OSError) as exc:
        _clear_warming()
        log.warning('Wake verifier warmup unavailable, will load on demand: %s', exc)


def _tokens_to_syllables(tokens) -> list[tuple[str, str, str, int]]:
    syls: list[tuple[str, str, str, int]] = []
    cur_init = ''

    def _tone_of(s: str) -> int:
        for ch in s:
            if ch in 'āēīōūǖ':
                return 1
            if ch in 'áéíóúǘń':
                return 2
            if ch in 'ǎěǐǒǔǚ':
                return 3
            if ch in 'àèìòùǜǹ':
                return 4
        return 0

    for raw_t in (tokens or ()):
        t = unicodedata.normalize('NFC', str(raw_t or '').strip())
        if not t or t.startswith('<'):
            continue
        if t[0].isupper():
            if cur_init:
                syls.append((cur_init, '', '', 0))
                cur_init = ''
            syls.append(('', t, t, 0))
        elif t in _INITIALS:
            if cur_init:
                syls.append((cur_init, '', '', 0))
            cur_init = t
        else:
            syls.append((cur_init, t, t.translate(_STRIP_TONE_MAP), _tone_of(t)))
            cur_init = ''
    if cur_init:
        syls.append((cur_init, '', '', 0))
    return syls


def _greet_ok(syls: list[tuple[str, str, str, int]], target_idx: int, strict_level: int) -> bool:
    if target_idx >= 2:
        g1, g2 = syls[target_idx - 2], syls[target_idx - 1]
        g1_ok = g1[0] in ('n', 'l', 'y', 'm', 'b', 'd', '') and g1[2] in ('i', 'e', 'in', 'ing', 'v', 'u', 'ei', 'a')
        g2_ok = (g2[0] in ('h', 'p', 'k', '') and g2[2] in ('ao', 'ou', 'a', 'uo', 'ang')) or g2[2] in ('ao', 'ou')
        # h <-> f voiceless-fricative confusion (Mandarin lacks f+ao, so the small transducer emits fang/fa/fo/fou after ni)
        g2_f_ok = g1_ok and g2[0] == 'f' and g2[2] in ('ang', 'ao', 'ou', 'o', 'uo', 'a')
        return (g2_ok and (g1_ok or strict_level == 0)) or g2_f_ok
    if target_idx == 1:
        g2 = syls[0]
        return g2[0] in ('h', 'p', 'k') or g2[2] in ('ao', 'ou')
    return False


class Kws:
    @staticmethod
    def _validate_keywords(model_dir, keywords):
        clean = []
        for k in (keywords or []):
            if not isinstance(k, str):
                continue
            if any(c in k for c in ('\r', '\n', '\x00')):
                raise ValueError(f'invalid kws keyword line (control char): {k!r}')
            s = k.strip()
            if s:
                clean.append(s)
        if not clean:
            raise ValueError('keywords must not be empty')
        valid_tokens = _load_model_tokens(str(model_dir))
        if valid_tokens is not None:
            for line in clean:
                tok_part = line.split('@', 1)[0].strip() if '@' in line else line
                raw_toks = [t for t in tok_part.split() if t]
                phoneme_toks = [t for t in raw_toks if not t.startswith((':', '#'))]
                if not phoneme_toks:
                    raise ValueError(f'invalid kws keyword line (empty tokens): {line!r}')
                for tok in phoneme_toks:
                    if tok not in valid_tokens:
                        raise ValueError(f'invalid kws keyword token {tok!r} in {line!r}')
        return clean

    def __init__(self, model_dir, keywords, score=2.0, threshold=0.25, paths=8, gain_db=0.0, keep_recent=True, local_verify=True, twin=False):
        """keywords: lines like 'x iǎo m ài x iǎo m ài @小麦小麦'. gain_db: applied to what the model
        hears (with peak limiting): the model misses more at low levels. local_verify: the words whose
        hits get a second look on this device (True: both that can have one). twin: listen a second time
        at another volume (the same model, next to no extra memory, twice the decoding while there is
        sound); what one ear misses the other often catches."""
        clean_keywords = self._validate_keywords(model_dir, keywords)
        # sherpa-onnx only takes keywords from a file, and reads it here once
        with tempfile.NamedTemporaryFile('w', suffix='.txt') as kw_file:
            kw_file.write('\n'.join(clean_keywords) + '\n')
            kw_file.flush()
            self._spotter = sherpa_onnx.KeywordSpotter(
                tokens=f'{model_dir}/tokens.txt',
                encoder=f'{model_dir}/encoder.onnx',
                decoder=f'{model_dir}/decoder.onnx',
                joiner=f'{model_dir}/joiner.onnx',
                keywords_file=kw_file.name,
                num_threads=1,
                max_active_paths=paths,
                keywords_score=score,
                keywords_threshold=threshold,
                num_trailing_blanks=1,
                provider='cpu',
            )
        self._stream = self._spotter.create_stream()
        self._twin = self._spotter.create_stream() if twin else None
        self._twin_t = 0.0
        self._model_dir = str(model_dir)
        self._gain = 10 ** (gain_db / 20)
        self._last_hit = -REFRACTORY
        self._keep_recent = bool(keep_recent)
        self._pending = []
        self._pending_n = 0
        self._pending_e = 0.0
        self._batch_buf = np.empty(BATCH, dtype=np.float32) if hasattr(np, 'empty') else None
        self._hang = 0
        self._preroll = collections.deque(maxlen=PREROLL)
        self._recent = collections.deque()
        self._recent_n = 0
        self._timeline = collections.deque(maxlen=160)
        self._stream_t = 0.0
        self._hpf_prev_x = 0.0
        self._hpf_prev_y = 0.0
        self._last_hit_meta: tuple[list[float], float] | None = None
        self._local_verify = bool(local_verify)
        self._looked_twice = self._words_with_second_look(local_verify)
        self._has_local_label = any(
            line.split('@', 1)[1].strip() in _LOCAL_VERIFIED_LABELS for line in clean_keywords if '@' in line
        )
        self._en_veto_dir = _find_en_veto_dir(self._model_dir)
        if self._local_verify and self._has_local_label:
            _warmup_local_recognizer(self._model_dir, self._en_veto_dir)

    @staticmethod
    def _is_continuous_hit(timestamps, timeline) -> bool:
        """Reject cross-sentence hits with huge gaps, overly long span, or intervening speech."""
        if not timestamps or len(timestamps) < 4:
            return True
        if timestamps[2] - timestamps[1] > _MAX_HARD_GAP_S:
            return False
        max_total_span = 1.45 if len(timestamps) <= 8 else max(1.45, (len(timestamps) - 2) * 0.24)
        if (timestamps[-1] - timestamps[0]) > max_total_span:
            return False
        inner_gaps = [(i, timestamps[i + 1] - timestamps[i]) for i in range(2, len(timestamps) - 1)]
        if not inner_gaps:
            return True
        max_i, max_gap = max(inner_gaps, key=lambda x: x[1])
        inner_span = timestamps[-1] - timestamps[2]
        if max_gap > _MAX_HARD_GAP_S or inner_span > max(1.6, (len(timestamps) - 2) * 0.30):
            return False
        if max_gap > _SPEECH_GAP_CHECK_S and timeline:
            kw_rms_vals = [rms for t0, t1, rms in timeline if t1 >= timestamps[0] and t0 <= timestamps[-1] and rms > 0.002]
            if kw_rms_vals:
                kw_rms = sorted(kw_rms_vals)[int(len(kw_rms_vals) * 0.7)]
                g0 = timestamps[max_i] + _GAP_MARGIN_HEAD_S
                g1 = timestamps[max_i + 1] - _GAP_MARGIN_TAIL_S
                mid_vals = [rms for t0, t1, rms in timeline if t1 >= g0 and t0 <= g1]
                if mid_vals and kw_rms > 0.003:
                    mid_rms = sum(mid_vals) / len(mid_vals)
                    if (mid_rms / kw_rms) > _GAP_SPEECH_RATIO and mid_rms > _GAP_SPEECH_FLOOR:
                        return False
        return True

    @staticmethod
    def verify_local_tokens(label: str, tokens, strict_level: int = 1) -> tuple[bool, str]:
        """Verify unbiased pinyin token sequence against structural/tonal wake-word constraints."""
        syls = _tokens_to_syllables(tokens)
        if len(syls) <= 2:
            if label == '你好缪斯':
                return False, 'mu_short_reject'
            return True, 'short_unclear'

        if label == '你好小智':
            for i in range(1, len(syls) - 1):
                if not _greet_ok(syls, i, strict_level):
                    continue
                s_xiao, s_zhi = syls[i], syls[i + 1]
                if not (s_xiao[0] in ('x', 'q', 'j', 's') and s_xiao[2] in ('iao', 'iang', 'ia', 'iu', 'ie', 'ao')):
                    continue
                zi, _zft, zfb, zt = s_zhi
                if ((zi, zfb) in _XZ_NEAR and i >= 2 and syls[i - 1][0] != 'f'
                        and (s_xiao[0], s_xiao[2], s_xiao[3]) == ('x', 'iao', 3)
                        and (zt == 4 or (zt == 1 and i + 2 == len(syls)))):
                    return True, 'xz_ok_near'                # nǐ hǎo xiǎo jùn; the whole greeting only
                # zhè / zhèn: how fast and synthetic voices come out; zhēn (知了, 芝麻) stays out
                zh_e = zi == 'zh' and zfb in ('e', 'en') and zt in (4, 0)
                if (zfb != 'i' and not zh_e) or zt in (2, 3):
                    continue
                nxt = (syls[i + 2][0], syls[i + 2][2]) if (i + 2) < len(syls) else None
                if nxt in _XZ_BAD_FOLLOW_ANY:
                    continue
                if zt == 1 and nxt in _XZ_BAD_FOLLOW_TONE1:
                    continue
                if zi == 'zh':
                    return True, ('xz_ok' if zfb == 'i' else 'xz_ok_e')
                if (s_xiao[0], s_xiao[2], s_xiao[3]) == ('x', 'iao', 4):
                    continue                                 # 你好笑死了: xiào + shì is laughing, not 小智
                if (zi == 'sh' and zt in (4, 1, 0)) or (zi == 'z' and zt in (4, 1)):
                    if zi == 'sh' and syls[i - 1][0] == 'f' and syls[i - 1][2] == 'a':
                        continue                             # 你发小是...: keep conversational fā + xiǎo + shì out
                    return True, 'xz_ok_accent'              # not a neutral zi: 你好小子
                if zi == 'ch' and zt in (1, 4):
                    return True, 'xz_ok_far'
            return False, 'xz_reject'

        if label == '你好缪斯':
            n = len(syls)

            def mu_unit(k):
                """(length, mode) of a 缪 starting at k, or (0, '')."""
                a = syls[k]
                if k + 1 < n:
                    b = syls[k + 1]
                    if a[0] == 'm' and b[0] in ('y', '') and b[2] in ('ou', 'iu'):
                        if a[2] in ('ei', 'i'):
                            return 2, 'strong'           # méi yǒu / mí yóu (not mì wù: 谬误)
                        if a[2] in _MU_SPLIT_HEAD_EXT:
                            return 2, 'split_ext'        # men yòu / me yòu / mu yòu
                    if a[0] == 'n' and a[2] in ('i', 'ei') and b[0] in ('y', '') and b[2] in ('ou', 'iu'):
                        return 2, 'split_n'              # nǐ yǒu / nèi yǒu (m<->n nasal shift, only before sī/sǐ/zī)
                if a[0] == 'm' and a[2] in _MU_FINALS:
                    return 1, 'strong'                   # miù / mòu / mù / mò / miào
                if a[0] == 'm' and a[2] == 'ing' and a[3] == 4 and k + 1 == n:
                    return 1, 'strong'                   # English "Muse" heard as mìng, at the very end
                if a[0] == 'm' and a[2] in _MU_NEAR_M_FINALS:
                    return 1, 'near_m'                   # miàn / miè / mín / mìng / mì before clear 斯
                if (a[0] == 'n' and a[2] in ('iu', 'iou', 'ou')) or (a[0] == 'y' and a[2] in ('ou', 'iu')):
                    return 1, 'weak'                     # niǔ / yǒu: m- blurred or swallowed
                if a[0] == 'y' and a[2] in ('i', 'u', 'v', 'vn'):
                    return 1, 'y_swallow'                # yì / yù: soft /m/ swallowed in English "Muse"
                return 0, ''

            def mu_en_phone(k, is_bridged):
                """Match native English CMU phones for 'Muse': M [Y|IY*] (UW*|UH*) (Z|S|ZH|SH|sī/zī)."""
                a = syls[k]
                if not ((a[0] == '' and a[1] == 'M') or (a[0] == 'm' and a[1] == '')):
                    return ''
                p = k + 1
                had_glide = False
                if p < n and syls[p][0] == '' and syls[p][1] in _MU_EN_GLIDES:
                    had_glide = True
                    p += 1
                if p >= n or syls[p][0] != '' or syls[p][1] not in _MU_EN_VOWELS:
                    return ''
                p += 1
                if p == n:
                    if k >= 2 and had_glide and not is_bridged and syls[k - 1][0] != 'f':
                        return 'mu_en_phone_end_ok'
                    return ''
                coda = syls[p]
                en_coda = coda[0] == '' and coda[1] in _MU_EN_CODAS
                zh_coda = coda[2] == 'i' and ((coda[0] == 's' and coda[3] != 4) or (coda[0] == 'z' and coda[3] in (1, 0)))
                if not (en_coda or zh_coda):
                    return ''
                q = p + 1
                if q < n and syls[q][0] == '':
                    # Reject "music(al)" (M Y UW1 Z IH0 K), "musing" (M Y UW1 Z IH0 NG), "museum" (M Y UW1 Z IY0 ...)
                    if syls[q][1] in _MU_EN_MUSEUM_V:
                        return ''
                    if (
                        syls[q][1] in _MU_EN_BAD_FOLLOW_V
                        and q + 1 < n
                        and syls[q + 1][0] == ''
                        and syls[q + 1][1] in _MU_EN_BAD_FOLLOW_C
                    ):
                        return ''
                return 'mu_en_phone_ok'

            for k in range(1, n):
                bridged = False
                if not _greet_ok(syls, k, strict_level):
                    if (
                        k >= 3
                        and (syls[k][0] == 'm' or (syls[k][0] == '' and syls[k][1] == 'M'))
                        and (syls[k - 1][0], syls[k - 1][2]) in _MU_LABIAL_BRIDGE
                        and _greet_ok(syls, k - 1, strict_level)
                    ):
                        bridged = True
                    else:
                        continue
                en_why = mu_en_phone(k, bridged)
                if en_why:
                    return True, en_why
                m_len, mode = mu_unit(k)
                if not m_len:
                    continue
                a = syls[k]
                if a[0] == 'm' and a[2] == 'u' and k + 1 < n and (syls[k + 1][0], syls[k + 1][2]) == ('d', 'an'):
                    continue                                 # 牡丹
                j = k + m_len
                if j == n:
                    # English "Muse": the final /z/ is often lost -> 你好 méi yǒu / miù / mìng at the very end.
                    # Require full 2-syllable greeting (k >= 2) so everyday 3-syllable phrases without 斯
                    # like "还没有 / 都没有 / 可没有" stay out, and keep "你发没有 / 你放没有" out.
                    if k >= 2 and not bridged and mode == 'strong' and syls[k - 1][0] != 'f' and (m_len == 2 or a[2] in ('iu', 'iou', 'ing')):
                        return True, 'mu_en_ok'
                    continue
                si = syls[j]
                if mode == 'near_m':
                    if si[2] == 'i' and ((si[0] == 's' and si[3] != 4) or (si[0] == 'z' and si[3] == 1)):
                        return True, 'mu_near_ok'
                    continue
                if mode == 'split_n':
                    if si[2] == 'i' and ((si[0] == 's' and si[3] in (1, 3)) or (si[0] == 'z' and si[3] == 1)):
                        return True, 'mu_split_n_ok'
                    continue
                if mode == 'y_swallow':
                    strict_greet = (
                        k >= 2
                        and syls[k - 2][0] in ('n', 'l')
                        and syls[k - 2][2] in ('i', 'in', 'ing')
                        and syls[k - 1][0] == 'h'
                        and syls[k - 1][2] in ('ao', 'ou')
                    )
                    if not bridged and strict_greet and si[2] == 'i' and ((si[0] == 's' and si[3] in (1, 3)) or (si[0] == 'z' and si[3] == 1)):
                        if a[2] == 'i' and j + 1 < n and (syls[j + 1][0], syls[j + 1][2]) in _MU_YISI_BAD_FOLLOW:
                            continue
                        return True, 'mu_yisi_ok'
                    continue
                strong = mode in ('strong', 'split_ext')
                # 斯 is tone 1. After the split méi yǒu only sī/sǐ/si, zī/zi and shī/cī count, so
                # 没有事 / 没有时间 / 没有四个 stay out; zǐ (木子) never counts.
                if si[2] == 'i' and ((si[0] == 's' and (m_len == 1 or si[3] != 4))
                                     or (si[0] == 'z' and si[3] in (1, 0))
                                     or (strong and si[0] in ('sh', 'c') and (m_len == 1 or si[3] in (1, 0)))):
                    return True, ('mu_split_ok' if m_len == 2 else 'mu_ok')
            return False, 'mu_reject'

        return True, 'other'

    @staticmethod
    def _is_non_muse_en_speech(label: str, tokens, strict_level: int = 1) -> bool:
        """Return True if zh-en unbiased decoding hears mostly English speech without a valid Muse wake."""
        if label != '你好缪斯':
            return False
        clean = [unicodedata.normalize('NFC', str(t or '').strip()) for t in (tokens or ())]
        clean = [t for t in clean if t and not t.startswith('<')]
        if not clean:
            return False
        n_en = sum(1 for t in clean if t[0].isupper())
        # Real English movie/TV sentences in a 1.4-2.6s window yield 14-60+ CMU phonemes;
        # short 6-8 phoneme slips like "HH IY1 HH AW1 M IH1 S" (human "你好 Muse") must not be vetoed.
        if n_en < 10 or (n_en / len(clean)) < 0.60:
            return False
        ok, _ = Kws.verify_local_tokens(label, clean, strict_level=strict_level)
        return not ok

    @staticmethod
    def _words_with_second_look(on) -> frozenset:
        if isinstance(on, (set, frozenset, list, tuple)):
            return _LOCAL_VERIFIED_LABELS & frozenset(on)
        return _LOCAL_VERIFIED_LABELS if on else frozenset()

    def set_local_verify(self, on):
        self._local_verify = bool(on)
        self._looked_twice = self._words_with_second_look(on)
        if self._local_verify and getattr(self, '_has_local_label', True) and getattr(self, '_model_dir', ''):
            _warmup_local_recognizer(self._model_dir, getattr(self, '_en_veto_dir', ''))

    def has_local_verifier(self) -> bool:
        if not getattr(self, '_local_verify', True):
            return False
        md = getattr(self, '_model_dir', '')
        # At rest it still counts: whether the microphone path keeps the sound for the second look hangs on this
        return bool(md and (md in _LOCAL_RECOGNIZERS or (_LOCAL_AT_REST and _has_recognizer_files(md))))

    def last_hit_meta(self) -> tuple[list[float], float] | None:
        meta = getattr(self, '_last_hit_meta', None)
        return (list(meta[0]), float(meta[1])) if meta is not None else None

    def verify_local_hit(self, audio, label: str, hit_meta=None, strict_level: int = 1) -> tuple[bool, str]:
        """Run unbiased local zipformer decoding on the trigger window to filter false positives."""
        self.last_local_heard = ''
        if label not in _LOCAL_VERIFIED_LABELS:
            return True, 'other'
        entry = _get_local_recognizer(getattr(self, '_model_dir', ''))
        if entry is None or audio is None or len(audio) < 1600:
            return True, 'local_unavailable'
        try:
            arr = _hpf_stateless(audio)
            n = len(arr)
            rate = 16000
            pad_zh = 4800
            pad_en = 4800
            if (
                hit_meta
                and len(hit_meta[0]) >= 2
                and hit_meta[1] >= hit_meta[0][-1]
                and (float(hit_meta[1]) - float(hit_meta[0][-1])) < max(0.0, (n / rate) - 0.20)
            ):
                ts, stream_t = hit_meta
                end_ago = max(0.0, float(stream_t) - float(ts[-1]))
                kw_dur = max(0.35, float(ts[-1]) - float(ts[0]))
                # Keep ~0.38s lead-in and up to ~0.40s post-word audio (capped to 2.1s window)
                # and always keep >=0.30s zero-padding (4800 samples, up to 6400 when post-word
                # tail is short) so zipformer2 (decode_chunk_len=32, T=45) always flushes its
                # final chunk instead of starving into empty tokens.
                trim_tail = max(0.0, end_ago - 0.40)
                e_idx = max(1600, n - int(trim_tail * rate))
                kept_tail = min(end_ago, 0.40)
                win_dur = min(2.1, kw_dur + kept_tail + 0.38)
                s_idx = max(0, e_idx - int(win_dur * rate))
                seg = arr[s_idx:e_idx]
                flush_pad = max(4800, min(6400, int((0.66 - kept_tail) * rate)))
                pad_zh = flush_pad
                pad_en = flush_pad
            else:
                seg = arr[-int(2.2 * rate):]
            if len(seg) < 1600:
                return (False, 'mu_short_audio') if label == '你好缪斯' else (True, 'short_audio')
            peak = float(np.max(np.abs(seg)))
            rms = float(np.sqrt(float(np.dot(seg, seg)) / len(seg) + 1e-12))
            if label == '你好缪斯' and rms < 0.001:
                return False, 'mu_quiet_reject'
            gain = min(0.14 / max(rms, 1e-5), 10.0, 0.95 / max(peak, 1e-5)) if peak > 1e-5 else 1.0
            norm_seg = np.clip(seg * gain, -0.98, 0.98).astype(np.float32)

            def _decode_rec(rec_entry, pad_n: int) -> list:
                rlock, r = rec_entry
                with rlock:
                    st = r.create_stream()
                    st.accept_waveform(rate, norm_seg)
                    st.accept_waveform(rate, np.zeros(pad_n, dtype=np.float32))
                    st.input_finished()
                    while r.is_ready(st):
                        r.decode_stream(st)
                    r_res = r.get_result_all(st)
                    return list(getattr(r_res, 'tokens', ()) or ())

            en_vd = getattr(self, '_en_veto_dir', '') if label == '你好缪斯' else ''
            # Run zh-en bilingual check concurrently on a second CPU core when already warmed up
            # (cuts Muse local verify wall-time in half on quad-core APQ8053 with zero idle CPU cost).
            en_entry = _LOCAL_RECOGNIZERS.get(en_vd) if en_vd else None
            en_fut = _get_en_veto_pool().submit(_decode_rec, en_entry, pad_en) if en_entry is not None else None
            tokens = _decode_rec(entry, pad_zh)
            # what the unbiased pass heard, as pinyin (logged on a reject so real voices can tune the rules)
            self.last_local_heard = ' '.join(i + f for i, f, _b, _t in _tokens_to_syllables(tokens))[:80]
            ok, why = self.verify_local_tokens(label, tokens, strict_level=strict_level)
            if label == '你好缪斯' and (ok or why == 'mu_short_reject'):
                en_tokens = None
                try:
                    if en_fut is not None:
                        en_tokens = en_fut.result()
                    elif en_vd:
                        en_entry = _get_local_recognizer(en_vd)
                        if en_entry is not None:
                            en_tokens = _decode_rec(en_entry, pad_en)
                except Exception as en_exc:
                    log.debug('en-veto local check error: %s', en_exc)
                if en_tokens is not None:
                    if self._is_non_muse_en_speech(label, en_tokens, strict_level=strict_level):
                        self.last_local_heard = ('EN: ' + ' '.join(str(t) for t in en_tokens))[:80]
                        return False, 'mu_en_speech_veto'
                    if why == 'mu_short_reject':
                        en_ok, en_why = self.verify_local_tokens(label, en_tokens, strict_level=strict_level)
                        en_heard = ' '.join(i + f for i, f, _b, _t in _tokens_to_syllables(en_tokens))
                        if en_ok:
                            self.last_local_heard = ('ZH-EN: ' + en_heard)[:80]
                            return True, f'en_rescue_{en_why}'
                        if en_heard and not self.last_local_heard:
                            self.last_local_heard = ('ZH-EN: ' + en_heard)[:80]
                        return False, 'mu_short_reject'
            return ok, why
        except Exception as exc:
            log.debug('local wake check error, accepting %r: %s', label, exc)
            return True, 'local_error'

    def _apply_hpf(self, wave):
        arr = np.asarray(wave, dtype=np.float32)
        n = len(arr)
        if n == 0:
            return arr
        px = float(getattr(self, '_hpf_prev_x', 0.0))
        py = float(getattr(self, '_hpf_prev_y', 0.0))
        diff = np.empty(n, dtype=np.float32)
        diff[0] = arr[0] - px
        if n > 1:
            diff[1:] = arr[1:] - arr[:-1]
        self._hpf_prev_x = float(arr[-1])
        if _HPF_MAT is None:
            out = np.empty(n, dtype=np.float32)
            for i in range(n):
                py = float(diff[i]) + _HPF_ALPHA * py
                out[i] = py
            self._hpf_prev_y = py
            return out
        out = np.empty(n, dtype=np.float32)
        pos = 0
        while pos + _HPF_BLK <= n:
            blk = _HPF_MAT @ diff[pos:pos + _HPF_BLK]
            if py:
                blk = blk + (py * _HPF_DECAY)
            out[pos:pos + _HPF_BLK] = blk
            py = float(blk[-1])
            pos += _HPF_BLK
        rem = n - pos
        if rem:
            blk = _HPF_MAT[:rem, :rem] @ diff[pos:]
            if py:
                blk = blk + (py * _HPF_DECAY[:rem])
            out[pos:] = blk
            py = float(blk[-1])
        self._hpf_prev_y = py
        return out

    def _record_wave(self, wave, rate):
        n = len(wave)
        if n <= 0 or rate <= 0:
            return
        tl = getattr(self, '_timeline', None)
        if tl is None:
            return
        pos = 0
        t_cur = float(getattr(self, '_stream_t', 0.0))
        while pos < n:
            seg = wave[pos:pos + BATCH]
            sn = len(seg)
            t1 = t_cur + (sn / float(rate))
            rms = math.sqrt(float(np.dot(seg, seg)) / sn)
            tl.append((t_cur, t1, rms))
            t_cur = t1
            pos += sn
        self._stream_t = t_cur

    def _read_spotter_hit(self, stream=None) -> tuple[str, list[float]]:
        stream = self._stream if stream is None else stream
        inner = getattr(self._spotter, 'keyword_spotter', None)
        if inner is not None:
            res = inner.get_result(stream)
            return str(getattr(res, 'keyword', '') or '').strip(), list(getattr(res, 'timestamps', ()) or ())
        return str(self._spotter.get_result(stream) or '').strip(), []

    def _hear(self, sound, rate):
        """Give the model a stretch of (filtered) sound. sound may be changed."""
        twin = getattr(self, '_twin', None)
        if twin is not None:
            twin.accept_waveform(rate, _apply_gain(sound, 1.0 if self._gain > 1.0 else _TWIN_GAIN))
            self._twin_t += len(sound) / float(rate)
        wave = _apply_gain(sound, self._gain, in_place=True)
        self._record_wave(wave, rate)
        self._stream.accept_waveform(rate, wave)

    def _forget_streams(self):
        """Both ears start afresh (after a silence or a pause)."""
        if hasattr(self, '_spotter') and hasattr(self, '_stream'):
            self._spotter.reset_stream(self._stream)
            if getattr(self, '_twin', None) is not None:
                self._spotter.reset_stream(self._twin)
                self._twin_t = 0.0
        tl = getattr(self, '_timeline', None)
        if tl is not None:
            tl.clear()
        self._stream_t = 0.0
        self._hpf_prev_x = 0.0
        self._hpf_prev_y = 0.0

    def _has_second_look(self, label) -> bool:
        return label in getattr(self, '_looked_twice', _LOCAL_VERIFIED_LABELS) and self.has_local_verifier()

    def _spot(self, stream, twin=False):
        """Decode what the stream has got so far; the label of a wake word, or None."""
        while self._spotter.is_ready(stream):
            self._spotter.decode_stream(stream)
            hit, ts = self._read_spotter_hit(stream)
            if not hit:
                continue
            tl = None if twin else getattr(self, '_timeline', None)
            tl_snap = list(tl) if tl is not None else []
            st_snap = float(self._twin_t if twin else getattr(self, '_stream_t', 0.0))
            self._spotter.reset_stream(stream)
            if twin:
                self._twin_t = 0.0
            else:
                if tl is not None:
                    tl.clear()
                self._stream_t = 0.0
            ts = true_stamps(ts, st_snap)
            # where the recogniser has the last word, a pause inside the word is for it to judge
            if not self._has_second_look(hit) and not self._is_continuous_hit(ts, tl_snap):
                log.debug('kws dropped discontinuous hit %r ts=%s', hit, ts)
                continue
            now = time.monotonic()
            if now - self._last_hit >= REFRACTORY:
                self._last_hit = now
                self._last_hit_meta = (ts, st_snap)
                return hit
        return None

    def set_gain(self, gain_db):
        self._gain = 10 ** (gain_db / 20)

    def set_keep_recent(self, on: bool):
        self._keep_recent = bool(on)
        if not self._keep_recent:
            self._recent.clear()
            self._recent_n = 0

    def clear_refractory(self):
        self._last_hit = -REFRACTORY

    def hold_refractory(self):
        """The call was answered: the rest of the same speech must not wake again."""
        self._last_hit = time.monotonic()

    def reset(self):
        """Discard stale buffered audio and decoder state after a capture pause."""
        self._recent.clear()
        self._recent_n = 0
        self._pending = []
        self._pending_n = 0
        self._pending_e = 0.0
        self._hang = 0
        self._preroll.clear()
        self._last_hit_meta = None
        self._forget_streams()

    def recent(self):
        """The last RECENT seconds of audio fed in (ends where the last hit was found)."""
        return np.concatenate(self._recent) if self._recent else np.zeros(0, np.float32)

    def feed(self, samples, rate=16000, energy_sq=None):
        """Returns the keyword's label when it was just spoken, else None."""
        if getattr(self, '_keep_recent', True):
            self._recent.append(samples)
            self._recent_n += len(samples)
            while self._recent_n - len(self._recent[0]) >= RECENT * rate:
                self._recent_n -= len(self._recent.popleft())
        self._pending.append(samples)
        self._pending_n += len(samples)
        self._pending_e += float(np.dot(samples, samples)) if energy_sq is None else float(energy_sq)
        if self._pending_n < BATCH:
            return None
        pending = self._pending
        pending_n = self._pending_n
        pending_e = self._pending_e
        self._pending = []
        self._pending_n = 0
        self._pending_e = 0.0
        gain = self._gain
        gate_scale = min(gain * gain, 4.0) if gain > 1.0 else 1.0
        quiet = (pending_e * gate_scale) < (_QUIET_ENERGY_SQ * pending_n)
        if quiet and self._hang == 0:
            self._preroll.append(tuple(pending))
            return None
        if not quiet:
            if self._hang == 0 and self._preroll:
                flat = [blk for grp in self._preroll for blk in (grp if isinstance(grp, tuple) else (grp,))]
                pre = flat[0] if len(flat) == 1 else np.concatenate(flat)
                self._hear(self._apply_hpf(pre), rate)
                self._preroll.clear()
            self._hang = HANGOVER
        else:
            self._hang -= 1
            if self._hang == 0:
                self._forget_streams()
                self._preroll.append(tuple(pending))
                return None
        buf = getattr(self, '_batch_buf', None)
        if buf is not None and pending_n == BATCH:
            if len(pending) == 2:
                b0, b1 = pending
                n0 = len(b0)
                buf[:n0] = b0
                buf[n0:] = b1
            elif len(pending) == 1:
                buf[:] = pending[0]
            else:
                pos = 0
                for b in pending:
                    nb = len(b)
                    buf[pos:pos + nb] = b
                    pos += nb
            sound = self._apply_hpf(buf)
        else:
            sound = self._apply_hpf(pending[0] if len(pending) == 1 else np.concatenate(pending))
        self._hear(sound, rate)
        hit = self._spot(self._stream)
        if getattr(self, '_twin', None) is not None:
            hit = self._spot(self._twin, twin=True) or hit
        return hit
