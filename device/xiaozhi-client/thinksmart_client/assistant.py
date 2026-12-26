"""Settings page, 「小智」: the wake words (presets + custom), sensitivity, and follow-up time.

The client owns these (config.json). A change takes effect at once: app.Client builds a new keyword
spotter (kws.py) in a worker thread and swaps it in, no restart.
"""
import importlib.util
import pathlib
import sys

_WK_MOD = None


def _wake_mod():
    global _WK_MOD
    if _WK_MOD is not None:
        return _WK_MOD
    for cand in (
        '/usr/local/bin/thinksmart_wakeword.py',
        str(pathlib.Path(__file__).resolve().parents[2] / 'system' / 'bin' / 'thinksmart_wakeword.py'),
    ):
        if pathlib.Path(cand).is_file():
            try:
                spec = importlib.util.spec_from_file_location('thinksmart_wakeword', cand)
                if spec and spec.loader:
                    mod = importlib.util.module_from_spec(spec)
                    sys.modules.setdefault('thinksmart_wakeword', mod)
                    spec.loader.exec_module(mod)
                    _WK_MOD = mod
                    return mod
            except Exception:
                pass
    return None


PRESETS = (
    ('n ǐ h ǎo x iǎo zh ì @你好小智', '你好小智'),
    ('x iǎo ài t óng x ué @小爱同学', '小爱同学'),
    ('n ǐ h ǎo d òu b āo @你好豆包', '你好豆包'),
)
PRESET_RAWS = frozenset(p[0] for p in PRESETS)
MAX_ACTIVE_WAKE_WORDS = 2
MAX_CUSTOM_WAKE_WORDS = 5

# name -> (lowest, highest, decimals)
LIMITS = {
    'kws_threshold': (0.10, 0.60, 2),
    'kws_score': (1.0, 4.0, 1),
    'kws_gain_db': (0, 24, 0),
    'kws_paths': (4, 16, 0),
    'follow_up_seconds': (0, 30, 0),
}
LABELS = {'kws_threshold': '唤醒灵敏度', 'kws_score': '唤醒词加权', 'kws_gain_db': '远场增益',
          'kws_paths': '搜索宽度', 'follow_up_seconds': '回答完继续听'}
WAKE_SOUNDS = ('zai', 'chime', 'off')   # 叮+「在」, 只叮一声, 不出声
REBUILD = ('wake_words', 'kws_threshold', 'kws_score', 'kws_paths')   # these need a new keyword spotter


def label_of(word):
    return word.split('@', 1)[1].strip() if '@' in word else word.strip()


def wake_levels() -> list:
    """The three choices of 灵敏度: 防误醒, 默认, 高灵敏 (thinksmart_wakeword.WAKE_LEVELS)."""
    return [dict(lv) for lv in getattr(_wake_mod(), 'WAKE_LEVELS', ())]


def wake_level(cfg) -> str:
    """The choice the sensitivity belongs to: 'strict', 'default' or 'high'."""
    try:
        thr = float((cfg or {}).get('kws_threshold'))
    except (TypeError, ValueError):
        return 'default'
    of = getattr(_wake_mod(), 'wake_level', None)
    return of(thr)['id'] if of else 'default'


def wake_strictness(cfg) -> int:
    """How sure the second look has to be before it wakes: 2 防误醒, 1 默认, 0 高灵敏."""
    return {'strict': 2, 'high': 0}.get(wake_level(cfg), 1)


def _format_pinyin(raw):
    m = _wake_mod()
    if m is not None:
        return m.format_raw_pinyin(raw)
    return ''


def _is_valid_custom_raw(raw):
    m = _wake_mod()
    if m is None:
        return False, '自定义唤醒词模块未安装'
    return m.is_valid_raw_keyword(raw)


def _num(cfg, key):
    lo, hi, digits = LIMITS[key]
    try:
        v = float(cfg.get(key))
    except (TypeError, ValueError):
        v = lo
    v = max(lo, min(hi, v))
    return round(v, digits) if digits else int(v)


def _all_known_items(cfg):
    seen = set()
    items = []
    for raw, label in PRESETS:
        seen.add(raw)
        items.append((raw, label, False))
    for w in (cfg.get('custom_wake_words') or []):
        if isinstance(w, str) and w.strip():
            s = w.strip()
            if s not in seen:
                seen.add(s)
                items.append((s, label_of(s), s not in PRESET_RAWS))
    for w in (cfg.get('wake_words') or []):
        if isinstance(w, str) and w.strip():
            s = w.strip()
            if s not in seen:
                seen.add(s)
                items.append((s, label_of(s), s not in PRESET_RAWS))
    return items


def view(cfg):
    """What the settings page shows."""
    on = [w.strip() for w in cfg.get('wake_words') or [] if isinstance(w, str) and w.strip()]
    items = _all_known_items(cfg)
    return {
        'wake_words': [
            {
                'raw': raw,
                'label': label,
                'on': raw in on,
                'custom': is_custom,
                'pinyin': _format_pinyin(raw),
            }
            for raw, label, is_custom in items
        ],
        'wake_verify': str(cfg.get('wake_verify') or '') == 'hub',
        'wake_sound': cfg.get('wake_sound') if cfg.get('wake_sound') in WAKE_SOUNDS else 'zai',
        'max_active_wake_words': MAX_ACTIVE_WAKE_WORDS,
        'max_custom_wake_words': MAX_CUSTOM_WAKE_WORDS,
        'limits': {k: list(v[:2]) for k, v in LIMITS.items()},
        'wake_level': wake_level(cfg),
        'wake_levels': wake_levels(),
        **{k: _num(cfg, k) for k in LIMITS},
    }


def preview_custom_wake_word(text, readings=None):
    m = _wake_mod()
    if m is None:
        return {'ok': False, 'error': '自定义唤醒词模块未安装'}
    return m.analyze_wake_word(text, readings)


def build_custom_mutation(cfg, action, text='', readings=None, raw='', activate=True):
    """Compute a normalized patch for adding or deleting a custom wake word."""
    cur_active = [w.strip() for w in (cfg.get('wake_words') or []) if isinstance(w, str) and w.strip()]
    cur_custom = []
    for w in (cfg.get('custom_wake_words') or []):
        if isinstance(w, str) and w.strip() and w.strip() not in PRESET_RAWS and w.strip() not in cur_custom:
            cur_custom.append(w.strip())
    for w in cur_active:
        if w not in PRESET_RAWS and w not in cur_custom:
            cur_custom.append(w)

    act = str(action or '').strip().lower()
    if act == 'add':
        info = preview_custom_wake_word(text, readings)
        if not info.get('ok'):
            raise ValueError(str(info.get('error') or '自定义唤醒词不符合规则'))
        new_raw = str(info['raw'])
        new_lbl = str(info['label'])
        known_labels = {label_of(raw_x) for raw_x, _, _ in _all_known_items(cfg)}
        if new_raw in PRESET_RAWS or new_raw in cur_custom or new_lbl in known_labels:
            raise ValueError(f'列表中已有「{new_lbl}」，无需重复添加')
        if len(cur_custom) >= MAX_CUSTOM_WAKE_WORDS:
            raise ValueError(f'自定义唤醒词最多保存 {MAX_CUSTOM_WAKE_WORDS} 个，请先删除不用的')
        next_custom = cur_custom + [new_raw]
        next_active = list(cur_active)
        activated = False
        if activate and len(next_active) < MAX_ACTIVE_WAKE_WORDS:
            next_active.append(new_raw)
            activated = True
            note = f'已添加并启用唤醒词「{new_lbl}」'
        elif activate:
            note = f'已保存「{new_lbl}」；当前已启用 {MAX_ACTIVE_WAKE_WORDS} 个唤醒词，取消一个即可勾选启用'
        else:
            note = f'已添加自定义唤醒词「{new_lbl}」'
        return {
            'patch': {'custom_wake_words': next_custom, 'wake_words': next_active},
            'note': note,
            'activated': activated,
            'item': {
                'raw': new_raw,
                'label': new_lbl,
                'on': new_raw in next_active,
                'custom': True,
                'pinyin': info.get('pinyin') or _format_pinyin(new_raw),
            },
        }

    if act == 'delete':
        target_raw = str(raw or '').strip()
        if not target_raw:
            raise ValueError('缺少要删除的唤醒词')
        if target_raw in PRESET_RAWS:
            raise ValueError('官方预设唤醒词不能删除')
        if target_raw not in cur_custom and target_raw not in cur_active:
            raise ValueError('未找到该自定义唤醒词')
        lbl = label_of(target_raw)
        next_custom = [w for w in cur_custom if w != target_raw]
        next_active = [w for w in cur_active if w != target_raw]
        if not next_active:
            next_active = [PRESETS[0][0]]
        return {
            'patch': {'custom_wake_words': next_custom, 'wake_words': next_active},
            'note': f'已删除自定义唤醒词「{lbl}」',
            'activated': False,
            'item': None,
        }

    raise ValueError('不支持的唤醒词操作')


def normalize(cfg, changes, extra_known=None):
    """{config key: value} of what really changes. Raises ValueError with a sentence for the page."""
    if not isinstance(changes, dict) or not changes:
        raise ValueError('没有要保存的内容')
    out = {}
    for key, v in changes.items():
        if key == 'wake_words':
            known = (
                [p[0] for p in PRESETS]
                + [w for w in (cfg.get('wake_words') or []) if isinstance(w, str)]
                + [w for w in (cfg.get('custom_wake_words') or []) if isinstance(w, str)]
                + [w for w in (extra_known or []) if isinstance(w, str)]
            )
            if not isinstance(v, list):
                raise ValueError('唤醒词只能从列表里选')
            clean_in = [w.strip() if isinstance(w, str) else w for w in v]
            for w in clean_in:
                if not isinstance(w, str) or (w not in known and not _is_valid_custom_raw(w)[0]):
                    raise ValueError('唤醒词格式无效或不在列表中')
            words = [w for i, w in enumerate(clean_in) if w and w not in clean_in[:i]]
            if not words:
                raise ValueError('至少要留一个唤醒词')
            if len(words) > MAX_ACTIVE_WAKE_WORDS:
                raise ValueError(f'最多同时启用 {MAX_ACTIVE_WAKE_WORDS} 个唤醒词，请先取消一个')
            out[key] = words
        elif key == 'custom_wake_words':
            if not isinstance(v, list):
                raise ValueError('自定义唤醒词列表格式不对')
            customs = []
            for item in v:
                if not isinstance(item, str) or not item.strip():
                    raise ValueError('自定义唤醒词格式错误')
                s = item.strip()
                if s in PRESET_RAWS:
                    continue
                ok_raw, err_raw = _is_valid_custom_raw(s)
                if s not in (cfg.get('custom_wake_words') or []) and not ok_raw:
                    raise ValueError(err_raw or '自定义唤醒词音素无效')
                if s not in customs:
                    customs.append(s)
            if len(customs) > MAX_CUSTOM_WAKE_WORDS:
                raise ValueError(f'自定义唤醒词最多保存 {MAX_CUSTOM_WAKE_WORDS} 个')
            out[key] = customs
        elif key == 'wake_verify':
            if not isinstance(v, bool):
                raise ValueError('唤醒二次确认要是开或关')
            out[key] = 'hub' if v else ''
        elif key == 'wake_sound':
            if v not in WAKE_SOUNDS:
                raise ValueError('没有这个提示音')
            out[key] = v
        elif key in LIMITS:
            lo, hi, digits = LIMITS[key]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v:
                raise ValueError(f'{LABELS[key]}要是数字')
            if not lo <= v <= hi:
                raise ValueError(f'{LABELS[key]}要在 {lo}～{hi} 之间')
            out[key] = round(float(v), digits) if digits else int(v)
        else:
            raise ValueError(f'不支持的设置项：{key}')
    return {k: v for k, v in out.items() if v != cfg.get(k)}
