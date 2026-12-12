"""Second look at a wake word hit: recognise the last few seconds and check the wake word is really there.

The wake word model (kws.py) is small and tuned to catch the wake word easily, so it also fires on
things that sound close (小妹小妹, 小白同学, 小美同学). On a hit, the audio it heard goes to a full
speech recogniser and the text is compared with the wake words by sound (toneless pinyin). The last
syllable of the name (麦 of 小麦, the part all wake words share) must sound exactly right: 小卖 and
笑麦 count, 小美, 小妹 and 小白 don't. Other syllables may be off by one, or by two half-wrong ones
(same initial or same final): the recogniser writes 哈喽小麦 as 还有小麦 or Hello 小麦, and 小麦小麦
as 洗了麦小麦. In order:
1. a wake word, or just the name 小麦, is in the text -> wake (from far away or over a TV the
   recogniser often gets only the second 小麦 of 小麦小麦);
2. something shaped like a wake word with the wrong name (小妹小妹, 小白同学) -> ignore;
3. hardly anything recognised (3 syllables or less) -> wake: the recogniser is unsure, not the
   wake word model wrong, and a missed wake is worse than a false one;
4. other speech -> ignore.
Measured with eval/wake (synthetic voices): false wakes on confusable sentences 29 -> 6, true
wakes lost: 1% near, 5% across the room, 11% with a TV talking.
The audio is brought to a normal speaking level first: like the wake word model, the recogniser
does worse on quiet audio.

Checkers (config 'wake_verify'):
  'hub'        the hub's own recogniser (POST /kiosk/asr, patch-hub.py): no extra memory here
  'asr:<dir>'  a sherpa-onnx offline model in this process (evaluation)
  ''           off
"""
import json
import logging
import math
import pathlib
import re
import threading
import time
import unicodedata
import urllib.request

import numpy as np

log = logging.getLogger(__name__)
_ORIG_URLOPEN = urllib.request.urlopen

TAIL = 8000   # samples of silence after the hit (0.5 s)
LEVEL = 10 ** (-20 / 20)   # loudest 100 ms brought to this RMS, with at most MAX_GAIN
MAX_GAIN = 10 ** (30 / 20)
LATIN = {'hello': ['ha', 'lou'], 'hallo': ['ha', 'lou'], 'halo': ['ha', 'lou']}

INITIALS = ('zh', 'ch', 'sh', 'b', 'p', 'm', 'f', 'd', 't', 'n', 'l', 'g', 'k', 'h', 'j', 'q', 'x', 'r',
            'z', 'c', 's', 'y', 'w')
_INITIAL_SET = frozenset(INITIALS)
_STRIP_TONE_MAP = str.maketrans('āáǎàēéěèīíǐìōóǒòūúǔùǖǘǚǜńǹ', 'aaaaeeeeiiiioooouuuuüüüünn')
_JUQXY_UMLAUT_ASCII = str.maketrans('üv', 'uu')
_ASCII_SYL_RE = re.compile(r'^[a-z]+$')
_PINYIN = None


def _parse_raw_pinyin(raw, label):
    """Extract toneless syllables matching pinyin.txt conventions from '<tokens>@<label>'."""
    if not isinstance(raw, str) or '@' not in raw:
        return None
    lbl = (label or '').strip()
    if not lbl or any(not ('\u4e00' <= ch <= '\u9fff') for ch in lbl):
        return None
    head = raw.split('@', 1)[0].strip()
    if not head:
        return None
    syls = []
    cur = ''
    for tok in head.split():
        if cur:
            syls.append(cur + tok)
            cur = ''
        elif tok in _INITIAL_SET:
            cur = tok
        else:
            syls.append(tok)
    if cur or len(syls) != len(lbl):
        return None
    out = []
    for s in syls:
        norm = unicodedata.normalize('NFC', s.strip().lower()).translate(_STRIP_TONE_MAP).replace('ü', 'v')
        if norm and norm[0] in ('j', 'q', 'x', 'y'):
            norm = norm.translate(_JUQXY_UMLAUT_ASCII)
        if not _ASCII_SYL_RE.match(norm):
            return None
        out.append(norm)
    return out


def pinyin(text):
    """Toneless syllable per Chinese character (None for unknown ones); other characters are skipped."""
    return _pinyin_with_strict(text, '')[0]


def _pinyin_with_strict(text, key_ch):
    out, strict, _chars = _pinyin_and_chars(text, key_ch)
    return out, strict


def _pinyin_and_chars(text, key_ch=''):
    global _PINYIN
    if _PINYIN is None:
        _PINYIN = {}
        for line in (pathlib.Path(__file__).parent / 'pinyin.txt').read_text().splitlines():
            if line and not line.startswith('#'):
                syllable, chars = line.split('\t')
                for ch in chars:
                    _PINYIN.setdefault(ch, syllable)
    out = []
    strict = []
    matched_chars = []
    for word in re.findall(r'[a-zA-Z]+|[\u4e00-\u9fff]', text):
        if word.isascii():
            syls = LATIN.get(word.lower(), [None])
            out += syls
            strict += [False] * len(syls)
            matched_chars += [None] * len(syls)
        else:
            out.append(_PINYIN.get(word))
            strict.append(bool(key_ch) and word == key_ch)
            matched_chars.append(word)
    return out, strict, matched_chars


def _split(s):
    for i in INITIALS:
        if s.startswith(i):
            return i, s[len(i):]
    return '', s


def _distance(a, b):
    if a == b:
        return 0.0
    if a is None or b is None:
        return 1.0
    (ia, fa), (ib, fb) = _split(a), _split(b)
    return 0.5 if ia == ib or fa == fb else 1.0


def _common(labels):
    """Longest substring shared by all wake words: the device's name."""
    first = min(labels, key=len)
    for n in range(len(first), 0, -1):
        for i in range(len(first) - n + 1):
            part = first[i:i + n]
            if all(part in w for w in labels):
                return part
    return ''


def _short_name(label):
    """Extract the assistant's core name from a wake phrase (e.g. 你好小智 -> 小智, 小麦同学 -> 小麦)."""
    s = (label or '').strip()
    if len(s) < 2:
        return ''
    if len(s) == 4 and s[:2] == s[2:]:
        return s[:2]
    for p in ('你好', '您好', '哈喽', '嗨呀', '嘿呀', '嗨', '嘿'):
        if s.startswith(p) and len(s) - len(p) >= 2:
            s = s[len(p):]
            break
    for sf in ('同学', '助手', '老师', '管家', '精灵', '宝宝'):
        if s.endswith(sf) and len(s) - len(sf) >= 2:
            s = s[:-len(sf)]
            break
    return s if len(s) >= 2 else ''


_GENERIC_AFFIXES = frozenset({
    '你好', '您好', '哈喽', '嗨呀', '嘿呀',
    '同学', '助手', '老师', '管家', '精灵', '宝宝',
})


class Matcher:
    def __init__(self, wake_words, slack=1.0):
        words = list(wake_words)
        self.labels = [w.split('@')[-1].strip() for w in words]
        self.names = list(dict.fromkeys(n for n in (_short_name(lb) for lb in self.labels) if len(n) >= 2))
        common_nm = _common(self.names) if len(self.names) > 1 else ''
        self.name = self.names[0] if len(self.names) == 1 else (
            common_nm if len(common_nm) >= 2 and common_nm not in _GENERIC_AFFIXES else ''
        )
        self.slack = slack
        self._raw_syls = {}
        for raw, lb in zip(words, self.labels):
            raw_s = _parse_raw_pinyin(raw, lb)
            if raw_s:
                self._raw_syls[lb] = raw_s
                sn = _short_name(lb)
                if len(sn) >= 2 and sn not in self._raw_syls:
                    pos = lb.find(sn)
                    if pos >= 0:
                        self._raw_syls[sn] = raw_s[pos:pos + len(sn)]

    def _cost(self, heard, label, wrong_name, heard_chars=None):
        """Lowest mismatch of label against any stretch of heard; wrong_name: cost of a wrong 麦/智."""
        sn = _short_name(label)
        key_ch = sn[-1] if len(sn) >= 2 else (label[-1] if label else '')
        if label in self._raw_syls:
            want = self._raw_syls[label]
            want_chars = list(label)
        else:
            want, _strict_orig, want_chars = _pinyin_and_chars(label, key_ch)
        if not want:
            return 99.0
        last_key_idx = max((idx for idx, ch in enumerate(want_chars) if key_ch and ch == key_ch), default=-1)
        strict = [idx == last_key_idx for idx in range(len(want))]
        best = 99.0
        for start in range(len(heard) - len(want) + 1):
            cost = 0.0
            for k, w in enumerate(want):
                if heard_chars is not None and want_chars[k] is not None and heard_chars[start + k] == want_chars[k]:
                    d = 0.0
                else:
                    d = _distance(heard[start + k], w)
                cost += wrong_name if strict[k] and d else d
            best = min(best, cost)
        return best

    def judge(self, text):
        """(wake?, why) for recognised text; see the module docstring for the rules."""
        heard, _, heard_chars = _pinyin_and_chars(text or '')
        for label in self.labels:
            slack_eff = self.slack + 0.25 if len(label) >= 5 else self.slack
            if self._cost(heard, label, 99, heard_chars=heard_chars) <= slack_eff:
                return True, label
        for nm in self.names:
            if self._cost(heard, nm, 99, heard_chars=heard_chars) <= self.slack / 2:
                return True, nm
        if len(self.name) >= 2 and self._cost(heard, self.name, 99, heard_chars=heard_chars) <= self.slack / 2:
            return True, self.name
        for label in self.labels:
            slack_eff = self.slack + 0.25 if len(label) >= 5 else self.slack
            if self._cost(heard, label, 1, heard_chars=heard_chars) <= slack_eff + 1:
                return False, f'not {label}'
        if len(heard) <= 3:
            return True, 'unclear'
        return False, 'other speech'

class HubChecker:
    """Recognise with the hub's own speech recogniser (it is already loaded there)."""

    def __init__(self, url, timeout=4.0):
        self.url = url.rstrip('/') + '/kiosk/asr'
        self.timeout = timeout
        self._sess = None
        self._lock = threading.Lock()

    def _get_session(self, req_mod):
        s = self._sess
        if s is None:
            with self._lock:
                s = self._sess
                if s is None:
                    s = req_mod.Session()
                    s.trust_env = False
                    try:
                        from requests.adapters import HTTPAdapter
                        ad = HTTPAdapter(pool_connections=2, pool_maxsize=4)
                        s.mount('http://', ad)
                        s.mount('https://', ad)
                    except Exception:
                        pass
                    self._sess = s
        return s

    def close(self):
        with self._lock:
            s, self._sess = self._sess, None
        if s is not None:
            try:
                s.close()
            except Exception:
                pass

    def text(self, audio):
        pcm = np.clip(audio * 32768, -32768, 32767).astype('<i2').tobytes()
        if urllib.request.urlopen is _ORIG_URLOPEN:
            try:
                import requests as _req_mod
                hdrs = {'Content-Type': 'audio/L16; rate=16000', 'Connection': 'close'}
                for attempt in range(2):
                    s = self._get_session(_req_mod)
                    try:
                        with s.post(self.url, data=pcm, headers=hdrs, timeout=self.timeout) as r:
                            r.raise_for_status()
                            answer = r.json()
                        log.info('hub recognised %.1f s of audio in %s ms', len(audio) / 16000, answer.get('ms'))
                        return answer['text']
                    except _req_mod.exceptions.ConnectionError:
                        self.close()
                        if attempt == 1:
                            raise
            except ImportError:
                pass
        req = urllib.request.Request(self.url, data=pcm, headers={'Content-Type': 'audio/L16; rate=16000'})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=self.timeout) as r:
            answer = json.loads(r.read())
        log.info('hub recognised %.1f s of audio in %s ms', len(audio) / 16000, answer.get('ms'))
        return answer['text']


class Verifier:
    def __init__(self, checker, wake_words):
        self.checker = checker
        self.matcher = Matcher(wake_words)

    def check(self, audio, label):
        """{'ok': is the wake word really there, 'text': what was recognised}. Fails open: if the
        recogniser can't be asked, the wake counts (a missed wake is worse than a false one)."""
        t0 = time.monotonic()
        if audio is None or len(audio) == 0:
            return {'ok': True, 'text': None, 'why': 'empty'}
        audio = np.nan_to_num(np.asarray(audio, dtype=np.float32), nan=0.0, posinf=0.0, neginf=0.0)
        # the hit comes right as the wake word ends; without some silence after it the recogniser
        # lacks right context for the last syllable (小麦小麦 came out as 洗澡麦洗脚麦)
        win_rms = [
            math.sqrt(float(np.dot(w, w)) / len(w))
            for i in range(0, max(len(audio) - 1599, 1), 800)
            for w in (audio[i:i + 1600],)
            if len(w)
        ]
        loudest = max(win_rms) if win_rms else 0.0
        if not np.isfinite(loudest):
            loudest = 0.0
        # Trim leading quiet room backlog while keeping 0.25s pre-roll before first active speech
        if len(audio) > 16000 and loudest > 1e-4:
            act_thr = max(0.0025, loudest * 0.08)
            first_act = next((idx * 800 for idx, r in enumerate(win_rms) if np.isfinite(r) and r >= act_thr), 0)
            trim_start = min(max(0, first_act - 4000), max(0, len(audio) - 12800))
            if trim_start >= 1600:
                audio = audio[trim_start:]
        tail_slice = audio[-min(len(audio), 28800):]
        tail_rms = [
            math.sqrt(float(np.dot(w, w)) / len(w))
            for i in range(0, max(len(tail_slice) - 1599, 1), 800)
            for w in (tail_slice[i:i + 1600],)
            if len(w)
        ]
        target_rms = max(tail_rms) if tail_rms else loudest
        if not np.isfinite(target_rms) or target_rms <= 0.0:
            target_rms = loudest
        peak = float(np.max(np.abs(audio))) if len(audio) else 0.0
        if not np.isfinite(peak):
            peak = 0.0
        gain = min(LEVEL / max(target_rms, 1e-6), MAX_GAIN, 0.95 / max(peak, 1e-6))
        padded = np.zeros(len(audio) + TAIL, dtype=np.float32)
        np.multiply(audio, gain, out=padded[:len(audio)])
        audio = padded
        try:
            text = self.checker.text(audio)
        except Exception as e:
            log.warning('wake check failed, accepting the wake: %s', type(e).__name__)
            return {'ok': True, 'text': None, 'error': str(e)}
        ok, why = self.matcher.judge(text)
        log.info('wake check: chars=%d in %.0f ms -> %s', len(text or ''), (time.monotonic() - t0) * 1000,
                 'wake' if ok else 'ignored')
        return {'ok': ok, 'text': text, 'why': why}


def make(spec, wake_words, hub_http='http://127.0.0.1:16688'):
    if not spec:
        return None
    if spec == 'hub':
        return Verifier(HubChecker(hub_http), wake_words)
    raise ValueError(f'unknown wake_verify {spec!r}')
