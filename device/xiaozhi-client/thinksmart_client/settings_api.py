"""The settings page's API (127.0.0.1:8090, same origin): GET/POST /api/settings.

One place for every parameter the screen can change. The client answers for its own settings
(assistant.py); the others stay with the service that owns them and are asked over loopback, each
with that service's own checks: the voice gateway (音色、停顿、记忆), QQ音乐 (音质、助眠、温柔叫醒),
the home page (天气城市), 学习陪伴, and this device (状态、重启、关机). Secrets and URLs never pass here.
"""
import asyncio
import copy
import hashlib
import json
import os
import re
import secrets
import shutil
import time
from urllib.parse import urlencode

import aiohttp
from aiohttp import web

from . import __version__, assistant, plugins as _plugins
from .app import local_ip

try:
    from thinksmart_http import etag_matches as _etag_matches
except Exception:
    def _etag_matches(value: str | None, current: str) -> bool:
        return bool(value and value == current)

HOME, MUSIC = 'http://127.0.0.1:8095', 'http://127.0.0.1:8091'
MUSIC_KEYS = {'quality_level', 'max_cache_mb', 'radio_audio_mode', 'play_mode', 'wake', 'wake_time', 'sleep_volume'}
PARTS = ('assistant', 'music', 'home', 'system')
MAX_BODY = 16384
_ORIG_DISK_USAGE = shutil.disk_usage
_DISK_MEMO = [0.0, None]


def _reject_json_const(token: str):
    raise ValueError(f'non-finite JSON constant: {token}')


class Failed(Exception):
    """A change that didn't go through, with the sentence to show."""

    def __init__(self, text, status=502):
        super().__init__(text)
        self.status = status


def _read(path, limit=4096):
    try:
        with open(path, encoding='utf-8', errors='replace') as f:
            return f.read(limit)
    except OSError:
        return ''


_CPU_THERMAL_PATHS: list[str] | None = None
_ORIG_READ = _read
_FACTS_MEMO = [0.0, None]


def device_facts():
    """What the 「系统」 page shows about this device. Cheap reads only (/proc, /sys, statvfs)."""
    global _CPU_THERMAL_PATHS
    use_memo = shutil.disk_usage is _ORIG_DISK_USAGE and _read is _ORIG_READ
    now_f = time.monotonic()
    if use_memo and _FACTS_MEMO[1] is not None and now_f - _FACTS_MEMO[0] < 3.0:
        return copy.deepcopy(_FACTS_MEMO[1])
    mem = {}
    for line in _read('/proc/meminfo', 256).splitlines():
        k, _, rest = line.partition(':')
        if k in ('MemTotal', 'MemAvailable'):
            num = rest.strip().split(' ')[0]
            if num.isdigit():
                mem[k] = int(num) * 1024
                if len(mem) == 2:
                    break
    temps = []
    if _CPU_THERMAL_PATHS is None:
        found = []
        for i in range(24):
            kind = _read(f'/sys/class/thermal/thermal_zone{i}/type', 64)
            if kind.startswith('cpu'):
                found.append(f'/sys/class/thermal/thermal_zone{i}/temp')
        _CPU_THERMAL_PATHS = found
    for tp in _CPU_THERMAL_PATHS:
        raw = _read(tp, 32).strip()
        if raw.lstrip('-').isdigit():
            temps.append(int(raw) / 1000)
    try:
        if shutil.disk_usage is _ORIG_DISK_USAGE:
            now_m = time.monotonic()
            if _DISK_MEMO[1] is not None and now_m - _DISK_MEMO[0] < 10.0:
                disk = dict(_DISK_MEMO[1])
            else:
                du = shutil.disk_usage('/')
                disk = {'total': du.total, 'used': du.used}
                _DISK_MEMO[0] = now_m
                _DISK_MEMO[1] = disk
        else:
            du = shutil.disk_usage('/')
            disk = {'total': du.total, 'used': du.used}
    except OSError:
        disk = None
    up = _read('/proc/uptime', 64).split(' ')[0]
    out_facts = {'uptime': int(float(up)) if up else None, 'disk': disk,
                 'mem': {'total': mem.get('MemTotal'), 'available': mem.get('MemAvailable')} if mem.get('MemTotal') else None,
                 'temp': round(max(temps)) if temps else None, 'ip': local_ip(), 'version': __version__}
    if use_memo:
        _FACTS_MEMO[0] = now_f
        _FACTS_MEMO[1] = copy.deepcopy(out_facts)
    return out_facts


def register(app, client, origin_ok):
    lock = asyncio.Lock()
    _shared_get = app.get('_ts_get_http_session') if hasattr(app, 'get') else None
    _shared_timeout = app.get('_ts_timeout_for') if hasattr(app, 'get') else None
    _sess = None
    _local_timeouts = {}

    def _local_get_sess() -> aiohttp.ClientSession:
        nonlocal _sess
        if _sess is None or _sess.closed:
            _sess = aiohttp.ClientSession(trust_env=False)
        return _sess

    def _timeout_obj(sec: float):
        if _shared_timeout is not None:
            return _shared_timeout(sec)
        t = _local_timeouts.get(sec)
        if t is None:
            t = aiohttp.ClientTimeout(total=sec)
            _local_timeouts[sec] = t
        return t

    _get_sess = _shared_get if callable(_shared_get) else _local_get_sess

    async def _close_sess(_app):
        if _sess is not None and not _sess.closed:
            await _sess.close()

    app.on_cleanup.append(_close_sess)

    _ask_etag_cache: dict[str, tuple[str, dict]] = {}

    def _json_etag_resp(request, payload: dict) -> web.Response:
        raw = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        etag = f'"st-{hashlib.blake2b(raw, digest_size=8).hexdigest()}"'
        hdrs = {'Cache-Control': 'no-store', 'ETag': etag}
        if _etag_matches(request.headers.get('If-None-Match'), etag):
            return web.Response(status=304, headers=hdrs)
        return web.Response(body=raw, content_type='application/json', charset='utf-8', headers=hdrs)

    async def ask(url, body=None, timeout=4.0, headers=None):
        """(status, json or None) from a service on this device; (0, None) when it doesn't answer."""
        host = url.split('/', 3)[2]
        hdrs = {'Host': host, **(headers or {})}
        hit_e = _ask_etag_cache.get(url) if body is None else None
        if hit_e is not None:
            hdrs['If-None-Match'] = hit_e[0]
        try:
            s = _get_sess()
            t = _timeout_obj(timeout)
            req = s.get(url, headers=hdrs, timeout=t) if body is None else s.post(url, json=body, headers=hdrs, timeout=t)
            async with req as r:
                if body is None and r.status == 304 and hit_e is not None:
                    return 200, copy.deepcopy(hit_e[1])
                try:
                    data = await r.json(content_type=None)
                except Exception:
                    data = None
                out_d = data if isinstance(data, dict) else None
                if body is None and r.status == 200 and out_d is not None:
                    et = r.headers.get('ETag') if hasattr(r, 'headers') else None
                    if et:
                        if len(_ask_etag_cache) >= 16 and url not in _ask_etag_cache:
                            _ask_etag_cache.clear()
                        _ask_etag_cache[url] = (et, copy.deepcopy(out_d))
                elif body is not None:
                    _ask_etag_cache.clear()
                return r.status, out_d
        except Exception:
            return 0, None

    async def hub(body=None, timeout=6.0):
        return await ask(client.cfg['hub_http'] + '/kiosk/internal/voice', body, timeout, {'X-TS-Internal-Reload': '1'})

    async def must(what, url, body, timeout=6.0):
        st, data = await ask(url, body, timeout)
        if st == 200 and (data is None or data.get('ok', True)):
            return data or {}
        if st == 0:
            raise Failed(f'{what}没有响应，稍后再试')
        raise Failed(str((data or {}).get('error') or (data or {}).get('message') or f'{what}没接受这个改动'), 400 if st < 500 else 502)

    # ---- read ----

    async def read_assistant():
        st, voice = await hub()
        ok = st == 200 and bool((voice or {}).get('ok'))
        if ok:
            voice.pop('ok', None)
        return {'assistant': assistant.view(client.cfg), 'voice': voice if ok else None}

    async def read_music():
        (s1, m), (s2, sl) = await asyncio.gather(ask(MUSIC + '/api/music/status?omit_heavy=1', timeout=2.5),
                                                 ask(MUSIC + '/api/music/sleep_session', timeout=2.5))
        if s1 != 200 or not m:
            return {'music': None}
        prof = m.get('user_profile') if isinstance(m.get('user_profile'), dict) else {}
        ncm = m.get('netease_profile') if isinstance(m.get('netease_profile'), dict) else {}
        sub = m.get('subsonic') if isinstance(m.get('subsonic'), dict) else None
        nas_sources = m.get('nas_sources') if isinstance(m.get('nas_sources'), dict) else None
        # Older music services have no capability flag. An outage is not evidence of missing support.
        nas_supported = m.get('nas_supported')
        if nas_supported is not False and (sub is None or nas_sources is None):
            s3, sc = await ask(MUSIC + '/api/music/subsonic/config', timeout=2.0)
            if nas_supported is None and sub is None and nas_sources is None and s3 in (404, 405, 501):
                nas_supported = False
            if s3 == 200 and isinstance(sc, dict):
                if sub is None and isinstance(sc.get('subsonic'), dict):
                    sub = sc.get('subsonic')
                if nas_sources is None and isinstance(sc.get('nas_sources'), dict):
                    nas_sources = sc.get('nas_sources')
        def_sources = {
            'subsonic': {'enabled': False, 'protocol': 'subsonic', 'configured': False, 'active': False, 'name': 'NAS音乐', 'url': '', 'username': '', 'has_password': False, 'raw_stream': True},
            'fnmusic': {'enabled': False, 'protocol': 'fnmusic', 'configured': False, 'active': False, 'name': '飞牛音乐', 'url': '', 'username': '', 'has_password': False, 'raw_stream': True},
            'smb': {'enabled': False, 'protocol': 'smb', 'configured': False, 'active': False, 'name': 'SMB共享', 'url': '', 'username': '', 'has_password': False, 'raw_stream': True},
        }
        if not isinstance(nas_sources, dict):
            nas_sources = {
                **def_sources,
                **({'subsonic': sub} if isinstance(sub, dict) else {}),
            }
        else:
            nas_sources = {
                k: (nas_sources.get(k) if isinstance(nas_sources.get(k), dict) else def_sources[k])
                for k in ('subsonic', 'fnmusic', 'smb')
            }
        out = {'quality_level': m.get('quality_level') or 'lossless', 'max_cache_mb': m.get('max_cache_mb') or 200,
               'radio_audio_mode': m.get('radio_audio_mode') or 'hifi', 'play_mode': m.get('play_mode') or 'loop',
               'logged_in': bool(prof.get('userId') or prof.get('nickname')), 'vip': bool(prof.get('isVip')),
               'netease_logged_in': bool(ncm.get('userId')),
               'nas_supported': nas_supported,
               'subsonic': sub or def_sources['subsonic'],
               'nas_sources': nas_sources}
        if s2 == 200 and sl:
            out.update(sleep_volume=sl.get('sleep_volume') or 25, wake=sl.get('wake') is not False,
                       wake_time=sl.get('wake_time') or '06:30', wake_next=sl.get('wake_next'))
        return {'music': out}

    async def read_home():
        st, data = await ask(HOME + '/api/home/config', timeout=2.5)
        return {'home': {k: data.get(k) for k in ('city', 'extra_cities')} if st == 200 and data else None}

    async def read_system():
        facts = device_facts()
        return {'system': {**facts, **client.health(), 'mic': client.keys.mic_on, 'state': client.state}}

    readers = {'assistant': read_assistant, 'music': read_music, 'home': read_home, 'system': read_system}

    async def get(request):
        part = request.query.get('part') or ''
        if part == 'all':
            parts = await asyncio.gather(*(fn() for fn in readers.values()), return_exceptions=True)
            merged = {}
            for k, res in zip(readers.keys(), parts):
                if isinstance(res, dict):
                    merged.update(res)
                else:
                    merged[k] = None
            return _json_etag_resp(request, {'ok': True, **merged})
        if part not in readers:
            return web.json_response({'ok': False, 'error': '没有这一栏'}, status=404)
        return _json_etag_resp(request, {'ok': True, **await readers[part]()})

    # ---- change ----

    _saved_voice_snap = None

    async def _sync_hub_wakeup_words(labels: list[str]):
        base = ('你好小智', '小爱同学', '你好豆包', '小麦小麦', '小麦同学', '嘿你好呀')
        dedup = []
        for x in (*labels, *base):
            s = x.strip() if isinstance(x, str) else ''
            if s and s not in dedup:
                dedup.append(s)
        st_w, data_w = await hub({'values': {'wakeup_words': dedup[:12]}})
        if st_w == 200 and isinstance(data_w, dict) and data_w.get('ok') and 'tts' in data_w:
            return {k: v for k, v in data_w.items() if k not in ('ok', 'changed', 'note')}
        return None

    async def set_assistant(values, skip_hub_sync=False):
        nonlocal _saved_voice_snap
        _saved_voice_snap = None
        own = {k: v for k, v in values.items() if k in assistant.LIMITS or k in ('wake_words', 'custom_wake_words', 'wake_verify', 'wake_sound')}
        rest = {k: v for k, v in values.items() if k not in own}
        if own:
            try:
                await client.set_assistant(own)
            except ValueError as e:
                raise Failed(str(e), 400) from None
            if 'wake_words' in own and not skip_hub_sync:
                # the gateway answers these words with its own greeting: keep its list in step
                labels = [assistant.label_of(w) for w in client.cfg['wake_words']]
                snap = await _sync_hub_wakeup_words(labels)
                if snap is not None:
                    _saved_voice_snap = snap
        if rest:
            st, data = await hub({'values': rest}, timeout=20.0)
            if st != 200 or not (data or {}).get('ok'):
                raise Failed(str((data or {}).get('error') or '语音网关没有响应，稍后再试'), 400 if st == 400 else 502)
            if isinstance(data, dict) and 'tts' in data:
                _saved_voice_snap = {k: v for k, v in data.items() if k not in ('ok', 'changed', 'note')}
            return data.get('note') or ''
        return ''

    async def set_music(values):
        bad = set(values) - MUSIC_KEYS
        if bad:
            raise Failed(f'不支持的设置项：{sorted(bad)[0]}', 400)
        q = {k: values[k] for k in ('quality_level', 'max_cache_mb') if k in values}
        if q:
            if q.get('quality_level', 'hq') not in ('lossless', 'hq', 'standard'):
                raise Failed('没有这个音质', 400)
            await must('音乐服务', MUSIC + '/api/music/quality', q)
        if 'radio_audio_mode' in values:
            await must('音乐服务', MUSIC + '/api/music/radio/audio_mode', {'mode': values['radio_audio_mode']})
        if 'play_mode' in values:
            if values['play_mode'] not in ('loop', 'shuffle', 'single'):
                raise Failed('没有这个播放顺序', 400)
            await must('音乐服务', MUSIC + '/api/music/control', {'action': values['play_mode'], 'source': 'settings'})
        if 'sleep_volume' in values:
            await must('音乐服务', MUSIC + '/api/music/sleep_session', {'action': 'default_volume', 'volume': values['sleep_volume']})
        if 'wake' in values or 'wake_time' in values:
            body = {'action': 'wake'}
            if 'wake' in values:
                body['on'] = values['wake']
            if 'wake_time' in values:
                body['time'] = values['wake_time']
            return (await must('音乐服务', MUSIC + '/api/music/sleep_session', body)).get('message') or ''
        return ''

    async def set_home(values):
        res = await must('主页服务', HOME + '/api/home/config', values, timeout=15.0)
        city = str(values.get('city') or '').strip() if isinstance(values.get('city'), str) else ''
        if city:
            await hub({'values': {'weather_city': city}})
        return res.get('note') or ''

    async def set_system(values):
        act = values.get('action')
        if client.state != 'idle' or client.ring:
            raise Failed('正在对话或响铃，等结束了再操作', 409)
        if act == 'restart_hub':
            if getattr(client, 'hub', None) is not None and getattr(client.hub, 'connected', False):
                client._silent_close = True
                try:
                    await client.hub.close()
                except Exception:
                    pass
            st, data = await ask(client.cfg['hub_http'] + '/kiosk/internal/diag', {'action': 'restart_hub'}, 8.0,
                                 {'X-TS-Internal-Reload': '1'})
            if st != 200 or not (data or {}).get('ok'):
                raise Failed(str((data or {}).get('error') or '语音网关没有响应'), 409 if st == 409 else 502)
            return '语音网关正在重启，大约 15 秒'
        if act == 'restart_client':
            asyncio.get_running_loop().call_later(0.4, os._exit, 0)
            return '语音助手正在重启，大约 5 秒'
        if act == 'reboot':
            res = await client.reboot()
            if not res.get('ok'):
                raise Failed(res.get('error') or '没能重启', 409)
            return '正在重启设备'
        raise Failed('不支持的操作', 400)

    writers = {'assistant': set_assistant, 'music': set_music, 'home': set_home, 'system': set_system}

    async def post(request):
        nonlocal _saved_voice_snap
        if not origin_ok(request):
            return web.json_response({'ok': False, 'error': '仅限本机界面操作'}, status=403)
        if request.content_length and request.content_length > MAX_BODY:
            return web.json_response({'ok': False, 'error': '内容太长'}, status=413)
        chunks, total = [], 0
        try:
            while True:
                chunk = await request.content.read(8192)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_BODY:
                    return web.json_response({'ok': False, 'error': '内容太长'}, status=413)
                chunks.append(chunk)
            raw = b''.join(chunks).decode('utf-8')
            body = json.loads(raw, parse_constant=_reject_json_const)
            part, values = body['part'], body['values']
        except Exception:
            return web.json_response({'ok': False, 'error': '请求内容无法解析'}, status=400)
        if not isinstance(part, str) or part not in writers or not isinstance(values, dict) or not values:
            return web.json_response({'ok': False, 'error': '没有这一栏'}, status=404)
        try:
            async with lock:
                if part == 'assistant':
                    note = await set_assistant(values, skip_hub_sync=(request.headers.get('X-TS-Skip-Hub-Sync') == '1'))
                else:
                    note = await writers[part](values)
        except Failed as e:
            if part == 'assistant' and e.status >= 502:
                snap = {'assistant': assistant.view(client.cfg)}
            else:
                snap = await readers[part]()
                if part == 'assistant' and snap.get('voice') is None:
                    snap = {k: v for k, v in snap.items() if k != 'voice'}
            return web.json_response({'ok': False, 'error': str(e), **snap}, status=e.status)
        if part == 'assistant' and _saved_voice_snap is not None:
            fresh = {'assistant': assistant.view(client.cfg), 'voice': _saved_voice_snap}
            _saved_voice_snap = None
        else:
            fresh = await readers[part]()
        if part == 'assistant' and fresh.get('voice') is None:
            fresh = {k: v for k, v in fresh.items() if k != 'voice'}
        return web.json_response({'ok': True, 'note': note, 'at': int(time.time()), **fresh},
                                 headers={'Cache-Control': 'no-store'})

    async def cities_search(request):
        q = (request.query.get('q') or '').strip()[:30]
        if not q:
            return web.json_response({'ok': True, 'items': []}, headers={'Cache-Control': 'no-store'})
        st, data = await ask(HOME + '/api/home/cities/search?' + urlencode({'q': q}), timeout=7.0)
        if st == 200 and isinstance(data, dict) and data.get('ok'):
            return web.json_response({'ok': True, 'items': data.get('items') or []}, headers={'Cache-Control': 'no-store'})
        return web.json_response({'ok': False, 'items': [], 'error': '天气城市搜索暂时没有响应'}, status=502 if st == 0 else 400,
                                 headers={'Cache-Control': 'no-store'})

    async def music_subsonic(request):
        if not origin_ok(request):
            return web.json_response({'ok': False, 'error': '仅限本机界面操作'}, status=403)
        if request.content_length and request.content_length > MAX_BODY:
            return web.json_response({'ok': False, 'error': '内容太长'}, status=413)
        try:
            raw = await request.content.read(MAX_BODY + 1)
            if len(raw) > MAX_BODY:
                return web.json_response({'ok': False, 'error': '内容太长'}, status=413)
            body = json.loads(raw.decode('utf-8'), parse_constant=_reject_json_const)
            if not isinstance(body, dict):
                raise ValueError('not dict')
        except Exception:
            return web.json_response({'ok': False, 'error': '请求内容无法解析'}, status=400)
        act = str(body.get('action') or 'save').strip().lower()
        if act not in ('save', 'test'):
            return web.json_response({'ok': False, 'error': '不支持的操作类型'}, status=400,
                                     headers={'Cache-Control': 'no-store'})
        payload = {k: v for k, v in body.items() if k != 'action'}
        endpoint = '/api/music/subsonic/test' if act == 'test' else '/api/music/subsonic/config'
        st, data = await ask(MUSIC + endpoint, payload, timeout=14.0)
        if st == 0 or not isinstance(data, dict):
            return web.json_response({'ok': False, 'error': '音乐服务没有响应，稍后再试'}, status=502,
                                     headers={'Cache-Control': 'no-store'})
        if st != 200 or not data.get('ok'):
            return web.json_response({'ok': False, 'error': str(data.get('error') or '操作失败')},
                                     status=400 if 400 <= st < 500 else 502,
                                     headers={'Cache-Control': 'no-store'})
        out = dict(data)
        if act != 'test':
            out.update(await read_music())
        return web.json_response(out, headers={'Cache-Control': 'no-store'})

    async def wake_preview(request):
        if not origin_ok(request):
            return web.json_response({'ok': False, 'error': '仅限本机界面操作'}, status=403)
        try:
            raw = await request.content.read(MAX_BODY + 1)
            if len(raw) > MAX_BODY:
                return web.json_response({'ok': False, 'error': '内容太长'}, status=400)
            body = json.loads(raw.decode('utf-8'), parse_constant=_reject_json_const)
            if not isinstance(body, dict):
                raise ValueError('not dict')
        except Exception:
            return web.json_response({'ok': False, 'error': '请求内容无法解析'}, status=400)
        res = assistant.preview_custom_wake_word(body.get('text', ''), body.get('readings'))
        return web.json_response(res, headers={'Cache-Control': 'no-store'})

    async def wake_custom(request):
        if not origin_ok(request):
            return web.json_response({'ok': False, 'error': '仅限本机界面操作'}, status=403)
        try:
            raw = await request.content.read(MAX_BODY + 1)
            if len(raw) > MAX_BODY:
                return web.json_response({'ok': False, 'error': '内容太长'}, status=400)
            body = json.loads(raw.decode('utf-8'), parse_constant=_reject_json_const)
            if not isinstance(body, dict):
                raise ValueError('not dict')
        except Exception:
            return web.json_response({'ok': False, 'error': '请求内容无法解析'}, status=400)
        async with lock:
            try:
                mut = assistant.build_custom_mutation(
                    client.cfg,
                    body.get('action'),
                    text=body.get('text', ''),
                    readings=body.get('readings'),
                    raw=body.get('raw', ''),
                    activate=body.get('activate', True) is not False,
                )
                await client.set_assistant(mut['patch'])
            except ValueError as e:
                return web.json_response({'ok': False, 'error': str(e), 'assistant': assistant.view(client.cfg)},
                                         status=400, headers={'Cache-Control': 'no-store'})
            labels = [assistant.label_of(w) for w in client.cfg.get('wake_words') or []]
            await _sync_hub_wakeup_words(labels)
            return web.json_response({
                'ok': True,
                'note': mut['note'],
                'activated': mut['activated'],
                'item': mut['item'],
                'assistant': assistant.view(client.cfg),
            }, headers={'Cache-Control': 'no-store'})

    async def wake_test(request):
        if not origin_ok(request):
            return web.json_response({'ok': False, 'error': '仅限本机界面操作'}, status=403)
        if request.content_length and request.content_length > MAX_BODY:
            return web.json_response({'ok': False, 'error': '内容太长'}, status=413)
        try:
            raw = await request.content.read(MAX_BODY + 1)
            if len(raw) > MAX_BODY:
                return web.json_response({'ok': False, 'error': '内容太长'}, status=413)
            body = json.loads(raw.decode('utf-8'), parse_constant=_reject_json_const) if raw else {}
            if not isinstance(body, dict):
                raise ValueError('not dict')
        except Exception:
            return web.json_response({'ok': False, 'error': '请求内容无法解析'}, status=400)
        act = str(body.get('action') or 'start').strip().lower()
        if act not in ('start', 'stop'):
            return web.json_response({'ok': False, 'error': '不支持的试喊检测操作'},
                                     status=400, headers={'Cache-Control': 'no-store'})
        test_id = body.get('test_id')
        if 'test_id' in body and (not isinstance(test_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', test_id)):
            return web.json_response({'ok': False, 'error': '无效的试喊编号'},
                                     status=400, headers={'Cache-Control': 'no-store'})
        if act == 'stop':
            stopped = bool(client.stop_wake_test(test_id=test_id)) if hasattr(client, 'stop_wake_test') else False
            return web.json_response({'ok': True, 'active': False, 'stopped': stopped},
                                     headers={'Cache-Control': 'no-store'})
        if client.state != 'idle' or client.ring:
            return web.json_response({'ok': False, 'error': '当前正在通话或响铃，请稍后再试'},
                                     status=409, headers={'Cache-Control': 'no-store'})
        if callable(getattr(client, '_intercom_active', None)) and client._intercom_active():
            return web.json_response({'ok': False, 'error': '当前正在可视对讲中，请稍后再试'},
                                     status=409, headers={'Cache-Control': 'no-store'})
        if getattr(getattr(client, 'assistant_lock', None), 'locked', lambda: False)():
            return web.json_response({'ok': False, 'error': '正在切换唤醒词，请 2 秒后再试喊检测'},
                                     status=409, headers={'Cache-Control': 'no-store'})
        if getattr(getattr(client, 'keys', None), 'mic_on', True) is False:
            return web.json_response({'ok': False, 'error': '机身顶部麦克风开关已关闭，请先拨开麦克风开关再试喊检测'},
                                     status=409, headers={'Cache-Control': 'no-store'})
        test_id = test_id or secrets.token_hex(16)
        dur = client.start_wake_test(18.0, test_id=test_id) if hasattr(client, 'start_wake_test') else 18.0
        if not dur:
            return web.json_response({'ok': False, 'error': '本次试喊已取消，请重新开始'},
                                     status=409, headers={'Cache-Control': 'no-store'})
        return web.json_response({'ok': True, 'active': True, 'seconds': int(dur), 'test_id': test_id},
                                 headers={'Cache-Control': 'no-store'})

    app.router.add_get('/api/settings', get)
    app.router.add_post('/api/settings', post)
    app.router.add_get('/api/settings/cities', cities_search)
    app.router.add_post('/api/settings/music/subsonic', music_subsonic)
    app.router.add_post('/api/settings/wake/preview', wake_preview)
    app.router.add_post('/api/settings/wake/custom', wake_custom)
    app.router.add_post('/api/settings/wake/test', wake_test)
