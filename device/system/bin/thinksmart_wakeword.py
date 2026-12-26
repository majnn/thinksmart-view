"""Shared custom Chinese wake-word rules, toned-pinyin lookup, and validation for ThinkSmart View."""
from __future__ import annotations

import threading
import unicodedata
from pathlib import Path
from typing import TypedDict


class WakeCharInfo(TypedDict):
    ch: str
    pinyin: str
    options: list[str]
    poly: bool


class WakeWordAnalysis(TypedDict, total=False):
    ok: bool
    error: str
    label: str
    raw: str
    pinyin: str
    chars: list[WakeCharInfo]
    has_polyphone: bool
    warnings: list[str]


class WakeLevel(TypedDict):
    id: str
    name: str
    note: str
    above: float
    set: dict[str, float]


# 灵敏度 as the screen and the admin page offer it (the user, 2026-12-23: 前面那个防误醒，中间那个就是默认，后面那个高灵敏).
# Each choice is a whole set, measured together at the screens' real microphone levels (STATUS r111). The choice also tells
# the client how sure the second look has to be (wake_asr.py), and 高灵敏 lets the wake word model listen twice (kws.py).
# above: down to this threshold it is still the same choice, so fine tuning with the slider keeps its rules.
WAKE_LEVELS: tuple[WakeLevel, ...] = (
    {'id': 'strict', 'name': '防误醒', 'note': '电视常开时用', 'above': 0.30,
     'set': {'kws_threshold': 0.35, 'kws_gain_db': 10, 'kws_score': 2.0, 'kws_paths': 8}},
    {'id': 'default', 'name': '默认', 'note': '平时用这个', 'above': 0.19,
     'set': {'kws_threshold': 0.25, 'kws_gain_db': 10, 'kws_score': 2.0, 'kws_paths': 8}},
    {'id': 'high', 'name': '高灵敏', 'note': '离得远、说得轻', 'above': 0.0,
     'set': {'kws_threshold': 0.16, 'kws_gain_db': 10, 'kws_score': 2.0, 'kws_paths': 8}},
)


def wake_level(threshold: float) -> WakeLevel:
    """The choice a kws_threshold belongs to."""
    return next((lv for lv in WAKE_LEVELS if threshold > lv['above']), WAKE_LEVELS[-1])


MIN_WAKE_CHARS = 4
MAX_WAKE_CHARS = 5
MAX_ACTIVE_WAKE_WORDS = 2
MAX_CUSTOM_WAKE_WORDS = 5

PRESETS: tuple[tuple[str, str], ...] = (
    ('n ǐ h ǎo x iǎo zh ì @你好小智', '你好小智'),
    ('x iǎo ài t óng x ué @小爱同学', '小爱同学'),
    ('n ǐ h ǎo d òu b āo @你好豆包', '你好豆包'),
)
PRESET_RAWS: frozenset[str] = frozenset(raw for raw, _ in PRESETS)
PRESET_LABELS: frozenset[str] = frozenset(lbl for _, lbl in PRESETS)

INITIALS: tuple[str, ...] = (
    'zh', 'ch', 'sh', 'b', 'p', 'm', 'f', 'd', 't', 'n', 'l',
    'g', 'k', 'h', 'j', 'q', 'x', 'r', 'z', 'c', 's', 'y', 'w',
)
INITIAL_SET: frozenset[str] = frozenset(INITIALS)

# Exact token set from /opt/thinksmart/client/1.0.0-self/models/kws-zh/tokens.txt (excluding special markers)
KWS_TOKENS: frozenset[str] = frozenset({
    'A', 'B', 'S', 'I', 'f', 'ù', 'ǔ', 'zh', 'y', 'ī', 'sh', 'ēng', 'uè', 'p', 'iàn',
    'K', 'L', 'P', 'R', 'T', 'M', 'j', 'W', 'q', 's', 'ān', 'b', 'ā', 'l', 'íng', 'iǔ',
    'ch', 'ǐ', 'ì', 'èr', 'w', 'r', 'án', 'én', 'ó', 'g', 'uǎn', 'c', 'āng', 'ǎn', 'x',
    'iān', 'ōng', 'àng', 'òng', 'd', 'ài', 'iù', 'ìng', 'ū', 'm', 'àn', 'ǎ', 'í', 'z', 'k',
    'ǒu', 'ūn', 'uó', 'èng', 'òu', 'ú', 'éng', 'à', 'iào', 'āo', 'ào', 'h', 'uáng', 't',
    'iáo', 'è', 'iǎn', 'er', 'n', 'èi', 'ǐng', 'uā', 'ēi', 'ǎo', 'iú', 'uàng', 'uí', 'ǜ',
    'āi', 'óu', 'ià', 'ǎng', 'īn', 'uà', 'uǐ', 'ái', 'ò', 'ē', 'óng', 'uàn', 'é', 'ìn', 'ùn',
    'uò', 'ún', 'uì', 'uān', 'ǐn', 'iāo', 'ōu', 'uán', 'iǎo', 'á', 'ér', 'èn', 'C', 'D',
    'E', 'O', 'N', 'Z', 'ěi', 'ián', 'ēn', 'iā', 'ǚ', 'áng', 'iě', 'ǒng', 'éi', 'iāng', 'J',
    'V', 'ín', 'ié', 'īng', 'ō', 'ěr', 'F', 'ué', 'iǎng', 'uō', 'G', 'ǎi', 'ěn', 'H', 'en',
    'X', 'i', 'ǒ', 'uǒ', 'iè', 'iū', 'U', 'iàng', 'uāng', 'uá', 'Q', 'ě', 'e', 'iǎ', 'iáng',
    'Y', '○', 'iē', 'uī', 'ěng', 'uài', 'áo', 'a', 'ou', 'ǔn', 'uái', 'uāi', 'ióng', 'ei',
    'ń', 'iá', 'iōng', 'üè', 'uē', 'uǎng', 'uǎ', 'o', 'uǎi', 'uě', 'ǘ', 'uo', 'iǒng',
    'ang', 'ia', 'u', 'üě',
})

DAILY_PHRASE_BLOCKLIST: frozenset[str] = frozenset({
    '你好你好', '谢谢谢谢', '哈哈哈哈', '呵呵呵呵', '嘿嘿嘿嘿',
    '今天天气', '明天天气', '现在几点', '打开音乐', '关闭音乐',
    '暂停播放', '继续播放', '下一首歌', '上一首歌', '调大音量',
    '调小音量', '关闭屏幕', '打开屏幕', '回家看看', '吃饭了没',
    '你在干嘛', '你好老师', '你好同学', '你好宝宝', '你好爸爸',
    '你好妈妈', '谢谢大家', '不用谢呀', '没有问题', '好的好的',
    '知道了呀', '请问一下', '早上好呀', '晚上好呀', '下午好呀',
    '晚安早睡', '我要睡觉', '几点起床', '设置闹钟', '取消闹钟',
})

_STRIP_MAP = str.maketrans('āáǎàēéěèīíǐìōóǒòūúǔùǖǘǚǜńǹ', 'aaaaeeeeiiiioooouuuuüüüünn')
_JUQX_UMLAUT = str.maketrans('üǖǘǚǜ', 'uūúǔù')
_TONE_GROUPS = (
    ('1', frozenset('āēīōūǖ')),
    ('2', frozenset('áéíóúǘń')),
    ('3', frozenset('ǎěǐǒǔǚ')),
    ('4', frozenset('àèìòùǜǹ')),
)

_PINYIN_LOCK = threading.Lock()
_PINYIN_TABLE: dict[str, tuple[str, ...]] | None = None


def _pinyin_file() -> Path:
    here = Path(__file__).resolve().with_name('thinksmart_wakeword_pinyin.txt')
    if here.is_file():
        return here
    return Path('/usr/local/bin/thinksmart_wakeword_pinyin.txt')


def _load_table() -> dict[str, tuple[str, ...]]:
    global _PINYIN_TABLE
    if _PINYIN_TABLE is not None:
        return _PINYIN_TABLE
    with _PINYIN_LOCK:
        if _PINYIN_TABLE is not None:
            return _PINYIN_TABLE
        tbl: dict[str, tuple[str, ...]] = {}
        p = _pinyin_file()
        for line in p.read_text(encoding='utf-8').splitlines():
            if not line or line.startswith('#'):
                continue
            ch, _, raw_rs = line.partition('\t')
            if ch and raw_rs:
                rs = tuple(r.strip() for r in raw_rs.split(',') if r.strip())
                if rs:
                    tbl[ch] = rs
        _PINYIN_TABLE = tbl
        return _PINYIN_TABLE


def label_of(raw: str) -> str:
    s = str(raw or '').strip()
    return s.split('@', 1)[1].strip() if '@' in s else s


def strip_tone(reading: str) -> str:
    s = unicodedata.normalize('NFC', str(reading or '').strip().lower()).translate(_STRIP_MAP)
    return s.replace('ü', 'v')


def tone_of(reading: str) -> int:
    s = unicodedata.normalize('NFC', str(reading or '').strip().lower())
    for num, chars in _TONE_GROUPS:
        if any(ch in chars for ch in s):
            return int(num)
    return 0


def split_pinyin_tokens(reading: str) -> list[str] | None:
    s = unicodedata.normalize('NFC', str(reading or '').strip().lower()).replace('v', 'ü')
    if not s:
        return None
    init = ''
    for cand in INITIALS:
        if s.startswith(cand):
            init = cand
            break
    final = s[len(init):]
    if init in ('j', 'q', 'x', 'y'):
        final = final.translate(_JUQX_UMLAUT)
    toks = [init, final] if (init and final) else ([final] if final else ([init] if init else []))
    if not toks or any(t not in KWS_TOKENS for t in toks):
        return None
    return toks


def format_raw_pinyin(raw: str) -> str:
    """Turn 'n ǐ h ǎo x iǎo zh ì @你好小智' into 'nǐ hǎo xiǎo zhì'."""
    head = str(raw or '').split('@', 1)[0].strip()
    if not head:
        return ''
    syls: list[str] = []
    cur = ''
    for tok in head.split():
        if cur:
            syls.append(cur + tok)
            cur = ''
        elif tok in INITIAL_SET:
            cur = tok
        else:
            syls.append(tok)
    if cur:
        syls.append(cur)
    return ' '.join(syls)


_NON_PINYIN_KWS_TOKENS: frozenset[str] = frozenset({'○', *(chr(c) for c in range(ord('A'), ord('Z') + 1))})


def is_valid_raw_keyword(raw: object) -> tuple[bool, str]:
    if not isinstance(raw, str):
        return False, '唤醒词格式错误'
    s = raw.strip()
    if '@' not in s or '\n' in s or '\r' in s:
        return False, '唤醒词格式错误'
    tok_part, lbl = s.split('@', 1)
    lbl = lbl.strip()
    if not lbl:
        return False, '唤醒词名称不能为空'
    if len(lbl) < MIN_WAKE_CHARS or len(lbl) > MAX_WAKE_CHARS or any(not ('\u4e00' <= ch <= '\u9fff') for ch in lbl):
        return False, f'唤醒词名称必须是 {MIN_WAKE_CHARS}～{MAX_WAKE_CHARS} 个简体汉字'
    toks = [t for t in tok_part.strip().split() if t]
    if not toks:
        return False, '唤醒词缺少拼音音素'
    syl_count = 0
    pending_init = ''
    for tok in toks:
        if tok not in KWS_TOKENS or tok in _NON_PINYIN_KWS_TOKENS:
            return False, f'唤醒词音素不受支持: {tok}'
        if pending_init:
            if tok in INITIAL_SET:
                return False, f'唤醒词声母「{pending_init}」缺少韵母'
            syl_count += 1
            pending_init = ''
        elif tok in INITIAL_SET:
            pending_init = tok
        else:
            syl_count += 1
    if pending_init:
        return False, f'唤醒词声母「{pending_init}」缺少韵母'
    if syl_count != len(lbl):
        return False, '唤醒词拼音音节数与汉字字数不一致'
    return True, ''


def analyze_wake_word(text: object, readings: list[str] | None = None) -> WakeWordAnalysis:
    """Validate custom wake-word text against Rules 1–4 and build Sherpa-ONNX keyword entry."""
    raw_text = str(text or '').strip()
    if not raw_text:
        return {'ok': False, 'error': '请输入 4～5 个常用简体汉字'}

    if any(ch.isspace() or not ('\u4e00' <= ch <= '\u9fff') for ch in raw_text):
        return {
            'ok': False,
            'error': '唤醒词仅限常用简体汉字，不支持空格、英文、数字或标点符号',
        }

    if len(raw_text) < MIN_WAKE_CHARS or len(raw_text) > MAX_WAKE_CHARS:
        return {
            'ok': False,
            'error': f'唤醒词字数必须固定为 {MIN_WAKE_CHARS}～{MAX_WAKE_CHARS} 个汉字（当前 {len(raw_text)} 字）',
        }

    table = _load_table()
    for ch in raw_text:
        if ch not in table:
            return {
                'ok': False,
                'error': f'「{ch}」不是支持的常用简体字或暂不支持该音调，请更换常用字',
            }

    if readings is not None:
        if not isinstance(readings, list) or len(readings) != len(raw_text):
            return {
                'ok': False,
                'error': '多音字读音列表长度与字数不一致',
            }

    chars_info: list[WakeCharInfo] = []
    chosen_readings: list[str] = []
    all_toks: list[str] = []

    for idx, ch in enumerate(raw_text):
        opts = list(table[ch])
        sel = opts[0]
        if readings is not None:
            req_r = unicodedata.normalize('NFC', str(readings[idx] or '').strip().lower())
            if req_r not in opts:
                return {
                    'ok': False,
                    'error': f'「{ch}」不支持读音「{req_r}」',
                }
            sel = req_r
        toks = split_pinyin_tokens(sel)
        if not toks:
            return {
                'ok': False,
                'error': f'「{ch}」读音「{sel}」暂不支持唤醒模型',
            }
        chosen_readings.append(sel)
        all_toks.extend(toks)
        chars_info.append({
            'ch': ch,
            'pinyin': sel,
            'options': opts,
            'poly': len(opts) > 1,
        })

    # Rule 3: Anti-false-wake checks
    toneless = [strip_tone(r) for r in chosen_readings]
    if len(set(raw_text)) == 1 or len(set(toneless)) == 1:
        return {
            'ok': False,
            'error': '不能全由同一个字或同一同音字重复组成，否则极易误唤醒',
            'chars': chars_info,
        }

    for i in range(len(raw_text) - 2):
        if raw_text[i] == raw_text[i + 1] == raw_text[i + 2] or toneless[i] == toneless[i + 1] == toneless[i + 2]:
            return {
                'ok': False,
                'error': '不能连续出现 3 个相同字或同音字，建议搭配更有区分度的词',
                'chars': chars_info,
            }

    if raw_text in DAILY_PHRASE_BLOCKLIST:
        return {
            'ok': False,
            'error': f'「{raw_text}」属于高频日常口语，容易在聊天或看电视时误唤醒，请换一个词',
            'chars': chars_info,
        }

    warnings: list[str] = []
    tones = [tone_of(r) for r in chosen_readings]
    if len(set(tones)) == 1:
        warnings.append('几个字的声调完全相同，建议混用三声或四声字以提升辨识度')
    if tones.count(0) >= 2:
        warnings.append('包含多个轻声字，部分场景下识别率可能偏低，可点击蓝色多音字切换带声调读音')

    raw_kw = f'{" ".join(all_toks)} @{raw_text}'
    return {
        'ok': True,
        'label': raw_text,
        'raw': raw_kw,
        'pinyin': ' '.join(chosen_readings),
        'chars': chars_info,
        'has_polyphone': any(bool(c['poly']) for c in chars_info),
        'warnings': warnings,
    }
