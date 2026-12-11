"""Wake word spotting with sherpa-onnx (open vocabulary: keywords are written as pinyin tokens)."""
import collections
import logging
import pathlib
import tempfile
import time

import numpy as np
import sherpa_onnx

log = logging.getLogger(__name__)

_MODEL_TOKENS: dict[str, frozenset[str]] = {}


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


def _apply_gain(arr, gain: float, *, in_place: bool = False):
    if gain == 1.0 or len(arr) == 0:
        return arr
    peak = float(np.max(np.abs(arr)))
    eff = min(gain, 0.98 / peak) if peak > 1e-6 else gain
    if in_place:
        np.multiply(arr, eff, out=arr)
        return arr
    return arr * eff


class Kws:
    @staticmethod
    def _validate_keywords(model_dir, keywords):
        clean = [str(k).strip() for k in (keywords or []) if isinstance(k, str) and str(k).strip()]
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

    def __init__(self, model_dir, keywords, score=2.0, threshold=0.25, paths=8, gain_db=0.0, keep_recent=True):
        """keywords: lines like 'x iǎo m ài x iǎo m ài @小麦小麦'. gain_db: applied to what the model
        hears (with peak limiting): the model misses more at low levels."""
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

    def set_gain(self, gain_db):
        self._gain = 10 ** (gain_db / 20)

    def set_keep_recent(self, on: bool):
        self._keep_recent = bool(on)
        if not self._keep_recent:
            self._recent.clear()
            self._recent_n = 0

    def clear_refractory(self):
        self._last_hit = -REFRACTORY

    def reset(self):
        """Discard stale buffered audio and decoder state after a capture pause."""
        self._recent.clear()
        self._recent_n = 0
        self._pending = []
        self._pending_n = 0
        self._pending_e = 0.0
        self._hang = 0
        self._preroll.clear()
        if hasattr(self, '_spotter') and hasattr(self, '_stream'):
            self._spotter.reset_stream(self._stream)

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
                self._stream.accept_waveform(rate, _apply_gain(pre, gain))
                self._preroll.clear()
            self._hang = HANGOVER
        else:
            self._hang -= 1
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
            wave = _apply_gain(buf, gain, in_place=True)
        else:
            batch = pending[0] if len(pending) == 1 else np.concatenate(pending)
            wave = _apply_gain(batch, gain)
        self._stream.accept_waveform(rate, wave)
        while self._spotter.is_ready(self._stream):
            self._spotter.decode_stream(self._stream)
            hit = self._spotter.get_result(self._stream)
            if hit:
                self._spotter.reset_stream(self._stream)
                now = time.monotonic()
                if now - self._last_hit >= REFRACTORY:
                    self._last_hit = now
                    return hit
        return None
