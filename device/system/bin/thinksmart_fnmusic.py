"""fnOS Music (飞牛音乐 / trim.music) native HTTP API client for ThinkSmart View.

Implements `/music/api/v1` authentication (SHA-256 password login + `music-token`
session cookie + `authx` MD5 request signature), library browsing (playlists,
albums, tracks, favorites, search), synced LRC lyrics, cover art proxy, and
Range-capable lossless audio streaming.

2026-12-10 Claude r32, compared with the published third-party clients (there is no official API document):
a session that ended is answered with HTTP 401/403 or with code 99999 or 120001; a refused password also with 120001.
"""
from __future__ import annotations

import contextlib
import hashlib
import http.client
import json
import math
import random
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

_SIGN_KEY = 'NDzZTVxnRKP8Z0jXg1VAMonaG8akvh'
_API_KEY = '6D5602D4-A342-4799-A0F0-BB795E7167D0'
_API_PREFIX = '/music/api/v1'
_MAX_API_BYTES = 4 * 1024 * 1024
_MAX_COVER_BYTES = 2 * 1024 * 1024
_COVER_CACHE_MAX = 48
_COVER_CACHE_BYTES = 4 * 1024 * 1024
_NEGATIVE_COVER_TTL = 300.0
_CACHE_ENTRY_MAX = 8
_STAR_CACHE_TTL = 20.0
_PL_CACHE_TTL = 45.0
_RASTER_TYPES = frozenset({'image/jpeg', 'image/png', 'image/webp', 'image/gif', 'image/avif', 'image/bmp'})
_LOSSLESS_FORMATS = frozenset({'FLAC', 'WAV', 'ALAC', 'APE', 'AIFF', 'DSF', 'DFF', 'WV'})
_SESSION_GONE = frozenset({99999, 120001, 401, 403})
_LYRIC_RANK = {1: 3, 2: 2, 4: 1}        # `source` of a lyric: inside the song, .lrc beside it, typed in by hand
_REFUSED_TTL = 60.0                     # do not send a password again that was just refused (the account could be locked)

_SESSION_LOCK = threading.Lock()
_SESSIONS: dict[str, dict[str, object]] = {}
_REFUSED: dict[str, tuple[float, str]] = {}
_LOGIN_LOCKS_GUARD = threading.Lock()
_LOGIN_LOCKS: dict[str, threading.Lock] = {}
_COVER_LOCK = threading.Lock()
_COVER_CACHE: dict[tuple[str, str, int], tuple[float, bytes | None, str]] = {}
_STAR_LOCK = threading.Lock()
_STAR_CACHE: dict[str, tuple[float, set[str], bool]] = {}
_STAR_GEN = 0
_PL_LOCK = threading.Lock()
_PL_CACHE: dict[str, tuple[float, list[dict]]] = {}
_CUE_CACHE_TTL = 1800.0
_CUE_META_TTL = 300.0
_CUE_FALLBACK_TTL = 30.0
_CUE_LOCK = threading.Lock()
_CUE_ALBUM_CACHE: dict[tuple[str, str], tuple[float, float, dict[str, dict]]] = {}
_CUE_PARTIAL_CACHE: dict[tuple[str, str], tuple[float, float, dict[str, dict]]] = {}
_CUE_META_CACHE: dict[tuple[str, str], tuple[float, list[dict]]] = {}
_CUE_IMAGE_DUR_CACHE: dict[tuple[str, str, str, int], tuple[float, float]] = {}
_CUE_WARMING: set[tuple[str, str]] = set()


def clear_caches() -> None:
    global _STAR_GEN
    with _SESSION_LOCK:
        _SESSIONS.clear()
        _REFUSED.clear()
    with _COVER_LOCK:
        _COVER_CACHE.clear()
    with _STAR_LOCK:
        _STAR_CACHE.clear()
        _STAR_GEN += 1
    with _PL_LOCK:
        _PL_CACHE.clear()
    with _CUE_LOCK:
        _CUE_ALBUM_CACHE.clear()
        _CUE_PARTIAL_CACHE.clear()
        _CUE_META_CACHE.clear()
        _CUE_IMAGE_DUR_CACHE.clear()
        _CUE_WARMING.clear()


def _login_lock_for(sig: str) -> threading.Lock:
    with _LOGIN_LOCKS_GUARD:
        lk = _LOGIN_LOCKS.get(sig)
        if lk is None:
            if len(_LOGIN_LOCKS) >= _CACHE_ENTRY_MAX * 2:
                for k in [k for k, v in list(_LOGIN_LOCKS.items()) if not v.locked()]:
                    _LOGIN_LOCKS.pop(k, None)
            lk = threading.Lock()
            _LOGIN_LOCKS[sig] = lk
        return lk


def _cap_put(cache: dict, key: str, val, max_entries: int = _CACHE_ENTRY_MAX) -> None:
    cache.pop(key, None)
    while len(cache) >= max_entries:
        cache.pop(next(iter(cache)), None)
    cache[key] = val


def _subsonic_helpers():
    import thinksmart_subsonic as ss
    return ss


def _base_url_of(raw_url: str) -> str:
    sp = urllib.parse.urlsplit(raw_url)
    host = sp.hostname or ''
    host_fmt = f'[{host}]' if ':' in host else host
    netloc = f'{host_fmt}:{sp.port}' if sp.port is not None else host_fmt
    base_path = re.sub(r'(?:/music/api/v1|/music|/trim\.music|/v)/?$', '', sp.path or '', flags=re.I).rstrip('/')
    return f'{sp.scheme}://{netloc}{base_path}'


def _cfg_sig(sub: dict) -> str:
    creds = ('fnmusic', sub.get('url'), sub.get('username'), sub.get('subsonic_password'))
    return hashlib.sha256(repr(creds).encode('utf-8')).hexdigest()


def _device_id(sig: str) -> str:
    return hashlib.md5(f'thinksmart-view:{sig}'.encode('utf-8')).hexdigest()


def _sign_request(method: str, pathname: str, params: dict | None, body_text: str) -> str:
    if method.upper() == 'GET':
        items = sorted((k, v) for k, v in (params or {}).items() if v is not None)
        data = '&'.join(f'{k}={v}' for k, v in items)
    else:
        data = body_text or ''
    nonce = str(random.randint(100000, 999999))
    ts = str(int(time.time() * 1000))
    digest = hashlib.md5(data.encode('utf-8')).hexdigest()
    raw = f'{_SIGN_KEY}_{pathname}_{nonce}_{ts}_{digest}_{_API_KEY}'
    sig = hashlib.md5(raw.encode('utf-8')).hexdigest()
    return f'nonce={nonce}&timestamp={ts}&sign={sig}'


def _open_checked(req: urllib.request.Request, timeout: float):
    ss = _subsonic_helpers()
    sp = urllib.parse.urlsplit(req.full_url)
    if not sp.hostname or not ss._is_allowed_subsonic_host(sp.hostname, resolve_dns=False):
        raise ValueError('服务器地址不允许访问（仅允许局域网或公网地址）')
    return ss._DIRECT_OPENER.open(req, timeout=timeout)


class _HttpStatus(RuntimeError):
    def __init__(self, code: int):
        super().__init__(f'飞牛音乐返回 HTTP {code}')
        self.code = code


def _session_gone(code, msg) -> bool:
    return code in _SESSION_GONE or 'token' in str(msg or '').lower()


def _cookie(token: str) -> str:
    return f'music-token={urllib.parse.quote(token, safe="")}'


def _raw_request(sub: dict, method: str, path: str, params: dict | None = None, body: dict | None = None, *, token: str = '', timeout: float = 6.0):
    ss = _subsonic_helpers()
    url_base = str(sub.get('url') or '').strip()
    norm_url, err = ss.validate_subsonic_url(url_base, resolve_dns=False)
    if err or not norm_url:
        raise ValueError(err or '飞牛音乐服务器地址无效')
    base_url = _base_url_of(norm_url)
    pathname = _API_PREFIX + path
    qs = urllib.parse.urlencode(
        [(k, str(v)) for k, v in (params or {}).items() if v is not None],
        quote_via=urllib.parse.quote,
    )
    full_url = f'{base_url}{pathname}' + (f'?{qs}' if qs else '')
    body_text = '' if body is None else json.dumps(body, ensure_ascii=False, separators=(',', ':'))
    headers = {
        'User-Agent': 'ThinkSmartView-FnMusic/1.0',
        'Accept': 'application/json',
        'authx': _sign_request(method, pathname, params, body_text),
    }
    if body is not None:
        headers['Content-Type'] = 'application/json'
    if token:
        headers['Cookie'] = _cookie(token)
    data_bytes = None if body is None else body_text.encode('utf-8')
    req = urllib.request.Request(full_url, data=data_bytes, headers=headers, method=method.upper())
    try:
        with _open_checked(req, timeout=timeout) as resp:
            raw = ss._read_bounded(resp, _MAX_API_BYTES)
    except urllib.error.HTTPError as e:
        with e:
            try:
                j = json.loads(e.read(4096).decode('utf-8', 'replace'))
            except Exception:
                j = None
        j = j if isinstance(j, dict) else {}
        if e.code in (401, 403) or _session_gone(j.get('code'), j.get('msg')):
            raise PermissionError('飞牛音乐登录会话已过期') from None
        if j.get('msg'):
            raise RuntimeError(ss._redact_err_text(j['msg'])) from None
        raise _HttpStatus(e.code) from None
    except (OSError, http.client.HTTPException) as e:      # URLError is an OSError
        raise RuntimeError(f'无法连接飞牛音乐：{ss.net_error_text(e)}') from None

    try:
        j = json.loads(raw.decode('utf-8'))
    except Exception:
        # without the music app (or on another port) the NAS answers every path with its web page
        raise RuntimeError('这个地址打开的不是飞牛音乐，请确认 NAS 上已安装并启动「飞牛音乐」，端口一般是 5666') from None
    if not isinstance(j, dict):
        raise RuntimeError('飞牛音乐响应格式异常')
    if j.get('code') in (0, 200):
        return j.get('data')
    msg = str(j.get('msg') or '').strip()
    if j.get('code') == 120002:
        raise RuntimeError('这个账号在飞牛音乐里已被停用')
    if _session_gone(j.get('code'), msg):
        raise PermissionError('飞牛音乐登录会话已过期')
    raise RuntimeError(ss._redact_err_text(msg) or f'飞牛音乐错误码 {j.get("code")}')


def _login(sub: dict, *, store: bool = True, timeout: float = 6.0) -> str:
    sig = _cfg_sig(sub)
    username = str(sub.get('username') or '').strip()
    password = str(sub.get('subsonic_password') or '')
    if not username or not password:
        raise ValueError('请先填写飞牛音乐账号和密码')
    with _SESSION_LOCK:
        was = _REFUSED.get(sig)
    if store and was and time.monotonic() - was[0] < _REFUSED_TTL:
        raise RuntimeError(was[1])
    pw_hash = hashlib.sha256(password.encode('utf-8')).hexdigest()
    try:
        data = _raw_request(
            sub,
            'POST',
            '/user/password-login',
            body={'username': username, 'password': pw_hash, 'deviceId': _device_id(sig)},
            token='',
            timeout=timeout,
        )
    except PermissionError:
        text = '飞牛音乐不接受这个用户名或密码。平时用 NAS 账号授权登录的，要先在飞牛音乐里给这个账号设置音乐密码'
        with _SESSION_LOCK:
            _cap_put(_REFUSED, sig, (time.monotonic(), text))
        raise RuntimeError(text) from None
    token = str((data or {}).get('userToken') or '').strip() if isinstance(data, dict) else ''
    if not token or any(c in token for c in ('\r', '\n', ';', '\x00')):
        raise RuntimeError('飞牛音乐登录失败：未返回有效会话令牌，请检查账号密码')
    with _SESSION_LOCK:
        _REFUSED.pop(sig, None)
        if store:
            _cap_put(_SESSIONS, sig, {'token': token, 'at': time.monotonic()})
    return token


def _get_token(sub: dict, *, force: bool = False, failed_token: str = '', isolate: bool = False, timeout: float = 6.0) -> str:
    if isolate:
        return _login(sub, store=False, timeout=timeout)
    sig = _cfg_sig(sub)
    if not force and not failed_token:
        with _SESSION_LOCK:
            ent = _SESSIONS.get(sig)
            if ent and (time.monotonic() - float(ent.get('at') or 0)) < 1800:
                return str(ent['token'])
    with _login_lock_for(sig):
        with _SESSION_LOCK:
            ent = _SESSIONS.get(sig)
            if force:
                _SESSIONS.pop(sig, None)
            elif ent and (time.monotonic() - float(ent.get('at') or 0)) < 1800:
                cur_tok = str(ent['token'])
                if not failed_token or cur_tok != failed_token:
                    return cur_tok
                _SESSIONS.pop(sig, None)
            elif ent is not None:
                _SESSIONS.pop(sig, None)
        return _login(sub, store=True, timeout=timeout)


def _with_token(sub: dict, timeout: float, call):
    """call(token); a session that the server no longer accepts is replaced once within the shared timeout budget."""
    deadline = time.monotonic() + max(1.0, float(timeout or 6.0))
    token = _get_token(sub, timeout=max(0.5, deadline - time.monotonic()))
    for last in (False, True):
        try:
            return call(token)
        except PermissionError:
            if last or time.monotonic() >= deadline:
                raise RuntimeError('飞牛音乐拒绝了这次请求，请检查这个账号的权限') from None
        except urllib.error.HTTPError as e:
            e.close()
            if last or e.code not in (401, 403) or time.monotonic() >= deadline:
                raise _HttpStatus(e.code) from None
        token = _get_token(sub, failed_token=token, timeout=max(0.5, deadline - time.monotonic()))


def _api(sub: dict, method: str, path: str, params: dict | None = None, body: dict | None = None, timeout: float = 6.0):
    deadline = time.monotonic() + max(1.0, float(timeout or 6.0))
    return _with_token(sub, timeout, lambda token: _raw_request(
        sub, method, path, params=params, body=body, token=token,
        timeout=max(0.5, deadline - time.monotonic())))


def _rows(data) -> list[dict]:
    rows = data.get('list') if isinstance(data, dict) else data
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def _cover_urls(cover_id: str) -> tuple[str, str]:
    cid = str(cover_id or '').strip()
    if not cid:
        return '', ''
    q = urllib.parse.quote(cid, safe='')
    return f'/api/music/subsonic/cover/{q}?size=500&source=fnmusic', f'/api/music/subsonic/cover/{q}?size=240&source=fnmusic'


def _num_int(val) -> int:
    if isinstance(val, bool) or val is None:
        return 0
    try:
        f = float(val)
    except (TypeError, ValueError, OverflowError):
        return 0
    return int(round(f)) if math.isfinite(f) and f >= 0 else 0


def _cue_source(row: dict) -> tuple[str, int]:
    spec = row.get('audioSpec')
    if not isinstance(spec, dict):
        return '', 0
    try:
        size = max(0, int(spec.get('size') or 0))
    except (TypeError, ValueError, OverflowError):
        size = 0
    return str(spec.get('path') or '').strip(), size


def _album_sequence(data) -> list[dict]:
    """Establish one sequence for the queue, metadata cache and image offsets."""
    rows = _rows(data)
    cue_rows = [r for r in rows if r.get('isCue')]
    if not cue_rows:
        return rows

    # Some tracks omit the size. Only inherit it from an unambiguous path.
    sizes: dict[str, set[int]] = {}
    for row in cue_rows:
        path, size = _cue_source(row)
        if path and size:
            sizes.setdefault(path, set()).add(size)

    # fnOS can omit the disc on individual tracks, even on a later disc.
    # Use a disc only when the other tags on that image agree.
    tags: dict[tuple[str, int], set[int]] = {}
    entries = []
    for row in cue_rows:
        path, size = _cue_source(row)
        known = sizes.get(path)
        if not size and known and len(known) == 1:
            size = next(iter(known))
            row = {**row, 'audioSpec': {**row['audioSpec'], 'size': size}}
        image = (path, size)
        disc = _num_int(row.get('discNo')) or _num_int(row.get('diskNo')) or _num_int(row.get('discNumber'))
        number = _num_int(row.get('trackNo')) or _num_int(row.get('trackNumber'))
        if disc and any(image):
            tags.setdefault(image, set()).add(disc)
        entries.append((image, disc, number, row))

    discs: dict[int, list] = {}
    for image, disc, number, row in entries:
        hints = tags.get(image)
        if not disc and hints and len(hints) == 1:
            disc = next(iter(hints))
        discs.setdefault(disc or 1, []).append((number, row))

    ordered = []
    for disc in sorted(discs):
        # Keep unnumbered tracks in their slots. Equal numbers retain API order.
        slots = discs[disc]
        numbered = iter(sorted((pair for pair in slots if pair[0]), key=lambda pair: pair[0]))
        ordered.extend(next(numbered)[1] if number else row for number, row in slots)
    # Only CUE entries participate in sorting. Keep ordinary tracks in place.
    sequence = iter(ordered)
    return [next(sequence) if row.get('isCue') else row for row in rows]


def _remember_cue_rows(key, rows, now):
    """Caller holds _CUE_LOCK. The list identity also guards in-flight probes."""
    old = _CUE_META_CACHE.get(key)
    if old and old[1] == rows:
        snapshot = old[1]
    else:
        _CUE_ALBUM_CACHE.pop(key, None)
        _CUE_PARTIAL_CACHE.pop(key, None)
        snapshot = [dict(row) for row in rows]
    _cap_put(_CUE_META_CACHE, key, (now, snapshot), max_entries=16)
    return snapshot


def _format_track(t: dict, server_name: str = '飞牛音乐') -> dict:
    guid = str(t.get('guid') or '').strip()
    title = str(t.get('title') or '未知歌曲').strip()
    artists_raw = t.get('artists') if isinstance(t.get('artists'), list) else []
    artist = ' / '.join(str(a.get('name') or '').strip() for a in artists_raw if isinstance(a, dict) and a.get('name')) or '未知歌手'
    album_obj = t.get('album') if isinstance(t.get('album'), dict) else {}
    album = str(album_obj.get('name') or '').strip()
    album_id = str(album_obj.get('guid') or t.get('albumGUID') or t.get('albumGuid') or '').strip()
    cover_id = str(album_obj.get('coverId') or t.get('coverId') or '').strip()
    cover, cover_thumb = _cover_urls(cover_id)
    dur_raw = t.get('duration')
    try:
        # fnOS Music API returns track duration in milliseconds
        dur_f = float(dur_raw) if (dur_raw is not None and not isinstance(dur_raw, bool)) else 0.0
        dur = max(0, min(86400, int(round(dur_f / 1000.0)))) if math.isfinite(dur_f) else 0
    except (TypeError, ValueError, OverflowError):
        dur = 0
    spec = t.get('audioSpec') if isinstance(t.get('audioSpec'), dict) else {}
    fmt = str(spec.get('format') or spec.get('container') or spec.get('codec') or '').upper().lstrip('.')
    bit_depth = _num_int(spec.get('bitDepth'))
    sr = _num_int(spec.get('sampleRate'))
    br = _num_int(spec.get('bitrate') or spec.get('bitRate'))
    if br > 10000:
        br = br // 1000
    is_lossless = fmt in _LOSSLESS_FORMATS
    if bit_depth >= 24 or sr >= 88200:
        badge = f'Hi-Res {fmt}' if fmt else 'Hi-Res'
    elif is_lossless:
        badge = f'无损 {fmt}'
    elif fmt and br:
        badge = f'{fmt} {br}k'
    else:
        badge = fmt or 'NAS'
    return {
        'mid': f'fn:{guid}',
        'subsonic_id': guid,
        'media_mid': '',
        'title': title,
        'artist': artist,
        'album': album,
        'cover': cover,
        'thumb': cover_thumb or cover,
        'duration': dur,
        'vip': False,
        'source': server_name or '飞牛音乐',
        'quality': badge,
        'url': None,
        'is_local': False,
        'is_live': False,
        'is_subsonic': True,
        'nas_source': 'fnmusic',
        **({'album_id': album_id} if album_id else {}),
        **({'is_cue': True} if t.get('isCue') else {}),
        **({'starred': True} if t.get('isFavorite') is True else {}),
    }


def _track_list(data, server_name: str) -> list[dict]:
    return [_format_track(r, server_name) for r in _rows(data) if r.get('guid') and r.get('accessStatus') in (None, 0)]


def ping(sub: dict, timeout: float = 6.0) -> dict[str, object]:
    ss = _subsonic_helpers()
    deadline = time.monotonic() + max(float(timeout or 6.0), 7.5)
    try:
        t1 = max(2.0, min(5.0, deadline - time.monotonic()))
        token = _get_token(sub, isolate=True, timeout=t1)
        t2 = max(2.0, deadline - time.monotonic())
        data = _raw_request(sub, 'GET', '/track/list', params={'page': 1, 'size': 1}, token=token, timeout=t2)
        total = _num_int(data.get('total')) if isinstance(data, dict) else 0
        ver = f'fnOS Music · {total} 首' if total else 'fnOS Music'
        return {
            'ok': True,
            'server_type': '飞牛音乐',
            'server_version': ver,
            'detail': f'曲库里有 {total} 首歌' if total else '',
            'api_version': 'v1',
            'open_subsonic': False,
        }
    except Exception as e:
        return {'ok': False, 'error': ss._redact_err_text(e) or '连接飞牛音乐失败'}


def get_playlists(sub: dict, timeout: float = 5.0, force: bool = False) -> tuple[list[dict], str | None]:
    sig = _cfg_sig(sub)
    now = time.monotonic()
    if not force:
        with _PL_LOCK:
            hit = _PL_CACHE.get(sig)
            if hit and (now - hit[0]) < _PL_CACHE_TTL:
                return [dict(x) for x in hit[1]], None

    name = str(sub.get('name') or '飞牛音乐').strip() or '飞牛音乐'
    builtin = [
        {'id': 'fnmusic:random', 'name': f'{name} · 随机漫游', 'count': None, 'cover': '', 'is_subsonic': True, 'nas_source': 'fnmusic', 'kind': 'random'},
        {'id': 'fnmusic:starred', 'name': f'{name} · 收藏红心', 'count': None, 'cover': '', 'is_subsonic': True, 'nas_source': 'fnmusic', 'kind': 'starred'},
        {'id': 'fnmusic:albums', 'name': f'{name} · 专辑列表', 'count': None, 'cover': '', 'is_subsonic': True, 'nas_source': 'fnmusic', 'kind': 'albums'},
    ]
    deadline = now + max(2.0, float(timeout or 5.0))
    try:
        data = _api(sub, 'GET', '/playlist/list', params={'page': 1, 'size': 200},
                    timeout=max(0.5, deadline - time.monotonic()))
        rows = [p for p in _rows(data) if p.get('guid')]
        counts = {str(p['guid']): _num_int(p['trackCount']) for p in rows if p.get('trackCount') is not None}
        missing = [str(p['guid']) for p in rows if str(p['guid']) not in counts]
        # The list often comes without the number of songs. How several ids have to be joined is not documented, so ask
        # for all of them first and then one by one, as long as that stays quick; a number that stays unknown is not shown.
        until = min(time.monotonic() + 1.5, deadline - 0.3)
        for ids in ([','.join(missing[:60])] if len(missing) > 1 else []) + missing[:12]:
            rem_b = min(until, deadline) - time.monotonic()
            if rem_b <= 0.15 or ids in counts:
                continue
            try:
                det = _api(sub, 'GET', '/playlist/batch-detail', params={'guids': ids},
                           timeout=min(float(timeout or 5.0), 2.0, max(0.5, rem_b)))
                rows_det = _rows(det)
                if not rows_det:
                    if ',' not in ids:
                        break
                    continue
                counts.update({str(p['guid']): _num_int(p['trackCount']) for p in rows_det if p.get('guid') and p.get('trackCount') is not None})
            except Exception:
                if ',' not in ids:
                    break
            if all(g in counts for g in missing):
                break
        custom = []
        for p in rows:
            pid = str(p['guid'])
            c1, _ = _cover_urls(str(p.get('coverId') or ''))
            custom.append({
                'id': f'fnmusic:pl:{pid}',
                'name': str(p.get('name') or '未命名歌单').strip(),
                'count': counts.get(pid),
                'cover': c1,
                'is_subsonic': True,
                'nas_source': 'fnmusic',
                'kind': 'playlist',
            })
        res = builtin + custom
        with _PL_LOCK:
            _cap_put(_PL_CACHE, sig, (time.monotonic(), [dict(x) for x in res]))
        return res, None
    except Exception as e:
        return [], _subsonic_helpers()._redact_err_text(e) or '获取飞牛音乐歌单失败'


def get_albums(sub: dict, album_type: str = 'newest', size: int = 40, offset: int = 0, timeout: float = 5.0) -> tuple[list[dict], str | None]:
    sz = max(1, min(100, int(size or 40)))
    page = max(1, int(offset or 0) // sz + 1)
    sort = 'name,asc' if album_type in ('alphabeticalByName', 'alphabeticalByArtist') else 'newTrackAddedAt,desc'
    try:
        if album_type == 'random':                          # any page of the whole library; the last one may be short
            first = _api(sub, 'GET', '/album/list', params={'page': 1, 'size': 1, 'sort': sort}, timeout=timeout)
            total_alb = _num_int(first.get('total') if isinstance(first, dict) else 0)
            page = random.randint(1, max(1, (total_alb + sz - 1) // sz))
        data = _api(sub, 'GET', '/album/list', params={'page': page, 'size': sz, 'sort': sort}, timeout=timeout)
        out = []
        for a in _rows(data):
            if not a.get('guid'):
                continue
            aid = str(a['guid'])
            arts = a.get('artists') if isinstance(a.get('artists'), list) else []
            art_name = ' / '.join(str(x.get('name') or '').strip() for x in arts if isinstance(x, dict) and x.get('name')) or '群星'
            c1, c2 = _cover_urls(str(a.get('coverId') or ''))
            yr = 0
            rel = str(a.get('releaseDate') or '')
            m_yr = re.match(r'^(\d{4})', rel)
            if m_yr:
                yr = int(m_yr.group(1))
            out.append({
                'id': aid,
                'pl_id': f'fnmusic:album:{aid}',
                'name': str(a.get('name') or '未知专辑').strip(),
                'artist': art_name,
                'song_count': _num_int(a.get('trackCount')),
                'year': yr if yr > 0 else None,
                'cover': c2 or c1,
                'nas_source': 'fnmusic',
            })
        if album_type == 'random':
            random.shuffle(out)
        elif album_type == 'alphabeticalByArtist':          # the server cannot sort by artist: within this page only
            out.sort(key=lambda x: x['artist'].lower())
        return out, None
    except Exception as e:
        return [], _subsonic_helpers()._redact_err_text(e) or '获取专辑列表失败'


def get_playlist_tracks_checked(sub: dict, pl_id: str, timeout: float = 6.0) -> tuple[list[dict], str | None]:
    ss = _subsonic_helpers()
    pid = str(pl_id or '').strip()
    for pref in ('fnmusic:', 'subsonic:'):
        if pid.startswith(pref):
            pid = pid[len(pref):]
            break
    name = str(sub.get('name') or '飞牛音乐').strip() or '飞牛音乐'
    try:
        if pid == 'starred':
            data = _api(sub, 'GET', '/favorite-track/list', params={'page': 1, 'size': 500, 'sort': 'favoriteAt,desc'}, timeout=timeout)
            tracks = _track_list(data, name)
            for tr in tracks:
                tr['starred'] = True
            return tracks, None
        if pid in ('newest', 'recent'):
            data = _api(sub, 'GET', '/track/list', params={'page': 1, 'size': 120, 'sort': 'createdAt,desc'}, timeout=timeout)
            return _track_list(data, name), None
        if pid == 'random':
            data = _api(sub, 'GET', '/track/list', params={'page': 1, 'size': 200}, timeout=timeout)
            tracks = _track_list(data, name)
            total = _num_int(data.get('total')) if isinstance(data, dict) else 0
            if total > 200:
                rand_page = random.randint(1, (total + 199) // 200)
                if rand_page > 1:
                    with contextlib.suppress(Exception):
                        data2 = _api(sub, 'GET', '/track/list', params={'page': rand_page, 'size': 200}, timeout=timeout)
                        sampled = _track_list(data2, name)
                        tracks = sampled if len(sampled) >= 80 else sampled + tracks      # the last page may hold only a few
            random.shuffle(tracks)
            return tracks[:80], None
        if pid.startswith('album:'):
            aid = pid[len('album:'):]
            if not ss._SONG_ID_RE.fullmatch(aid):
                return [], '无效专辑 ID'
            data = _api(sub, 'GET', '/track/album-detail/list', params={'albumGUID': aid, 'page': 1, 'size': 500, 'sort': 'trackNo,asc'}, timeout=timeout)
            raw_rows = _album_sequence(data)
            tracks = _track_list(raw_rows, name)
            for tr in tracks:
                tr.setdefault('album_id', aid)
            key = (_cfg_sig(sub), aid)
            has_cue = any(tr.get('is_cue') for tr in tracks)
            now_c = time.monotonic()
            with _CUE_LOCK:
                if has_cue or key in _CUE_META_CACHE or key in _CUE_ALBUM_CACHE:
                    _remember_cue_rows(key, raw_rows, now_c)
                hit_a = _CUE_ALBUM_CACHE.get(key)
                need_warm = has_cue and not (hit_a and hit_a[1] >= _CUE_CACHE_TTL and (now_c - hit_a[0]) < hit_a[1])
            if need_warm:
                with contextlib.suppress(Exception):
                    threading.Thread(
                        target=_warm_album_cue,
                        args=(dict(sub), aid, min(float(timeout or 6.0), 6.0)),
                        daemon=True,
                        name='fn-cue-warm',
                    ).start()
            return tracks, None
        if pid.startswith('pl:'):
            real_id = pid[len('pl:'):]
            if not ss._SONG_ID_RE.fullmatch(real_id):
                return [], '无效歌单 ID'
            data = _api(sub, 'GET', '/track/playlist-detail/list', params={'playlistGUID': real_id, 'page': 1, 'size': 500, 'sort': 'trackAddedAt,asc'}, timeout=timeout)
            return _track_list(data, name), None
        return [], '未知歌单 ID'
    except Exception as e:
        return [], ss._redact_err_text(e) or '获取歌单曲目失败'


def search_songs_checked(sub: dict, query: str, limit: int = 30, offset: int = 0, timeout: float = 5.0) -> tuple[list[dict], str | None]:
    q = str(query or '').strip()
    if not q:
        return [], None
    name = str(sub.get('name') or '飞牛音乐').strip() or '飞牛音乐'
    try:
        off = max(0, int(offset or 0))
        lim = max(1, min(100, int(limit or 30)))
        data = _api(sub, 'GET', '/search/track', params={'q': q, 'page': off // lim + 1, 'size': lim}, timeout=timeout)
        tracks = _track_list(data, name)[:lim]
        if not tracks and off == 0:
            ss = _subsonic_helpers()
            alt_q = ss.query_cjk_fallback(q) if hasattr(ss, 'query_cjk_fallback') else ''
            if alt_q:
                try:
                    data2 = _api(sub, 'GET', '/search/track', params={'q': alt_q, 'page': 1, 'size': lim}, timeout=min(float(timeout or 5.0), 4.0))
                    tracks = _track_list(data2, name)[:lim]
                except Exception:
                    pass
        return tracks, None
    except Exception as e:
        return [], _subsonic_helpers()._redact_err_text(e) or '搜索飞牛音乐失败'


def _choose_lyrics(data) -> list[dict]:
    """In the order of the official web page: the preferred one, then inside the song > .lrc file > typed in,
    newest first; lyrics with times before plain text."""
    ss = _subsonic_helpers()
    rows = [r for r in _rows(data) if str(r.get('content') or '').strip()]
    rows.sort(key=lambda r: (_LYRIC_RANK.get(r.get('source'), 0), _num_int(r.get('updatedAt')), _num_int(r.get('createdAt'))), reverse=True)
    preferred = str(data.get('preferred') or '') if isinstance(data, dict) else ''
    rows.sort(key=lambda r: not preferred or str(r.get('guid') or '') != preferred)
    plain: list[dict] = []
    for r in rows:
        text = re.sub(r'\n*\[awlrc:[\s\S]*$', '', str(r['content']))
        early = r.get('offset')
        early = int(early) if isinstance(early, (int, float)) and not isinstance(early, bool) and abs(early) < 600000 else 0
        tag = ss._LRC_OFFSET_RE.search(text) if early else None
        if tag:                      # with an own offset set in 飞牛, its page counts the tag the other way round
            text, early = text.replace(tag.group(0), '', 1), early - int(tag.group(1))
        lines = ss.lyric_lines(text, early)
        if lines and (not lines[0].get('unsynced') or (preferred and str(r.get('guid') or '') == preferred)):
            return lines
        plain = plain or lines
    return plain


def get_lyrics(sub: dict, song_id: str, timeout: float = 4.0) -> list[dict]:
    sid = str(song_id or '').strip()
    if not sid:
        return []
    try:
        return _choose_lyrics(_api(sub, 'GET', '/lyric/list', params={'trackGUID': sid}, timeout=timeout))
    except Exception:
        return []


def is_starred(sub: dict, song_id: str, timeout: float = 4.0) -> bool | None:
    sid = str(song_id or '').strip()
    if not sid:
        return False
    sig = _cfg_sig(sub)
    now = time.monotonic()
    with _STAR_LOCK:
        start_gen = _STAR_GEN
        hit = _STAR_CACHE.get(sig)
        if hit and (now - hit[0]) < _STAR_CACHE_TTL:
            if sid in hit[1]:
                return True
            if len(hit) < 3 or hit[2]:
                return False
    try:
        ids: set[str] = set()
        deadline = time.monotonic() + min(max(float(timeout or 4.0), 3.0), 8.0)
        complete = False
        timed_out = False
        hit_page_cap = False
        for page in range(1, 9):
            rem = deadline - time.monotonic()
            if rem <= 0:
                timed_out = True
                break
            data = _api(
                sub,
                'GET',
                '/favorite-track/list',
                params={'page': page, 'size': 500, 'sort': 'favoriteAt,desc'},
                timeout=max(1.0, min(timeout, rem)),
            )
            rows = _rows(data)
            ids.update(str(r['guid']) for r in rows if r.get('guid'))
            if len(rows) < 500:
                complete = True
                break
            if sid in ids:
                break
            if page == 8:
                hit_page_cap = True
        with _STAR_LOCK:
            if _STAR_GEN == start_gen:
                existing = _STAR_CACHE.get(sig)
                merged_ids = set(ids)
                if not complete and existing and (time.monotonic() - existing[0]) < _STAR_CACHE_TTL:
                    merged_ids.update(existing[1])
                usable_neg = complete or hit_page_cap
                _cap_put(_STAR_CACHE, sig, (time.monotonic(), merged_ids, usable_neg))
        if sid in ids:
            return True
        return None if (timed_out and not complete) else False
    except Exception:
        return None


def set_star(sub: dict, song_id: str, on: bool, timeout: float = 4.0) -> dict[str, object]:
    global _STAR_GEN
    sid = str(song_id or '').strip()
    if not sid:
        return {'ok': False, 'error': '无效歌曲 ID'}
    try:
        _api(
            sub,
            'POST',
            '/favorite-track/create' if on else '/favorite-track/delete',
            body={'trackGUID': sid},
            timeout=timeout,
        )
        sig = _cfg_sig(sub)
        with _STAR_LOCK:
            _STAR_GEN += 1
            ent = _STAR_CACHE.get(sig)
            if ent:
                if on:
                    ent[1].add(sid)
                else:
                    ent[1].discard(sid)
        return {'ok': True, 'liked': bool(on), 'message': '已收藏到飞牛音乐' if on else '已取消飞牛音乐收藏'}
    except Exception as e:
        return {'ok': False, 'error': _subsonic_helpers()._redact_err_text(e) or '收藏操作失败'}


def _media_request(sub: dict, path: str, params: dict, token: str, extra: dict | None = None) -> urllib.request.Request:
    ss = _subsonic_helpers()
    norm_url, err = ss.validate_subsonic_url(str(sub.get('url') or ''), resolve_dns=False)
    if err or not norm_url:
        raise ValueError(err or '飞牛音乐服务器地址无效')
    pathname = _API_PREFIX + path
    url = f'{_base_url_of(norm_url)}{pathname}?{urllib.parse.urlencode(params, quote_via=urllib.parse.quote)}'
    return urllib.request.Request(url, method='GET', headers={
        'User-Agent': 'ThinkSmartView-FnMusic/1.0',
        'Accept-Encoding': 'identity',
        'Cookie': _cookie(token),
        'authx': _sign_request('GET', pathname, params, ''),
        **(extra or {}),
    })


def _skip_id3v2_prefix(buf: bytes) -> int:
    if len(buf) >= 10 and buf[:3] == b'ID3' and buf[3] < 0xFF and buf[4] < 0xFF and all(b < 0x80 for b in buf[6:10]):
        flags = buf[5]
        tag_sz = ((buf[6] & 0x7F) << 21) | ((buf[7] & 0x7F) << 14) | ((buf[8] & 0x7F) << 7) | (buf[9] & 0x7F)
        return 10 + tag_sz + (10 if (buf[3] == 4 and (flags & 0x10)) else 0)
    return 0


def _parse_image_duration_from_header(buf: bytes, total_bytes: int | None = None) -> float:
    """Parse exact floating-point duration from lossless whole-image headers (FLAC/WAV/RF64/APE)."""
    if not buf or len(buf) < 16:
        return 0.0
    max_dur = 86400.0 * 2.0
    id3_off = _skip_id3v2_prefix(buf)

    # 1. FLAC STREAMINFO
    flac_off = 0 if buf[:4] == b'fLaC' else (id3_off if id3_off + 4 <= len(buf) and buf[id3_off:id3_off + 4] == b'fLaC' else -1)
    if flac_off >= 0:
        pos = flac_off + 4
        for _ in range(32):
            if pos + 4 > len(buf):
                break
            hdr = buf[pos]
            is_last = bool(hdr & 0x80)
            btype = hdr & 0x7F
            blen = int.from_bytes(buf[pos + 1:pos + 4], 'big')
            s = pos + 4
            if btype == 0 and blen >= 34 and s + 18 <= len(buf):
                word = int.from_bytes(buf[s + 10:s + 18], 'big')
                sr = (word >> 44) & 0xFFFFF
                total_samples = word & 0xFFFFFFFFF
                if sr > 0 and total_samples > 0:
                    dur = total_samples / float(sr)
                    return dur if math.isfinite(dur) and 0.0 < dur < max_dur else 0.0
                return 0.0
            pos = s + blen
            if is_last:
                break
        return 0.0

    # 2. WAV RIFF/RF64 WAVE
    if len(buf) >= 44 and buf[:4] in (b'RIFF', b'RF64') and buf[8:12] == b'WAVE':
        is_rf64 = buf[:4] == b'RF64'
        pos = 12
        byte_rate = 0
        data_sz = 0
        ds64_data_sz = 0
        for _ in range(32):
            if pos + 8 > len(buf):
                break
            cid = buf[pos:pos + 4]
            csz = int.from_bytes(buf[pos + 4:pos + 8], 'little')
            body_pos = pos + 8
            if cid == b'ds64' and is_rf64 and csz >= 24 and body_pos + 16 <= len(buf):
                ds64_data_sz = int.from_bytes(buf[body_pos + 8:body_pos + 16], 'little')
            elif cid == b'fmt ' and csz >= 16 and body_pos + 12 <= len(buf):
                byte_rate = int.from_bytes(buf[body_pos + 8:body_pos + 12], 'little')
            elif cid == b'data':
                if csz == 0xFFFFFFFF:
                    if is_rf64 and ds64_data_sz > 0:
                        data_sz = ds64_data_sz
                    elif total_bytes and total_bytes > body_pos:
                        data_sz = total_bytes - body_pos
                    else:
                        return 0.0
                else:
                    data_sz = csz
            if csz == 0xFFFFFFFF:
                if cid == b'data':
                    break
                return 0.0
            step = 8 + csz + (csz & 1)
            if step < 8:
                break
            pos += step
        if byte_rate > 0 and data_sz > 0:
            dur = data_sz / float(byte_rate)
            return dur if math.isfinite(dur) and 0.0 < dur < max_dur else 0.0
        return 0.0

    # 3. Monkey's Audio APE v3.80+ / v3.98+ ("MAC ")
    ape_off = 0 if buf[:4] == b'MAC ' else (id3_off if id3_off + 12 <= len(buf) and buf[id3_off:id3_off + 4] == b'MAC ' else -1)
    if ape_off >= 0 and ape_off + 12 <= len(buf):
        ver = int.from_bytes(buf[ape_off + 4:ape_off + 6], 'little')
        if ver >= 3980:
            desc_bytes = int.from_bytes(buf[ape_off + 8:ape_off + 12], 'little')
            hdr_off = ape_off + desc_bytes
            if desc_bytes >= 52 and hdr_off + 24 <= len(buf):
                hdr_b = buf[hdr_off:hdr_off + 24]
                blocks_per_frame = int.from_bytes(hdr_b[4:8], 'little')
                final_frame_blocks = int.from_bytes(hdr_b[8:12], 'little')
                total_frames = int.from_bytes(hdr_b[12:16], 'little')
                sample_rate = int.from_bytes(hdr_b[20:24], 'little')
                if total_frames >= 1 and blocks_per_frame > 0 and sample_rate > 0:
                    total_samples = (total_frames - 1) * blocks_per_frame + final_frame_blocks
                    if total_samples > 0:
                        dur = total_samples / float(sample_rate)
                        return dur if math.isfinite(dur) and 0.0 < dur < max_dur else 0.0
        elif 3800 <= ver < 3980 and ape_off + 32 <= len(buf):
            comp = int.from_bytes(buf[ape_off + 6:ape_off + 8], 'little')
            sample_rate = int.from_bytes(buf[ape_off + 12:ape_off + 16], 'little')
            total_frames = int.from_bytes(buf[ape_off + 24:ape_off + 28], 'little')
            final_frame_blocks = int.from_bytes(buf[ape_off + 28:ape_off + 32], 'little')
            blocks_per_frame = (73728 * 4) if ver >= 3950 else (73728 if (ver >= 3900 or comp >= 4000) else 9216)
            if total_frames >= 1 and blocks_per_frame > 0 and sample_rate > 0:
                total_samples = (total_frames - 1) * blocks_per_frame + final_frame_blocks
                if total_samples > 0:
                    dur = total_samples / float(sample_rate)
                    return dur if math.isfinite(dur) and 0.0 < dur < max_dur else 0.0
    return 0.0


def _probe_image_duration_header(sub: dict, song_id: str, timeout: float = 5.0, *, fallback_size: int = 0) -> float:
    """Tier-1 duration probe using open_stream (HTTPS/authx/token safe) + 64KB header parse."""
    eff_to = max(2.0, min(float(timeout or 5.0), 8.0))
    resp = None
    try:
        resp = open_stream(sub, song_id, byte_range='bytes=0-65535', timeout=eff_to)
        status = getattr(resp, 'status', 0)
        if status not in (200, 206):
            return 0.0
        total_bytes = None
        hdrs = getattr(resp, 'headers', None) or {}
        cr = str(hdrs.get('Content-Range') or '')
        if '/' in cr:
            tail = cr.rsplit('/', 1)[1].strip()
            if tail.isdigit():
                total_bytes = int(tail)
        elif status == 200:
            cl = str(hdrs.get('Content-Length') or '').strip()
            if cl.isdigit():
                total_bytes = int(cl)
        if total_bytes is None and fallback_size > 0:
            total_bytes = int(fallback_size)
        raw = resp.read(65536)
        return _parse_image_duration_from_header(raw, total_bytes)
    except Exception:
        return 0.0
    finally:
        if resp is not None:
            with contextlib.suppress(Exception):
                resp.close()


def _resolve_image_duration(sub: dict, album_id: str, song_id: str, audio_path: str, audio_size: int,
                            timeout: float = 5.0, probe_duration=None) -> float:
    """Resolve whole-image duration via cached -> Tier-1 header -> optional Tier-2 loopback probe."""
    sid = str(song_id or '').strip()
    if not sid:
        return 0.0
    cache_key = (_cfg_sig(sub), str(album_id or ''), str(audio_path or ''), int(audio_size or 0))
    now = time.monotonic()
    with _CUE_LOCK:
        hit = _CUE_IMAGE_DUR_CACHE.get(cache_key)
        if hit and (now - hit[0]) < _CUE_CACHE_TTL:
            return hit[1]
    val = _probe_image_duration_header(sub, sid, timeout=timeout, fallback_size=int(audio_size or 0))
    if val <= 0.0 and callable(probe_duration):
        p_val = probe_duration(sid, timeout)
        val = float(p_val) if p_val is not None else 0.0
    if not math.isfinite(val) or val <= 0.0 or val >= 86400.0 * 2.0:
        return 0.0
    with _CUE_LOCK:
        _cap_put(_CUE_IMAGE_DUR_CACHE, cache_key, (time.monotonic(), val), max_entries=24)
    return val


def _album_cue_ranges(sub: dict, album_id: str, timeout: float = 6.0, *,
                      probe_duration=None, cache_degraded: bool = True, target_sid: str = '') -> dict[str, dict]:
    """Reconstruct each CUE track's start/duration inside the shared whole-image stream."""
    aid = str(album_id or '').strip()
    if not aid:
        return {}
    sig = _cfg_sig(sub)
    ckey = (sig, aid)
    now = time.monotonic()
    deadline = now + max(2.0, float(timeout or 6.0))
    with _CUE_LOCK:
        hit = _CUE_ALBUM_CACHE.get(ckey)
        if hit and (now - hit[0]) < hit[1]:
            return {k: dict(v) for k, v in hit[2].items() if isinstance(v, dict)}
        if target_sid:
            phit = _CUE_PARTIAL_CACHE.get(ckey)
            if phit and (now - phit[0]) < phit[1] and target_sid in phit[2]:
                return {k: dict(v) for k, v in phit[2].items() if isinstance(v, dict)}
        mhit = _CUE_META_CACHE.get(ckey)
        cached_rows = mhit[1] if (mhit and (now - mhit[0]) < _CUE_META_TTL) else None

    if cached_rows is None:
        meta_to = max(1.5, min(float(timeout or 6.0), deadline - time.monotonic()))
        data = _api(sub, 'GET', '/track/album-detail/list',
                    params={'albumGUID': aid, 'page': 1, 'size': 500, 'sort': 'trackNo,asc'}, timeout=meta_to)
        cached_rows = _album_sequence(data)
        with _CUE_LOCK:
            current = _CUE_META_CACHE.get(ckey)
            if current and current is not mhit:
                cached_rows = current[1]
            else:
                cached_rows = _remember_cue_rows(ckey, cached_rows, time.monotonic())

    # Keep restricted tracks during cumulative offset math so later tracks' start times stay exact.
    rows = [r for r in cached_rows if r.get('guid') and r.get('isCue')]
    groups: dict[tuple[str, int], list[dict]] = {}
    for row in rows:
        image = _cue_source(row)
        if any(image):
            groups.setdefault(image, []).append(row)

    group_items = list(groups.items())
    if target_sid:
        group_items.sort(key=lambda item: not any(str(r.get('guid') or '').strip() == target_sid for r in item[1]))

    ranges: dict[str, dict] = {}
    degraded = False
    partial = False
    for (path, size), grows in group_items:
        durs: list[float] = []
        for r in grows:
            raw_d = r.get('duration')
            try:
                d = float(raw_d) / 1000.0 if (raw_d is not None and not isinstance(raw_d, bool)) else 0.0
            except (TypeError, ValueError, OverflowError):
                d = 0.0
            durs.append(d if math.isfinite(d) and d > 0.0 else 0.0)
        if not durs or any(d <= 0.0 for d in durs):
            continue

        lead_row = next((r for r in grows if r.get('accessStatus') in (None, 0)), grows[0])
        lead_gid = str(lead_row.get('guid') or '').strip()
        is_target_grp = (not target_sid) or any(str(r.get('guid') or '').strip() == target_sid for r in grows)
        rem = deadline - time.monotonic()
        if target_sid and not is_target_grp and rem <= 0.3:
            partial = True
            continue
        grp_to = max(1.5, min(float(timeout or 6.0), rem)) if rem > 0 else 1.5
        eff_probe = probe_duration if is_target_grp else None
        file_dur = _resolve_image_duration(
            sub, aid, lead_gid, path, size, timeout=grp_to, probe_duration=eff_probe,
        )
        if target_sid and not is_target_grp and file_dur <= 0.0 and probe_duration is not None:
            partial = True
            continue
        if len(durs) > 1:
            if file_dur > 0.0:
                sum_d = sum(durs)
                if file_dur < sum_d - 5.0:
                    # Server already returns sliced per-track stream (no image slicing needed).
                    continue
                raw_gap = (file_dur - sum_d) / (len(durs) - 1)
                gap = raw_gap if (math.isfinite(raw_gap) and 0.0 <= raw_gap <= 60.0) else 0.0
            else:
                degraded = True
                if not cache_degraded:
                    continue
                gap = 0.0
            start = 0.0
            for r, d in zip(grows, durs):
                gid = str(r.get('guid') or '').strip()
                if gid and r.get('accessStatus') in (None, 0):
                    ranges[gid] = {'start': round(start, 3), 'duration': round(d, 3), 'end': round(start + d, 3)}
                start += d + gap
        else:
            if file_dur <= 0.0:
                degraded = True
            elif file_dur > durs[0] + 5.0:
                gid = str(grows[0].get('guid') or '').strip()
                if gid and grows[0].get('accessStatus') in (None, 0):
                    ranges[gid] = {'start': 0.0, 'duration': round(durs[0], 3), 'end': round(durs[0], 3)}

    now_done = time.monotonic()
    with _CUE_LOCK:
        current = _CUE_META_CACHE.get(ckey)
        if not current or current[1] is not cached_rows:
            return ranges
        existing_a = _CUE_ALBUM_CACHE.get(ckey)
        keep_full = bool(
            existing_a
            and existing_a[1] >= _CUE_CACHE_TTL
            and (now_done - existing_a[0]) < existing_a[1]
        )
        if not partial:
            if not degraded:
                _cap_put(_CUE_ALBUM_CACHE, ckey, (now_done, _CUE_CACHE_TTL, ranges), max_entries=16)
                _CUE_PARTIAL_CACHE.pop(ckey, None)
            elif cache_degraded and ranges and not keep_full:
                _cap_put(_CUE_ALBUM_CACHE, ckey, (now_done, _CUE_FALLBACK_TTL, ranges), max_entries=16)
        elif ranges and not keep_full:
            ttl = _CUE_FALLBACK_TTL if degraded else _CUE_CACHE_TTL
            prev_p = _CUE_PARTIAL_CACHE.get(ckey)
            merged = dict(prev_p[2]) if (prev_p and (now_done - prev_p[0]) < prev_p[1]) else {}
            merged.update(ranges)
            if not degraded or cache_degraded:
                _cap_put(_CUE_PARTIAL_CACHE, ckey, (now_done, ttl, merged), max_entries=16)
    return ranges


def get_cue_range(sub: dict, song_id: str, album_id: str = '', timeout: float = 6.0, *,
                  probe_duration=None) -> dict | None:
    """Where one fnOS CUE-album track starts and how long it runs inside the whole image."""
    sid = str(song_id or '').strip()
    aid = str(album_id or '').strip()
    if not sid or not aid:
        return None
    try:
        rng = _album_cue_ranges(
            sub,
            aid,
            timeout=timeout,
            probe_duration=probe_duration,
            cache_degraded=True,
            target_sid=sid,
        ).get(sid)
    except Exception:
        return None
    if not isinstance(rng, dict):
        return None
    try:
        start = float(rng.get('start') or 0.0)
        duration = float(rng.get('duration') or 0.0)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(start) or not math.isfinite(duration) or start < 0.0 or duration <= 0.0:
        return None
    return {'start': start, 'duration': duration}


def _warm_album_cue(sub: dict, album_id: str, timeout: float = 5.0) -> None:
    ckey = (_cfg_sig(sub), str(album_id or ''))
    with _CUE_LOCK:
        if ckey in _CUE_WARMING:
            return
        _CUE_WARMING.add(ckey)
    try:
        _album_cue_ranges(sub, album_id, timeout=timeout, probe_duration=None, cache_degraded=False)
    except Exception:
        pass
    finally:
        with _CUE_LOCK:
            _CUE_WARMING.discard(ckey)


def open_stream(sub: dict, song_id: str, byte_range: str = '', timeout: float = 20.0):
    ss = _subsonic_helpers()
    sid = str(song_id or '').strip()
    if not sid:
        raise ValueError('无效歌曲 ID')
    extra = {'Range': byte_range} if byte_range and re.fullmatch(r'bytes=(?:\d{1,20}-\d{0,20}|-\d{1,20})', byte_range) else {}

    deadline = time.monotonic() + max(2.0, float(timeout or 20.0))

    def _do_open(tok: str):
        try:
            resp = _open_checked(
                _media_request(sub, '/track/stream', {'guid': sid}, tok, extra),
                timeout=max(0.5, deadline - time.monotonic()),
            )
        except urllib.error.HTTPError as e:
            if e.code == 416:
                return e
            raw_err = b''
            with contextlib.suppress(Exception):
                raw_err = e.read(4096)
            e.close()
            if raw_err:
                _raise_if_token_expired_json(raw_err)
            if e.code in (401, 403):
                raise PermissionError('飞牛音乐登录会话已过期') from None
            raise _HttpStatus(e.code) from None
        ctype = (resp.headers.get('Content-Type') or '').split(';', 1)[0].strip().lower()
        if resp.status not in (200, 206):
            resp.close()
            raise RuntimeError(f'飞牛音频流状态异常 ({resp.status})')
        is_audio = (
            not ctype
            or ctype.startswith('audio/')
            or ctype in ('application/octet-stream', 'binary/octet-stream', 'application/ogg', 'application/x-ogg', 'video/mp4')
        )
        if not is_audio:
            raw_j = b''
            with contextlib.suppress(Exception):
                raw_j = resp.read(4096)
            resp.close()
            msg = _raise_if_token_expired_json(raw_j) if ('json' in ctype or raw_j.lstrip().startswith(b'{')) else ''
            raise ss.SongError(msg or '飞牛音乐未返回可播放的音频流')
        return resp

    try:
        return _with_token(sub, timeout, _do_open)
    except _HttpStatus as e:
        if e.code == 404:
            raise ss.SongError('飞牛音乐里找不到这首歌了，请刷新曲库') from None
        raise
    except (OSError, http.client.HTTPException) as e:
        raise RuntimeError(f'无法连接飞牛音乐：{ss.net_error_text(e)}') from None


def _raise_if_token_expired_json(raw_j: bytes) -> str:
    """An error in place of a song or picture: raise when the session has ended, else return its text."""
    try:
        j = json.loads(raw_j.decode('utf-8', 'replace'))
    except (ValueError, UnicodeDecodeError):
        return ''
    if not isinstance(j, dict):
        return ''
    if _session_gone(j.get('code'), j.get('msg')):
        raise PermissionError('飞牛音乐登录会话已过期')
    if j.get('code') == 100005:
        return '飞牛音乐里找不到这首歌了，请刷新曲库'
    return _subsonic_helpers()._redact_err_text(str(j.get('msg') or '').strip())


def _store_cover_cache(ckey: tuple[str, str, int], raw: bytes | None, ctype: str) -> None:
    with _COVER_LOCK:
        _COVER_CACHE.pop(ckey, None)
        if raw is None:
            while len(_COVER_CACHE) >= _COVER_CACHE_MAX:
                oldest = min(_COVER_CACHE.items(), key=lambda kv: kv[1][0])[0]
                _COVER_CACHE.pop(oldest, None)
            _COVER_CACHE[ckey] = (time.monotonic(), None, '')
            return
        while len(_COVER_CACHE) >= _COVER_CACHE_MAX or sum(len(v[1]) for v in _COVER_CACHE.values() if v[1]) + len(raw) > _COVER_CACHE_BYTES:
            if not _COVER_CACHE:
                break
            oldest = min(_COVER_CACHE.items(), key=lambda kv: kv[1][0])[0]
            _COVER_CACHE.pop(oldest, None)
        _COVER_CACHE[ckey] = (time.monotonic(), raw, ctype)


def fetch_cover(sub: dict, cover_id: str, timeout: float = 5.0, size: int = 500) -> tuple[bytes, str] | None:
    cid = str(cover_id or '').strip()
    if not cid:
        return None
    size = max(64, min(1000, int(size or 500)))
    ckey = (_cfg_sig(sub), cid, size)
    now = time.monotonic()
    with _COVER_LOCK:
        hit = _COVER_CACHE.get(ckey)
        if hit is not None:
            if hit[1] is None:
                if (now - hit[0]) < _NEGATIVE_COVER_TTL:
                    return None
            elif (now - hit[0]) < 1800:
                return hit[1], hit[2]

    deadline = time.monotonic() + max(1.0, float(timeout or 5.0))

    def _do_fetch(tok: str):
        try:
            cm = _open_checked(
                _media_request(sub, '/static/cover', {'coverId': cid, 'size': size}, tok),
                timeout=max(0.5, deadline - time.monotonic()),
            )
        except urllib.error.HTTPError as e:
            raw_err = b''
            with contextlib.suppress(Exception):
                raw_err = e.read(4096)
            e.close()
            if raw_err:
                _raise_if_token_expired_json(raw_err)
            if e.code in (401, 403):
                raise PermissionError('飞牛音乐登录会话已过期') from None
            raise _HttpStatus(e.code) from None
        with cm as resp:
            ctype = (resp.headers.get('Content-Type') or 'image/jpeg').split(';', 1)[0].strip().lower()
            if ctype == 'image/jpg':
                ctype = 'image/jpeg'
            if ctype not in _RASTER_TYPES:
                raw_j = b''
                with contextlib.suppress(Exception):
                    raw_j = resp.read(4096)
                if 'json' in ctype or raw_j.lstrip().startswith(b'{'):
                    _raise_if_token_expired_json(raw_j)
                return None
            cl = str(resp.headers.get('Content-Length') or '').strip()
            if cl.isdigit() and int(cl) > _MAX_COVER_BYTES:
                return None
            raw = resp.read(_MAX_COVER_BYTES + 1)
            if not raw or len(raw) > _MAX_COVER_BYTES:
                return None
            return (raw, ctype)

    try:
        got = _with_token(sub, timeout, _do_fetch)
    except _HttpStatus as e:
        if 400 <= e.code < 500 and e.code not in (401, 403):
            _store_cover_cache(ckey, None, '')
        return None
    except Exception:
        return None
    if not got or not got[0]:
        _store_cover_cache(ckey, None, '')
        return None
    _store_cover_cache(ckey, *got)
    return got
