"""Fail-open wrapper around /usr/local/bin/thinksmart_plugins.py for thinksmart-client."""
from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

_PLUGINS_MOD = None


def _load_mod():
    global _PLUGINS_MOD
    if _PLUGINS_MOD is not None:
        return _PLUGINS_MOD
    for cand in (
        '/usr/local/bin/thinksmart_plugins.py',
        str(Path(__file__).resolve().parents[2] / 'system' / 'bin' / 'thinksmart_plugins.py'),
    ):
        if os.path.isfile(cand):
            try:
                spec = importlib.util.spec_from_file_location('thinksmart_plugins', cand)
                if spec and spec.loader:
                    mod = importlib.util.module_from_spec(spec)
                    sys.modules.setdefault('thinksmart_plugins', mod)
                    spec.loader.exec_module(mod)
                    _PLUGINS_MOD = mod
                    return mod
            except Exception:
                pass
    return None


def effective_flags(path=None) -> dict[str, bool]:
    m = _load_mod()
    return m.effective_flags(path=path) if m is not None else {}


def plugins_file_path(path=None) -> Path | None:
    m = _load_mod()
    return m.plugins_file_path(path=path) if m is not None else None


def has_profile() -> bool:
    m = _load_mod()
    return m is not None and m.plugins_file_path().is_file()


def is_plugin_enabled(plugin_id: str, path=None) -> bool:
    m = _load_mod()
    return m.is_plugin_enabled(plugin_id, path=path) if m is not None else True


def disabled_mcp_tools(path=None) -> set[str]:
    m = _load_mod()
    return m.disabled_mcp_tools(path=path) if m is not None else set()


def plugin_for_nav_page(page: str) -> str | None:
    m = _load_mod()
    return m.plugin_for_nav_page(page) if m is not None else None


def build_local_status(path=None) -> dict:
    m = _load_mod()
    if m is not None:
        return m.build_local_status(path=path)
    return {'ok': True, 'live': False, 'flags': {}, 'groups': [], 'plugins': [], 'presets': [], 'core': []}


async def call_plugin_ctl_async(payload: dict, timeout: float = 35.0) -> dict:
    m = _load_mod()
    if m is None:
        return {'ok': False, 'error': '插件控制模块未安装'}
    return await m.call_plugin_ctl_async(payload, timeout=timeout)


def validate_ctl_payload(body: dict) -> tuple[dict | None, str | None]:
    m = _load_mod()
    if m is None:
        return None, '插件控制模块未安装'
    if 'preset' in body and body['preset'] is not None:
        return None, '已取消快捷场景模板，请手动逐项开关插件'
    plg, err = m.expand_plugin_updates(body.get('plugins'))
    if not err and plg is not None:
        return {'action': 'set', 'plugins': plg}, None
    if isinstance(body.get('plugins'), dict):
        return None, err or '请求包含无效插件开关'
    return None, '请求需包含 plugins 开关字典'
