"""Extensible Home Theme Store catalog & per-theme dock ordering helpers for ThinkSmart View.

Shared single source of truth between thinksmart-home (port 8090/8095) and thinksmart-admin (:8097).
Theme selections and per-theme customizations are persisted inside `/var/lib/thinksmart-home/config.json`
so existing whole-system backup/restore and live mtime-based state sync work automatically with zero
new files or services.

To add a new theme in the future, append its descriptor (with its own `dock_slots` and `capabilities`)
to `HOME_THEMES_CATALOG` and implement its layout on the homepage.

2026-12-17 Claude r86: every theme with `dock_order` also keeps `dock_hidden` — the dock buttons the user switched
off in the theme store (saved per theme like the order, only written when not empty). They vanish from the
screen's dock and take no room; at least one button always stays.
"""
from __future__ import annotations

import json
import os
import stat
import time
from typing import Any

DEFAULT_THEME_ID = 'classic'
DEFAULT_OFF_PLUGINS = frozenset()

# 2026-12-17 Claude r84: the dock buttons are the same in every theme (画报 shows the dock after a tap), so the
# themes share one tuple; each theme still keeps its own saved order.
_SHARED_DOCK_SLOTS: tuple[dict[str, Any], ...] = (
    {'id': 'xiaozhi', 'title': '小智', 'color': '#7c8cff', 'desc': '语音助手对话入口', 'plugin_dep': None},
    {'id': 'music', 'title': '音乐', 'color': '#3ddc97', 'desc': '网易云音乐 / NAS 曲库 / 电台', 'plugin_dep': None},
    {'id': 'photos', 'title': '相框', 'color': '#f472b6', 'desc': '电子相框画廊与 NAS 照片同步', 'plugin_dep': 'photos'},
    {'id': 'focus', 'title': '专注睡眠', 'color': '#ff8a5c', 'desc': '番茄专注计时与白噪音助眠', 'plugin_dep': ('focus', 'sleep')},
    {'id': 'messages', 'title': '闹钟留言', 'color': '#f5c04a', 'desc': '闹钟 / 家庭留言 / 吃药提醒', 'plugin_dep': None},
    {'id': 'server', 'title': '服务器', 'color': '#5ab8ff', 'desc': 'Komari / 哪吒服务器监控', 'plugin_dep': 'monitor'},
    {'id': 'router', 'title': '软路由', 'color': '#38bdf8', 'desc': 'OpenWrt / Passwall 路由监控', 'plugin_dep': 'monitor'},
    {'id': 'settings', 'title': '设置', 'color': '#a3aec2', 'desc': '亮度、主题、网络与音量', 'plugin_dep': None},
)

HOME_THEMES_CATALOG: tuple[dict[str, Any], ...] = (
    {
        'id': 'classic',
        'name': '经典桌面',
        'en_name': 'Classic',
        'version': '1.0',
        'badge': '默认主题',
        'summary': '经典时间天气主屏 + 日历音乐双卡片 + 底部功能栏，支持横竖屏自适应与深浅色双模式。',
        'tags': ('横竖屏自适应', '深浅色双模式', '底栏可排序'),
        'preview_style': 'classic',
        'capabilities': {
            'dock_order': True,
        },
        'dock_slots': _SHARED_DOCK_SLOTS,
    },
    {
        'id': 'gallery',
        'name': '画报',
        'en_name': 'Gallery',
        'version': '1.0',
        'badge': '新主题',
        'summary': '平时照片铺满屏幕，只留远处也看得清的大字时间、天气和「接下来」；点一下浮出日历、音乐、留言和底栏，8 秒没碰又收起。没有照片时换成跟着天气和早晚变化的「天气画报」，夜里 0:00–6:30 只剩一个暗暖色时钟。',
        'tags': ('照片铺满', '点一下展开', '天气画报', '夜里暗钟', '横竖屏自适应'),
        'preview_style': 'gallery',
        'capabilities': {
            'dock_order': True,
            'backdrop': True,
        },
        'backdrops': (
            {'id': 'photos', 'title': '相框照片', 'desc': '轮流显示电子相框里的照片；没开相框或还没有照片时自动换成天气画报'},
            {'id': 'weather', 'title': '只用天气画报', 'desc': '不显示家里的照片，背景跟着天气和早中晚变化'},
        ),
        'dock_slots': _SHARED_DOCK_SLOTS,
    },
    {
        # 2026-12-17 Claude r85: 第三套主题。只换桌面页（home/web/buddy.js），点一下浮出的就是经典桌面，所以底栏同一套
        'id': 'buddy',
        'name': '小伙伴',
        'en_name': 'Buddy',
        'version': '1.0',
        'badge': '新主题',
        'summary': '黑底中间住着会动的小球「球球」（和 ESP32 小智屏幕上那个一样）：平时东张西望、眨眨眼；叫小智时睁大眼睛听，想问题时头顶转一圈光环，回答时嘴巴跟着声音一张一合，说到好笑的会笑、被夸会冒爱心；放歌跟着摇，夜里 0:00–6:30 犯困。戳它会眨眼，连戳会害羞。左上角一直有时间和天气，点空白处浮出经典桌面，8 秒没碰又回到球球。',
        'tags': ('会动的球球', '跟着说话变表情', '戳一戳', '点一下展开', '横竖屏自适应'),
        'preview_style': 'buddy',
        'capabilities': {
            'dock_order': True,
        },
        'dock_slots': _SHARED_DOCK_SLOTS,
    },
    {
        'id': 'spectrum',
        'name': '光谱',
        'en_name': 'Spectrum',
        'version': '1.0',
        'badge': '新主题',
        'summary': '让桌面音响的光环跟着音乐起伏。点光环沉浸听歌，点歌名看逐句歌词，点时间变成桌钟。右上角打开全部应用。',
        'tags': ('实时频谱', '六套光色', '全屏歌词', '沉浸桌钟', '横竖屏自适应'),
        'preview_style': 'spectrum',
        'capabilities': {'dock_order': True},
        'dock_slots': tuple(dict(s, plugin_dep='qqmusic') if s['id'] == 'music' else s
                            for s in _SHARED_DOCK_SLOTS),
        'app_extras': ('weather', 'calendar'),
    },
)

_THEME_MAP: dict[str, dict[str, Any]] = {t['id']: t for t in HOME_THEMES_CATALOG}


_spectrum_cache = (0.0, False)


def spectrum_active() -> bool:
    """For standalone pages which do not receive the kiosk theme broadcast."""
    global _spectrum_cache
    now = time.monotonic()
    if now < _spectrum_cache[0]:
        return _spectrum_cache[1]
    active = False
    try:
        fd = os.open('/var/lib/thinksmart-home/config.json', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as cfg:
            if stat.S_ISREG(os.fstat(fd).st_mode):
                raw = json.loads(cfg.read(1024 * 1024))
                active = isinstance(raw, dict) and raw.get('active_theme') == 'spectrum'
    except (OSError, ValueError, RecursionError):
        pass
    _spectrum_cache = now + 1.5, active
    return active


def list_theme_ids() -> tuple[str, ...]:
    return tuple(t['id'] for t in HOME_THEMES_CATALOG)


def get_theme_def(theme_id: object) -> dict[str, Any] | None:
    if not isinstance(theme_id, str):
        return None
    return _THEME_MAP.get(theme_id.strip())


def default_dock_order(theme_id: str = DEFAULT_THEME_ID) -> list[str]:
    tdef = get_theme_def(theme_id) or _THEME_MAP[DEFAULT_THEME_ID]
    return [str(slot['id']) for slot in (tdef.get('dock_slots') or ())]


def theme_backdrops(theme_id: object) -> tuple[str, ...]:
    """Backdrop ids a theme offers (画报: photos / weather), empty for themes without the capability."""
    tdef = get_theme_def(theme_id)
    if not tdef or not (tdef.get('capabilities') or {}).get('backdrop'):
        return ()
    return tuple(str(b['id']) for b in (tdef.get('backdrops') or ()))


def normalize_backdrop(theme_id: object, raw: object) -> str | None:
    """The saved backdrop when it is one the theme offers, else the theme's first (default) one; None if no backdrop."""
    ids = theme_backdrops(theme_id)
    if not ids:
        return None
    cand = raw.strip() if isinstance(raw, str) else ''
    return cand if cand in ids else ids[0]


def normalize_dock_order(theme_id: str, raw_order: object) -> list[str]:
    """Return a clean, deduplicated dock button order strictly matching `theme_id`'s valid slots.

    Any unknown or duplicate IDs are discarded; any valid slots omitted from `raw_order` (e.g. newly
    added features after an OTA update) are appended in the theme's default order so no button can
    ever disappear.
    """
    defaults = default_dock_order(theme_id)
    valid_set = set(defaults)
    out: list[str] = []
    seen: set[str] = set()
    if isinstance(raw_order, list):
        for item in raw_order:
            if not isinstance(item, str):
                continue
            sid = item.strip()
            if sid in valid_set and sid not in seen:
                out.append(sid)
                seen.add(sid)
    for sid in defaults:
        if sid not in seen:
            out.append(sid)
            seen.add(sid)
    return out


def normalize_dock_hidden(theme_id: str, raw_hidden: object) -> list[str]:
    """2026-12-17 Claude r86: the dock buttons switched off for `theme_id` — valid ids only, no duplicates, in the
    theme's default order. A list that would hide every button (broken config) counts as hiding nothing."""
    if not isinstance(raw_hidden, (list, tuple)):
        return []
    want = {x.strip() for x in raw_hidden if isinstance(x, str) and x.strip()}
    defaults = default_dock_order(theme_id)
    out = [sid for sid in defaults if sid in want]
    return out if len(out) < len(defaults) else []


def _plugin_on(plugin_flags: dict[str, Any] | None, pid: str) -> bool:
    flags = plugin_flags if isinstance(plugin_flags, dict) else {}
    if pid in flags:
        return flags[pid] is not False
    return pid not in DEFAULT_OFF_PLUGINS


def slot_visible_for_plugins(slot: dict[str, Any], plugin_flags: dict[str, Any] | None) -> bool:
    dep = slot.get('plugin_dep')
    if dep is None:
        return True
    if isinstance(dep, str):
        return _plugin_on(plugin_flags, dep)
    if isinstance(dep, (tuple, list)):
        return any(_plugin_on(plugin_flags, str(p)) for p in dep)
    return True


def extract_theme_store_state(raw_home_cfg: object) -> dict[str, Any]:
    """Extract normalized `{active_theme, themes}` from raw `/var/lib/thinksmart-home/config.json`."""
    raw = raw_home_cfg if isinstance(raw_home_cfg, dict) else {}
    raw_active = raw.get('active_theme')
    active_id = raw_active.strip() if isinstance(raw_active, str) and raw_active.strip() in _THEME_MAP else DEFAULT_THEME_ID
    raw_themes = raw.get('themes') if isinstance(raw.get('themes'), dict) else {}
    # Backward compatibility if legacy top-level dock_order ever existed
    legacy_dock = raw.get('dock_order') if isinstance(raw.get('dock_order'), list) else None

    themes_out: dict[str, dict[str, Any]] = {}
    # Preserve unknown/future theme dicts verbatim so downgrades or Theme #2/#3 configs are never lost
    for raw_tid, raw_val in raw_themes.items():
        if isinstance(raw_tid, str) and raw_tid not in _THEME_MAP and isinstance(raw_val, dict):
            themes_out[raw_tid] = dict(raw_val)
    for tdef in HOME_THEMES_CATALOG:
        tid = tdef['id']
        t_raw = raw_themes.get(tid) if isinstance(raw_themes.get(tid), dict) else {}
        cand_order = t_raw.get('dock_order')
        if cand_order is None and tid == DEFAULT_THEME_ID and legacy_dock is not None:
            cand_order = legacy_dock
        merged_t = dict(t_raw)
        merged_t['dock_order'] = normalize_dock_order(tid, cand_order)
        hid = normalize_dock_hidden(tid, t_raw.get('dock_hidden'))
        if hid:
            merged_t['dock_hidden'] = hid
        else:
            merged_t.pop('dock_hidden', None)
        bd = normalize_backdrop(tid, t_raw.get('backdrop'))
        if bd is not None:
            merged_t['backdrop'] = bd
        themes_out[tid] = merged_t
    return {
        'active_theme': active_id,
        'themes': themes_out,
    }


def active_home_theme_payload(raw_home_cfg: object) -> dict[str, Any]:
    """Return compact runtime payload broadcast via `/api/home/state` to the kiosk homepage."""
    st = extract_theme_store_state(raw_home_cfg)
    active_id = st['active_theme']
    t_cfg = st['themes'].get(active_id) or {'dock_order': default_dock_order(active_id)}
    out = {
        'active': active_id,
        'dock_order': list(t_cfg['dock_order']),
    }
    hid = list(t_cfg.get('dock_hidden') or ())
    if hid:
        out['dock_hidden'] = hid
    bd = normalize_backdrop(active_id, t_cfg.get('backdrop'))
    if bd is not None:
        out['backdrop'] = bd
    return out


def build_admin_themes_response(
    raw_home_cfg: object,
    plugin_flags: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build full Theme Store catalog & per-theme customizable slot state for the admin web UI."""
    st = extract_theme_store_state(raw_home_cfg)
    active_id = st['active_theme']
    items: list[dict[str, Any]] = []
    for tdef in HOME_THEMES_CATALOG:
        tid = tdef['id']
        defaults = default_dock_order(tid)
        cur_order = st['themes'][tid]['dock_order']
        cur_hidden = list(st['themes'][tid].get('dock_hidden') or ())
        slots_by_id = {str(s['id']): s for s in (tdef.get('dock_slots') or ())}
        ordered_slots = []
        for sid in cur_order:
            s = slots_by_id[sid]
            ordered_slots.append({
                'id': sid,
                'title': str(s['title']),
                'color': str(s['color']),
                'desc': str(s.get('desc') or ''),
                'visible': slot_visible_for_plugins(s, plugin_flags),
                'hidden': sid in cur_hidden,
            })
        tdef_bd = tuple(tdef.get('backdrops') or ()) if theme_backdrops(tid) else ()
        items.append({
            'id': tid,
            'name': str(tdef['name']),
            'en_name': str(tdef.get('en_name') or ''),
            'version': str(tdef.get('version') or '1.0'),
            'badge': str(tdef.get('badge') or ''),
            'summary': str(tdef.get('summary') or ''),
            'tags': list(tdef.get('tags') or ()),
            'preview_style': str(tdef.get('preview_style') or tid),
            'active': tid == active_id,
            'capabilities': dict(tdef.get('capabilities') or {}),
            'dock_order': list(cur_order),
            'default_dock_order': list(defaults),
            'is_default_order': cur_order == defaults,
            'dock_hidden': cur_hidden,
            'dock_slots': ordered_slots,
            **({'app_extras': [pid for pid in tdef['app_extras'] if _plugin_on(plugin_flags, pid)]}
               if 'app_extras' in tdef else {}),
            **({
                'backdrop': normalize_backdrop(tid, st['themes'][tid].get('backdrop')),
                'backdrops': [{'id': str(b['id']), 'title': str(b['title']), 'desc': str(b.get('desc') or '')} for b in tdef_bd],
            } if tdef_bd else {}),
        })
    return {
        'ok': True,
        'active_theme': active_id,
        'themes': items,
    }


def apply_theme_update(
    raw_home_cfg: object,
    patch: object,
) -> tuple[dict[str, Any] | None, str | None, str]:
    """Validate and apply a theme switch and/or per-theme dock_order update onto home config dict.

    Returns `(updated_cfg, error_message, success_message)`.
    Never discards existing keys (`city`, `extra_cities`, `city_ids`, or other themes' settings).
    """
    if not isinstance(patch, dict) or not patch:
        return None, '缺少有效的主题设置内容', ''

    allowed_keys = {'active_theme', 'theme_id', 'dock_order', 'reset_dock_order', 'backdrop', 'dock_hidden'}
    unknown = set(patch.keys()) - allowed_keys
    if unknown:
        return None, f'不支持的主题设置字段：{", ".join(sorted(unknown))}', ''

    cfg = dict(raw_home_cfg) if isinstance(raw_home_cfg, dict) else {}
    cur_store = extract_theme_store_state(cfg)
    active_id = cur_store['active_theme']
    themes_map = {tid: dict(val) for tid, val in cur_store['themes'].items()}

    msgs: list[str] = []

    if 'active_theme' in patch:
        cand_active = patch['active_theme']
        if not isinstance(cand_active, str) or cand_active.strip() not in _THEME_MAP:
            return None, '所选主题不存在', ''
        active_id = cand_active.strip()
        msgs.append(f'已切换至主题「{_THEME_MAP[active_id]["name"]}」')

    target_tid = active_id
    if 'theme_id' in patch:
        cand_tid = patch['theme_id']
        if not isinstance(cand_tid, str) or cand_tid.strip() not in _THEME_MAP:
            return None, '目标主题不存在', ''
        target_tid = cand_tid.strip()

    if patch.get('reset_dock_order') is True:
        if 'dock_order' in patch:
            return None, '不能同时指定 dock_order 与 reset_dock_order', ''
        if 'dock_hidden' in patch:
            return None, '不能同时指定 dock_hidden 与 reset_dock_order', ''
        tdef = _THEME_MAP[target_tid]
        if not (tdef.get('capabilities') or {}).get('dock_order'):
            return None, f'主题「{tdef["name"]}」不支持底栏按钮排序', ''
        themes_map[target_tid]['dock_order'] = default_dock_order(target_tid)
        # 2026-12-17 Claude r86: 恢复默认 = 默认顺序 + 按钮全部显示
        had_hidden = bool(themes_map[target_tid].pop('dock_hidden', None))
        msgs.append(f'已恢复「{tdef["name"]}」默认按钮顺序' + ('，隐藏的按钮也都放回来了' if had_hidden else ''))
    elif 'dock_order' in patch:
        tdef = _THEME_MAP[target_tid]
        if not (tdef.get('capabilities') or {}).get('dock_order'):
            return None, f'主题「{tdef["name"]}」不支持底栏按钮排序', ''
        raw_ord = patch['dock_order']
        if not isinstance(raw_ord, list) or not raw_ord or any(not isinstance(x, str) or not x.strip() for x in raw_ord):
            return None, '底栏按钮顺序格式无效', ''
        valid_ids = set(default_dock_order(target_tid))
        bad_ids = [x.strip() for x in raw_ord if x.strip() not in valid_ids]
        if bad_ids:
            return None, f'包含该主题不支持的功能按钮：{", ".join(bad_ids[:5])}', ''
        themes_map[target_tid]['dock_order'] = normalize_dock_order(target_tid, raw_ord)
        # 2026-12-17 Claude r84: 有两套主题以后，改的不一定是大屏正在用的那套
        if 'dock_hidden' not in patch:
            msgs.append(f'已保存「{tdef["name"]}」功能按钮顺序，' + ('大屏即将自动刷新' if target_tid == active_id else '换上这个主题后生效'))

    if 'dock_hidden' in patch:
        # 2026-12-17 Claude r86: 主题商店里每个底栏按钮的显示开关（关掉的按钮在大屏上不显示、不占位置）
        tdef = _THEME_MAP[target_tid]
        if not (tdef.get('capabilities') or {}).get('dock_order'):
            return None, f'主题「{tdef["name"]}」不支持调整底栏按钮', ''
        raw_hid = patch['dock_hidden']
        if not isinstance(raw_hid, list) or any(not isinstance(x, str) or not x.strip() for x in raw_hid):
            return None, '要隐藏的按钮格式无效', ''
        valid_ids = default_dock_order(target_tid)
        bad_ids = [x.strip() for x in raw_hid if x.strip() not in valid_ids]
        if bad_ids:
            return None, f'包含该主题不支持的功能按钮：{", ".join(bad_ids[:5])}', ''
        want = {x.strip() for x in raw_hid}
        hid = [sid for sid in valid_ids if sid in want]
        if len(hid) >= len(valid_ids):
            return None, '底栏至少要留一个按钮', ''
        if hid:
            themes_map[target_tid]['dock_hidden'] = hid
        else:
            themes_map[target_tid].pop('dock_hidden', None)
        msgs.append(f'已保存「{tdef["name"]}」的底栏' + (f'（{len(hid)} 个按钮不显示）' if hid else '（按钮全部显示）') + '，'
                    + ('大屏即将自动刷新' if target_tid == active_id else '换上这个主题后生效'))

    if 'backdrop' in patch:
        tdef = _THEME_MAP[target_tid]
        ids = theme_backdrops(target_tid)
        if not ids:
            return None, f'主题「{tdef["name"]}」没有可换的背景', ''
        cand_bd = patch['backdrop']
        if not isinstance(cand_bd, str) or cand_bd.strip() not in ids:
            return None, '背景选项无效', ''
        themes_map[target_tid]['backdrop'] = cand_bd.strip()
        bd_title = next((str(b['title']) for b in (tdef.get('backdrops') or ()) if b['id'] == cand_bd.strip()), cand_bd.strip())
        msgs.append(f'「{tdef["name"]}」的背景改成「{bd_title}」，' + ('大屏马上跟着变' if target_tid == active_id else '换上这个主题后生效'))

    if not msgs:
        return None, '没有检测到可保存的主题变更', ''

    cfg['active_theme'] = active_id
    cfg['themes'] = themes_map
    cfg.pop('dock_order', None)
    return cfg, None, '；'.join(msgs)
