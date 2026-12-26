"""OpenSubsonic (Navidrome / Gonic / Airsonic / Jellyfin Subsonic) client for ThinkSmart View.

Pure Python stdlib implementation with strict URL/SSRF guards (LAN RFC1918 + public hosts
allowed; loopback and link-local/metadata addresses blocked), salted MD5 token authentication,
cover art proxy caching, synced lyrics parsing, and safe stream URL verification.
"""
from __future__ import annotations

import contextlib
import errno
import hashlib
import http.client
import ipaddress
import json
import math
import re
import secrets
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

SUBSONIC_API_VERSION = '1.16.1'
SUBSONIC_CLIENT_NAME = 'ThinkSmartView'

MAX_API_BYTES = 2 * 1024 * 1024
MAX_COVER_BYTES = 2 * 1024 * 1024
_COVER_CACHE_MAX = 48
_COVER_CACHE_BYTES = 4 * 1024 * 1024
_NEGATIVE_COVER_TTL = 300.0
_RASTER_TYPES = frozenset({'image/jpeg', 'image/png', 'image/webp', 'image/gif', 'image/avif', 'image/bmp'})
_STAR_CACHE_TTL = 20.0

VALID_PROTOCOLS = frozenset({'subsonic', 'fnmusic', 'smb'})
SOURCE_ORDER = ('subsonic', 'fnmusic', 'smb')
DEFAULT_SOURCE_NAMES: dict[str, str] = {
    'subsonic': 'NAS音乐',
    'fnmusic': '飞牛音乐',
    'smb': 'SMB共享',
}

DEFAULT_SUBSONIC_CONFIG: dict[str, object] = {
    'enabled': False,
    'protocol': 'subsonic',
    'name': 'NAS音乐',
    'url': '',
    'username': '',
    'subsonic_password': '',
    'raw_stream': True,
}


def default_source_config(source: str = 'subsonic') -> dict[str, object]:
    p = str(source or 'subsonic').strip().lower()
    if p not in VALID_PROTOCOLS:
        p = 'subsonic'
    return {
        **DEFAULT_SUBSONIC_CONFIG,
        'protocol': p,
        'name': DEFAULT_SOURCE_NAMES[p],
    }

_LOSSLESS_SUFFIXES = frozenset({'FLAC', 'WAV', 'ALAC', 'APE', 'AIFF', 'DSF', 'DFF', 'WV'})
_COVER_ID_RE = re.compile(r'^[A-Za-z0-9_.:@%-]{1,180}$')
_SONG_ID_RE = re.compile(r'^[A-Za-z0-9_.:@-]{1,180}$')
_VALID_ALBUM_TYPES = frozenset({
    'newest', 'frequent', 'recent', 'random',
    'alphabeticalByName', 'alphabeticalByArtist', 'starred', 'highest',
})

_COVER_LOCK = threading.Lock()
_COVER_CACHE: dict[tuple[str, str, int], tuple[float, bytes | None, str]] = {}
_STAR_LOCK = threading.Lock()
_STAR_CACHE: dict[str, tuple[float, set[str]]] = {}
_PLAYLIST_LOCK = threading.Lock()
_PLAYLIST_CACHE = {}
# Servers that let a request run into its time limit (switched off, other network), and when. For the next
# half hour a search over all sources and the playlist overview wait only briefly for them.
_AWAY_LOCK = threading.Lock()
_AWAY: dict[str, tuple[str, float]] = {}
_AWAY_WAIT = 1.5
_AWAY_FOR = 1800.0


def _protocol_of(sub: dict) -> str:
    p = str(sub.get('protocol') or 'subsonic').strip().lower()
    return p if p in VALID_PROTOCOLS else 'subsonic'


def clear_caches(source: str | None = None) -> None:
    src = str(source).strip().lower() if source else ''
    with _AWAY_LOCK:
        if not src:
            _AWAY.clear()
        else:
            for k in [k for k, (p, _t) in _AWAY.items() if p == src]:
                _AWAY.pop(k, None)
    if not src or src == 'subsonic':
        with _COVER_LOCK:
            _COVER_CACHE.clear()
        with _STAR_LOCK:
            _STAR_CACHE.clear()
        with _PLAYLIST_LOCK:
            _PLAYLIST_CACHE.clear()
    if not src or src == 'fnmusic':
        fnm = sys.modules.get('thinksmart_fnmusic')
        if fnm is not None and hasattr(fnm, 'clear_caches'):
            with contextlib.suppress(Exception):
                fnm.clear_caches()
    if not src or src == 'smb':
        smbm = sys.modules.get('thinksmart_smb_music')
        if smbm is not None and hasattr(smbm, 'clear_caches'):
            with contextlib.suppress(Exception):
                smbm.clear_caches()


def _extract_sub_dict(cfg: object, source: str | None = None) -> dict:
    src = str(source).strip().lower() if source else ''
    if not isinstance(cfg, dict):
        return default_source_config(src) if src in VALID_PROTOCOLS else {}
    if src in VALID_PROTOCOLS:
        slot = cfg.get(src)
        if isinstance(slot, dict):
            if src == 'subsonic':
                if _protocol_of(slot) == 'subsonic':
                    return {**slot, 'protocol': 'subsonic'}
                return default_source_config('subsonic')
            return {**slot, 'protocol': src}
        # Auto-migrate legacy single-slot config where `subsonic` held `fnmusic` or `smb`
        legacy_sub = cfg.get('subsonic')
        if src in ('fnmusic', 'smb') and isinstance(legacy_sub, dict) and _protocol_of(legacy_sub) == src:
            return {**legacy_sub, 'protocol': src}
        if not any(k in cfg for k in VALID_PROTOCOLS) and any(k in cfg for k in ('url', 'username', 'subsonic_password', 'raw_stream', 'enabled', 'protocol')):
            if _protocol_of(cfg) == src:
                return cfg
        return default_source_config(src)
    if isinstance(cfg.get('subsonic'), dict):
        return cfg['subsonic']
    if any(k in cfg for k in ('url', 'username', 'subsonic_password', 'raw_stream', 'enabled', 'protocol')):
        return cfg
    return {}


def extract_all_sources(cfg: object) -> dict[str, dict]:
    return {src: _extract_sub_dict(cfg, source=src) for src in SOURCE_ORDER}


def public_all_sources(cfg: object) -> dict[str, dict[str, object]]:
    return {src: public_subsonic_config(cfg, source=src) for src in SOURCE_ORDER}


def any_source_active(cfg: object) -> bool:
    return any(is_subsonic_active(cfg, source=src) for src in SOURCE_ORDER)


def _is_forbidden_ip(ip_obj) -> bool:
    mapped = getattr(ip_obj, 'ipv4_mapped', None)
    if mapped is not None:
        return _is_forbidden_ip(mapped)
    s64 = getattr(ip_obj, 'sixtofour', None)
    if s64 is not None and _is_forbidden_ip(s64):
        return True
    trd = getattr(ip_obj, 'teredo', None)
    if isinstance(trd, tuple):
        for tip in trd:
            if tip is not None and _is_forbidden_ip(tip):
                return True
    if (
        ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    ):
        return True
    if getattr(ip_obj, 'version', 0) == 4:
        if ip_obj in ipaddress.ip_network('127.0.0.0/8') or ip_obj in ipaddress.ip_network('169.254.0.0/16') or ip_obj in ipaddress.ip_network('0.0.0.0/8'):
            return True
    return False


def _is_allowed_subsonic_host(host: str, resolve_dns: bool = True) -> bool:
    h = (host or '').strip().lower().rstrip('.')
    if not h or h in ('localhost', 'localhost.localdomain', 'ip6-localhost', 'ip6-loopback', '0.0.0.0'):
        return False
    if h.endswith('.localhost') or h.endswith('.127.0.0.1.nip.io'):
        return False
    try:
        ip = ipaddress.ip_address(h)
        return not _is_forbidden_ip(ip)
    except ValueError:
        pass
    if ':' not in h:
        try:
            ip4 = ipaddress.IPv4Address(socket.inet_aton(h))
            return not _is_forbidden_ip(ip4)
        except OSError:
            pass
    if not resolve_dns:
        return True
    try:
        infos = socket.getaddrinfo(h, None, type=socket.SOCK_STREAM)
    except OSError:
        return False
    if not infos:
        return False
    for info in infos:
        addr = (info[4][0] or '').split('%', 1)[0]
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            return False
        if _is_forbidden_ip(ip):
            return False
    return True


def tidy_address(raw: object) -> str:
    """The settings pages fill in the start of an address (http:// or smb://): only that start means nothing was
    entered, and of a whole address entered after it, its own start counts."""
    s = str(raw if raw is not None else '').strip()
    s = re.sub(r'^(?:(?:https?|smb|cifs):[/\\]*)+(?=(?:https?|smb|cifs):[/\\]{2})', '', s, flags=re.I)
    return '' if re.fullmatch(r'(?:https?|smb|cifs):[/\\]*', s, flags=re.I) else s


def validate_subsonic_url(raw_url: object, resolve_dns: bool = True) -> tuple[str | None, str | None]:
    """Normalize and validate an OpenSubsonic server base URL.

    Allows LAN RFC1918 / CGNAT (Tailscale) / mDNS hostnames and public HTTPS/HTTP domains.
    Rejects loopback, link-local metadata, multicast, unspecified, and malformed URLs.
    """
    s = tidy_address(raw_url)
    if not s:
        return '', None
    if len(s) > 512 or any(ord(c) <= 0x20 or ord(c) == 0x7f for c in s):
        return None, '服务器地址格式无效，不能包含空格或控制字符'
    if '://' not in s:
        s = 'http://' + s
    try:
        sp = urllib.parse.urlsplit(s)
        port = sp.port
    except ValueError:
        return None, '服务器地址端口或格式无效'
    if port is not None and not (1 <= port <= 65535):
        return None, '服务器地址端口或格式无效'
    if sp.scheme not in ('http', 'https'):
        return None, '服务器地址只支持 http:// 或 https://'
    if sp.username is not None or sp.password is not None:
        return None, '请勿把账号密码写在服务器地址里，请在下方单独填写'
    if sp.query or sp.fragment:
        return None, '服务器地址只需填写到域名或端口（或反代路径），不要带参数'
    host = (sp.hostname or '').strip()
    if not host:
        return None, '服务器地址缺少主机名或 IP'
    if not _is_allowed_subsonic_host(host, resolve_dns=resolve_dns):
        return None, '服务器地址不允许指向本机回环或链路保留地址'
    path = sp.path or ''
    path = re.sub(r'/rest/?$', '', path, flags=re.I)
    path = path.rstrip('/')
    host_fmt = f'[{host}]' if ':' in host else host
    netloc = f'{host_fmt}:{port}' if port is not None else host_fmt
    norm = f'{sp.scheme}://{netloc}{path}'
    return norm, None


def normalize_subsonic_config(raw: object, prev: object = None, *, source: str | None = None) -> tuple[dict[str, object] | None, str | None]:
    """Validate and merge incoming NAS/OpenSubsonic/fnMusic/SMB config update while preserving saved password if omitted."""
    if not isinstance(raw, dict):
        return None, '配置参数必须是 JSON 对象'
    src_norm = str(source).strip().lower() if source else ''
    fixed_src = src_norm if src_norm in VALID_PROTOCOLS else ''
    raw_proto = fixed_src or raw.get('protocol')
    prev_hint = fixed_src or (str(raw.get('protocol') or '').strip().lower() if str(raw.get('protocol') or '').strip().lower() in VALID_PROTOCOLS else '')
    prev_extracted = _extract_sub_dict(prev, source=prev_hint or None)
    if not fixed_src:
        raw_proto = raw.get('protocol', prev_extracted.get('protocol', 'subsonic'))
    protocol = str(raw_proto if raw_proto is not None else 'subsonic').strip().lower() or 'subsonic'
    if protocol not in VALID_PROTOCOLS:
        return None, '协议类型仅支持 subsonic / fnmusic / smb'

    prev_sub = default_source_config(protocol)
    for k, v in prev_extracted.items():
        if k in prev_sub:
            prev_sub[k] = v

    for key in ('enabled', 'raw_stream', 'clear_password'):
        if key in raw and not isinstance(raw[key], bool):
            return None, f'{key} 必须是布尔值'
    enabled = bool(raw.get('enabled')) if 'enabled' in raw else bool(prev_sub.get('enabled'))
    raw_stream = bool(raw.get('raw_stream')) if 'raw_stream' in raw else bool(prev_sub.get('raw_stream', True))

    def_name = DEFAULT_SOURCE_NAMES.get(protocol, 'NAS音乐')
    raw_name = raw.get('name', prev_sub.get('name', def_name))
    name = str(raw_name if raw_name is not None else '').strip()[:32] or def_name
    if any(ord(c) < 0x20 or ord(c) == 0x7f for c in name):
        return None, '曲库名称包含非法字符'

    raw_url = raw.get('url', prev_sub.get('url', ''))
    if protocol == 'smb':
        import thinksmart_smb_music as smbm
        url, u_err = smbm.validate_smb_url(raw_url, resolve_dns=False)
        saved_url, _ = smbm.validate_smb_url(prev_sub.get('url'), resolve_dns=False)
    else:
        url, u_err = validate_subsonic_url(raw_url, resolve_dns=False)
        saved_url, _ = validate_subsonic_url(prev_sub.get('url'), resolve_dns=False)
    if u_err or url is None:
        return None, u_err or '服务器地址无效'

    raw_user = raw.get('username', prev_sub.get('username', ''))
    username = str(raw_user if raw_user is not None else '').strip()[:128]
    if any(ord(c) < 0x20 or ord(c) == 0x7f for c in username):
        return None, '用户名包含非法字符'

    if raw.get('clear_password') is True:
        password = ''
    else:
        pw_in = raw['password'] if 'password' in raw else raw.get('subsonic_password')
        if pw_in is not None and str(pw_in) != '':
            pw_s = str(pw_in)
            if len(pw_s) > 256 or any(ord(c) < 0x20 or ord(c) == 0x7f for c in pw_s):
                return None, '密码长度超限或包含非法控制字符'
            password = pw_s
        elif protocol == _protocol_of(prev_sub) and url == saved_url and username == prev_sub.get('username'):
            password = str(prev_sub.get('subsonic_password') or '')
        else:
            password = ''

    if enabled:
        if not url:
            if protocol == 'smb':
                return None, '启用前请先填写 SMB 共享地址（如 smb://192.168.1.10/music）'
            if protocol == 'fnmusic':
                return None, '启用前请先填写飞牛音乐服务器地址'
            return None, '启用前请先填写 Navidrome / OpenSubsonic 服务器地址'
        if protocol != 'smb':
            if not username:
                return None, '启用前请先填写登录用户名'
            if not password:
                return None, '启用前请先填写登录密码'

    return {
        'enabled': enabled,
        'protocol': protocol,
        'name': name,
        'url': url,
        'username': username,
        'subsonic_password': password,
        'raw_stream': raw_stream,
    }, None


def public_subsonic_config(cfg: object, source: str | None = None) -> dict[str, object]:
    src_norm = str(source).strip().lower() if source else ''
    sub = _extract_sub_dict(cfg, source=source)
    protocol = src_norm if src_norm in VALID_PROTOCOLS else _protocol_of(sub)
    def_name = DEFAULT_SOURCE_NAMES.get(protocol, 'NAS音乐')
    url = str(sub.get('url') or '').strip()
    user = str(sub.get('username') or '').strip()
    has_pw = bool(str(sub.get('subsonic_password') or ''))
    enabled = bool(sub.get('enabled'))
    configured = bool(url) if protocol == 'smb' else bool(url and user and has_pw)
    return {
        'enabled': enabled,
        'protocol': protocol,
        'configured': configured,
        'active': bool(enabled and configured),
        'name': str(sub.get('name') or def_name).strip() or def_name,
        'url': url,
        'username': user,
        'has_password': has_pw,
        'raw_stream': bool(sub.get('raw_stream', True)),
    }


def is_subsonic_active(cfg: object, source: str | None = None) -> bool:
    pub = public_subsonic_config(cfg, source=source)
    return bool(pub['active'])


def _cfg_sig(sub: dict) -> str:
    credentials = (_protocol_of(sub), sub.get('url'), sub.get('username'), sub.get('subsonic_password'))
    return hashlib.sha256(repr(credentials).encode('utf-8')).hexdigest()


def is_away(cfg: object, *, source: str | None = None) -> bool:
    sig = _cfg_sig(_extract_sub_dict(cfg, source=source))
    now = time.monotonic()
    with _AWAY_LOCK:
        ent = _AWAY.get(sig)
        if ent is None:
            return False
        if now - ent[1] >= _AWAY_FOR:
            _AWAY.pop(sig, None)
            return False
        return True


def _patience(sub: dict, timeout: float) -> float:
    # A shared folder answers from its own file list; its limit is for the look-around behind that.
    return min(float(timeout), _AWAY_WAIT) if is_away(sub) and _protocol_of(sub) != 'smb' else float(timeout)


def _note_reach(sub: dict, error: str | None, took: float) -> None:
    sig = _cfg_sig(sub)
    proto = _protocol_of(sub)
    now = time.monotonic()
    with _AWAY_LOCK:
        if not error:
            _AWAY.pop(sig, None)
        elif took >= _AWAY_WAIT * 0.9:
            ent = _AWAY.get(sig)
            if ent is None or now - ent[1] >= _AWAY_FOR:
                if len(_AWAY) >= 32:
                    for k in [k for k, (_p, ts) in _AWAY.items() if now - ts >= _AWAY_FOR]:
                        _AWAY.pop(k, None)
                    if len(_AWAY) >= 32:
                        _AWAY.pop(next(iter(_AWAY)), None)
                _AWAY[sig] = (proto, now)


class _SubsonicRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if req.get_method() not in ('GET', 'HEAD'):
            raise urllib.error.URLError('Blocked redirect on non-GET request')
        cur_sp = urllib.parse.urlsplit(req.full_url)
        nxt = urllib.parse.urljoin(req.full_url, newurl)
        nxt_sp = urllib.parse.urlsplit(nxt)
        if nxt_sp.scheme not in ('http', 'https'):
            raise urllib.error.URLError('Blocked non-HTTP redirect')
        if (nxt_sp.scheme, nxt_sp.netloc.lower()) != (cur_sp.scheme, cur_sp.netloc.lower()):
            raise urllib.error.URLError('Blocked cross-origin redirect with Subsonic credentials')
        new_req = super().redirect_request(req, fp, code, msg, headers, nxt)
        if new_req is not None:
            cur_base = cur_sp.path.rsplit('/', 1)[0] + '/' if '/' in cur_sp.path else '/'
            if not nxt_sp.path.startswith(cur_base):
                for hdr_k in list(new_req.headers):
                    if hdr_k.lower() in ('cookie', 'authorization', 'authx'):
                        new_req.headers.pop(hdr_k, None)
                for hdr_k in list(new_req.unredirected_hdrs):
                    if hdr_k.lower() in ('cookie', 'authorization', 'authx'):
                        new_req.unredirected_hdrs.pop(hdr_k, None)
        return new_req


def _connect_checked(address, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None):
    host, port = address
    if not _is_allowed_subsonic_host(host, resolve_dns=False):
        raise OSError('不允许连接本机回环或链路保留地址')
    addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not addresses or any(
        _is_forbidden_ip(ipaddress.ip_address(entry[4][0].split('%', 1)[0])) for entry in addresses
    ):
        raise OSError('服务器解析到禁止访问的地址')
    addresses.sort(key=lambda e: 0 if e[0] == socket.AF_INET else 1)
    last_error = None
    # a long timeout is for slow answers (a NAS disk that has to spin up), not for an address that does not exist
    deadline = None if timeout in (None, socket._GLOBAL_DEFAULT_TIMEOUT) else time.monotonic() + min(timeout, 8.0)
    n_addrs = len(addresses)
    for idx_a, (family, kind, protocol, _, target) in enumerate(addresses):
        conn = socket.socket(family, kind, protocol)
        try:
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError('连接 NAS 超时')
                if n_addrs > 1 and idx_a < n_addrs - 1:
                    conn.settimeout(min(remaining, max(1.5, remaining / (n_addrs - idx_a))))
                else:
                    conn.settimeout(remaining)
            if source_address is not None:
                conn.bind(source_address)
            conn.connect(target)
            if deadline is not None:
                conn.settimeout(timeout)
            return conn
        except OSError as exc:
            conn.close()
            last_error = exc
    raise last_error or OSError('无法连接服务器')


class _CheckedConnection:
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = _connect_checked


class _SubsonicHTTPConnection(_CheckedConnection, http.client.HTTPConnection):
    pass


class _SubsonicHTTPSConnection(_CheckedConnection, http.client.HTTPSConnection):
    pass


class _SubsonicHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_SubsonicHTTPConnection, req)


class _SubsonicHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_SubsonicHTTPSConnection, req, context=self._context)


_DIRECT_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}), _SubsonicRedirectHandler(), _SubsonicHTTPHandler(), _SubsonicHTTPSHandler()
)


def _build_rest_url(sub: dict, endpoint: str, params: dict | None = None, *, resolve_dns: bool = True) -> str:
    base, err = validate_subsonic_url(sub.get('url') or '', resolve_dns=resolve_dns)
    if err or not base:
        raise ValueError(err or '未配置 OpenSubsonic 服务器地址')
    user = str(sub.get('username') or '').strip()
    pw = str(sub.get('subsonic_password') or '')
    if not user or not pw:
        raise ValueError('OpenSubsonic 用户名或密码未配置')
    ep = str(endpoint).lstrip('/')
    salt = secrets.token_hex(8)
    token = hashlib.md5((pw + salt).encode('utf-8')).hexdigest()
    q_params: list[tuple[str, str]] = [
        ('u', user),
        ('t', token),
        ('s', salt),
        ('v', SUBSONIC_API_VERSION),
        ('c', SUBSONIC_CLIENT_NAME),
        ('f', 'json'),
    ]
    if params:
        for k, v in params.items():
            if v is None:
                continue
            if isinstance(v, (list, tuple)):
                for item in v:
                    if item is not None:
                        q_params.append((str(k), str(item)))
            else:
                q_params.append((str(k), str(v)))
    return f'{base}/rest/{ep}?{urllib.parse.urlencode(q_params)}'


def _redact_err_text(msg: object) -> str:
    s = str(msg or '')
    s = re.sub(r'([?&](?:t|s|p|u|token|password|apikey|sign)=)[^&\s\'"]+', r'\1***', s, flags=re.I)
    s = re.sub(r'((?:music-token|authorization|authx)\s*[=:]\s*(?:bearer\s+)?)[^\s;\'"]+', r'\1***', s, flags=re.I)
    s = re.sub(r'("(?:userToken|password|token)"\s*:\s*")[^"]+(")', r'\1***\2', s, flags=re.I)
    s = re.sub(r'(://)[^/@\s]+@', r'\1***@', s)
    return s[:180]


def net_error_text(exc: BaseException, server: str = '服务器') -> str:
    """Connection trouble in words that say what to check (the library texts are English)."""
    reason = getattr(exc, 'reason', None)
    if not isinstance(reason, (BaseException, str)) or not reason:
        reason = exc
    low = str(reason).lower()
    if isinstance(reason, socket.gaierror):
        return '找不到这个主机名，请改填 IP 地址'
    if 'cross-origin redirect' in low:
        return f'{server}要求改用另一个地址（多半是强制 https），请填写浏览器里最终打开的地址，或在 NAS 上关闭强制 https'
    if isinstance(reason, ssl.SSLCertVerificationError):
        return 'https 证书不受信任，请改用 http:// 地址，或填写证书对应的域名'
    if isinstance(reason, ssl.SSLError):
        return 'https 连接失败，这个端口可能只支持 http，请把地址改成 http:// 开头'
    if isinstance(reason, ConnectionRefusedError):
        return f'{server}拒绝连接，请检查端口是否正确、服务是否已启动'
    if isinstance(reason, (ConnectionResetError, BrokenPipeError, http.client.HTTPException)):
        return f'{server}中断了连接，请检查地址和端口是否正确'
    if isinstance(reason, TimeoutError) or 'timed out' in low or '超时' in low:
        return f'{server}没有回应，请检查地址是否正确、是否已开机、是否在同一个网络'
    if isinstance(reason, OSError) and reason.errno in (errno.EHOSTUNREACH, errno.ENETUNREACH, errno.EHOSTDOWN, errno.ENETDOWN):
        return f'连不上{server}，请检查地址是否正确、是否已开机、是否在同一个网络'
    return _redact_err_text(reason) or type(reason).__name__


class SongError(RuntimeError):
    """The server answers, but not with this song: the next one may well play."""
    song_only = True


def _read_bounded(resp, max_bytes: int) -> bytes:
    buf = bytearray()
    while True:
        chunk = resp.read(16384)
        if not chunk:
            break
        buf.extend(chunk)
        if len(buf) > max_bytes:
            raise RuntimeError('OpenSubsonic 响应体积超出上限')
    return bytes(buf)


def _friendly_subsonic_error(code: int, message: str) -> str:
    if code == 40:
        return '用户名或密码错误（code 40）'
    if code == 41:
        return '服务端未开启令牌认证（code 41）'
    if code == 50:
        return '该账号没有访问权限（code 50）'
    if code == 70:
        return '未找到请求的内容（code 70）'
    return message or f'服务端返回错误（code {code}）'


def _api_get_json(cfg: object, endpoint: str, params: dict | None = None, timeout: float = 5.0) -> dict:
    sub = _extract_sub_dict(cfg)
    url = _build_rest_url(sub, endpoint, params, resolve_dns=False)
    req = urllib.request.Request(
        url,
        headers={'User-Agent': 'ThinkSmart-View-Music/1.0', 'Accept': 'application/json'},
        method='GET',
    )
    try:
        with _DIRECT_OPENER.open(req, timeout=timeout) as resp:
            raw = _read_bounded(resp, MAX_API_BYTES)
    except urllib.error.HTTPError as he:
        with contextlib.suppress(Exception):
            he.close()
        raise RuntimeError(f'服务器返回 HTTP {he.code}') from None
    except (OSError, http.client.HTTPException) as exc:      # URLError is an OSError
        raise RuntimeError(f'无法连接服务器：{net_error_text(exc)}') from None
    except Exception as exc:
        raise RuntimeError(f'请求失败：{_redact_err_text(exc)}') from None

    try:
        data = json.loads(raw.decode('utf-8', errors='replace'))
    except Exception:
        raise RuntimeError('服务器返回的不是有效的 OpenSubsonic JSON') from None
    sr = data.get('subsonic-response') if isinstance(data, dict) else None
    if not isinstance(sr, dict):
        raise RuntimeError('响应缺少 subsonic-response 字段，请确认地址无误')
    if sr.get('status') != 'ok':
        err = sr.get('error') if isinstance(sr.get('error'), dict) else {}
        try:
            code = int(err.get('code') or 0)
        except (TypeError, ValueError):
            code = 0
        msg = str(err.get('message') or '').strip()
        raise RuntimeError(_friendly_subsonic_error(code, _redact_err_text(msg)))
    return sr


def ping(cfg: object, timeout: float = 5.0, *, source: str | None = None) -> dict[str, object]:
    """Ping configured NAS music backend (OpenSubsonic / fnOS Music / SMB)."""
    sub = _extract_sub_dict(cfg, source=source)
    proto = _protocol_of(sub)
    if not str(sub.get('url') or '').strip():
        return {'ok': False, 'error': '请先填写服务器地址'}
    if proto == 'fnmusic':
        if not str(sub.get('username') or '').strip() or not str(sub.get('subsonic_password') or ''):
            return {'ok': False, 'error': '请先填写飞牛音乐账号与密码'}
        import thinksmart_fnmusic as fnm
        res = fnm.ping(sub, timeout=max(timeout, 6.0))
        if res.get('ok'):
            _note_reach(sub, None, 0.0)
        return res
    if proto == 'smb':
        import thinksmart_smb_music as smbm
        res = smbm.ping(sub, timeout=max(timeout, 6.0))
        if res.get('ok'):
            _note_reach(sub, None, 0.0)
        return res
    if not str(sub.get('username') or '').strip() or not str(sub.get('subsonic_password') or ''):
        return {'ok': False, 'error': '请先填写用户名与密码'}
    try:
        sr = _api_get_json(sub, 'ping', timeout=timeout)
        _note_reach(sub, None, 0.0)
        return {
            'ok': True,
            'server_version': str(sr.get('serverVersion') or sr.get('version') or ''),
            'server_type': str(sr.get('type') or 'OpenSubsonic'),
            'open_subsonic': bool(sr.get('openSubsonic')),
            'detail': ' '.join(str(x)[:24] for x in (sr.get('type'), sr.get('serverVersion') or sr.get('version')) if x),
            'error': '',
        }
    except Exception as exc:
        return {'ok': False, 'server_version': '', 'server_type': '', 'open_subsonic': False, 'error': str(exc)}


def _cover_urls(cover_id: str) -> tuple[str, str]:
    cid = str(cover_id or '').strip()
    if not cid or not _COVER_ID_RE.fullmatch(cid):
        return '', ''
    enc = urllib.parse.quote(cid, safe='')
    return f'/api/music/subsonic/cover/{enc}', f'/api/music/subsonic/cover/{enc}?size=240'


def _format_quality_badge(song: dict) -> str:
    sfx = str(song.get('suffix') or '').strip().upper()
    try:
        br = int(song.get('bitRate') or 0)
    except (TypeError, ValueError):
        br = 0
    if sfx in _LOSSLESS_SUFFIXES:
        return f'{sfx} 无损'
    if sfx and br > 0:
        return f'{sfx} {br}k'
    if sfx:
        return sfx
    if br > 0:
        return f'{br}k'
    return 'NAS 音频'


def format_song(song: dict, server_name: str = 'NAS音乐') -> dict:
    """Convert an OpenSubsonic song object to the unified ThinkSmart track dict."""
    sid = str(song.get('id') or '').strip()
    title = str(song.get('title') or song.get('path') or '未知歌曲').strip()
    artist = str(song.get('artist') or '未知歌手').strip()
    album = str(song.get('album') or '').strip()
    try:
        dur = max(0, int(round(float(song.get('duration') or 0))))
    except (TypeError, ValueError, OverflowError):
        dur = 0
    cid = str(song.get('coverArt') or '').strip()
    cover, thumb = _cover_urls(cid)
    return {
        'mid': f'sub:{sid}',
        'subsonic_id': sid,
        'media_mid': '',
        'title': title,
        'artist': artist,
        'album': album,
        'cover': cover,
        'thumb': thumb or cover,
        'duration': dur,
        'vip': False,
        'source': server_name or 'NAS音乐',
        'quality': _format_quality_badge(song),
        'url': None,
        'is_local': False,
        'is_live': False,
        'is_subsonic': True,
        'nas_source': 'subsonic',
    }


def _song_list_from(raw_list, server_name: str) -> list[dict]:
    if not isinstance(raw_list, list):
        return []
    out = []
    for item in raw_list:
        if not isinstance(item, dict) or item.get('isDir'):
            continue
        sid = str(item.get('id') or '').strip()
        if not sid or not _SONG_ID_RE.fullmatch(sid):
            continue
        out.append(format_song(item, server_name))
    return out


def get_playlists(cfg: object, timeout: float = 4.0, force: bool = False, *, source: str | None = None) -> tuple[list[dict], str | None]:
    """Return virtual NAS collections plus user playlists from OpenSubsonic."""
    sub = _extract_sub_dict(cfg, source=source)
    pub = public_subsonic_config(sub)
    if not pub['active']:
        return [], None
    began = time.monotonic()
    pls, err, from_cache = _read_playlists(sub, pub, timeout, force)
    if not from_cache:
        _note_reach(sub, err, time.monotonic() - began)
    return pls, err


def _read_playlists(sub: dict, pub: dict, timeout: float, force: bool) -> tuple[list[dict], str | None, bool]:
    proto = _protocol_of(sub)
    wait = {'fnmusic': max(timeout, 5.0), 'smb': max(timeout, 6.0)}.get(proto, timeout)
    if not force:
        wait = _patience(sub, wait)
    if proto == 'fnmusic':
        import thinksmart_fnmusic as fnm
        pls, err = fnm.get_playlists(sub, timeout=wait, force=force)
        return pls, err, False
    if proto == 'smb':
        import thinksmart_smb_music as smbm
        pls, err = smbm.get_playlists(sub, timeout=wait, force=force)
        return pls, err, False
    key = (_cfg_sig(sub), pub['name'])
    with _PLAYLIST_LOCK:
        cached = _PLAYLIST_CACHE.get(key)
        if not force and cached and time.monotonic() < cached[0]:
            return [dict(p) for p in cached[1][0]], cached[1][1], True
    try:
        sr = _api_get_json(sub, 'getPlaylists', timeout=wait)
    except Exception as exc:
        res_pls, res_err = _cache_playlists(key, ([], str(exc)), 4)
        return [dict(p) for p in res_pls], res_err, False

    pls_node = sr.get('playlists') if isinstance(sr.get('playlists'), dict) else {}
    raw_pls = pls_node.get('playlist') if isinstance(pls_node.get('playlist'), list) else []
    sname = str(pub['name'])
    out: list[dict] = [
        {'id': 'subsonic:random', 'name': f'{sname} · 随机漫游', 'count': None, 'cover': '', 'is_subsonic': True, 'nas_source': 'subsonic', 'kind': 'random'},
        {'id': 'subsonic:starred', 'name': f'{sname} · 收藏红心', 'count': None, 'cover': '', 'is_subsonic': True, 'nas_source': 'subsonic', 'kind': 'starred'},
        {'id': 'subsonic:albums', 'name': f'{sname} · 专辑列表', 'count': None, 'cover': '', 'is_subsonic': True, 'nas_source': 'subsonic', 'kind': 'albums'},
    ]
    for p in raw_pls:
        if not isinstance(p, dict):
            continue
        pid = str(p.get('id') or '').strip()
        if not pid:
            continue
        cov, _ = _cover_urls(str(p.get('coverArt') or '').strip())
        try:
            cnt = max(0, int(p.get('songCount') or 0))
        except (TypeError, ValueError):
            cnt = 0
        out.append({
            'id': f'subsonic:pl:{pid}',
            'name': str(p.get('name') or 'NAS 歌单').strip(),
            'count': cnt,
            'cover': cov,
            'is_subsonic': True,
            'nas_source': 'subsonic',
            'kind': 'playlist',
        })
    res_pls, res_err = _cache_playlists(key, (out, None), 20)
    return [dict(p) for p in res_pls], res_err, False


def _cache_playlists(key, result, lifetime):
    with _PLAYLIST_LOCK:
        _PLAYLIST_CACHE.clear()
        _PLAYLIST_CACHE[key] = (time.monotonic() + lifetime, result)
    return result


def get_albums(cfg: object, album_type: str = 'newest', size: int = 40, offset: int = 0, timeout: float = 5.0, *, source: str | None = None) -> tuple[list[dict], str | None]:
    sub = _extract_sub_dict(cfg, source=source)
    pub = public_subsonic_config(sub)
    if not pub['active']:
        return [], '私有曲库未启用或配置不完整'
    proto = _protocol_of(sub)
    if proto == 'fnmusic':
        import thinksmart_fnmusic as fnm
        albs, err = fnm.get_albums(sub, album_type=album_type, size=size, offset=offset, timeout=timeout)
        if err is None:
            _note_reach(sub, None, 0.0)
        return albs, err
    if proto == 'smb':
        import thinksmart_smb_music as smbm
        return smbm.get_albums(sub, album_type=album_type, size=size, offset=offset, timeout=timeout)
    at = album_type if album_type in _VALID_ALBUM_TYPES else 'newest'
    sz = max(1, min(100, int(size or 40)))
    off = max(0, int(offset or 0))
    try:
        sr = _api_get_json(sub, 'getAlbumList2', {'type': at, 'size': sz, 'offset': off}, timeout=timeout)
    except Exception as exc:
        return [], str(exc)
    _note_reach(sub, None, 0.0)
    al2 = sr.get('albumList2') if isinstance(sr.get('albumList2'), dict) else {}
    raw = al2.get('album') if isinstance(al2.get('album'), list) else []
    out = []
    for a in raw:
        if not isinstance(a, dict):
            continue
        aid = str(a.get('id') or '').strip()
        if not aid:
            continue
        cov, th = _cover_urls(str(a.get('coverArt') or '').strip())
        try:
            sc = max(0, int(a.get('songCount') or 0))
        except (TypeError, ValueError):
            sc = 0
        try:
            yr = int(a.get('year') or 0)
        except (TypeError, ValueError):
            yr = 0
        out.append({
            'id': aid,
            'pl_id': f'subsonic:album:{aid}',
            'name': str(a.get('name') or a.get('title') or '未命名专辑').strip(),
            'artist': str(a.get('artist') or '未知歌手').strip(),
            'song_count': sc,
            'year': yr if yr > 0 else None,
            'cover': th or cov,
            'nas_source': 'subsonic',
        })
    return out, None


def get_playlist_tracks(cfg: object, pl_id: str, timeout: float = 6.0, *, source: str | None = None) -> list[dict]:
    return get_playlist_tracks_checked(cfg, pl_id, timeout, source=source)[0]


def get_playlist_tracks_checked(cfg: object, pl_id: str, timeout: float = 6.0, *, source: str | None = None) -> tuple[list[dict], str | None]:
    """2026-12-08 Claude r27: like get_playlist_tracks, plus the error text, so the 本地曲库 page can tell
    "NAS 连不上" apart from an empty list (it used to show 0 首 when the NAS was asleep)."""
    pid_s = str(pl_id or '').strip()
    eff_source = source
    if eff_source is None and pid_s.startswith(('fnmusic:', 'smb:')):
        eff_source = pid_s.split(':', 1)[0]
    sub = _extract_sub_dict(cfg, source=eff_source)
    pub = public_subsonic_config(sub)
    if not pub['active']:
        return [], '私有曲库未启用或配置不完整'
    proto = _protocol_of(sub)
    if proto == 'fnmusic':
        import thinksmart_fnmusic as fnm
        trks, err = fnm.get_playlist_tracks_checked(sub, str(pl_id or '').strip(), timeout=timeout)
        if err is None:
            _note_reach(sub, None, 0.0)
        return trks, err
    if proto == 'smb':
        import thinksmart_smb_music as smbm
        return smbm.get_playlist_tracks_checked(sub, str(pl_id or '').strip(), timeout=timeout)
    try:
        trks = _playlist_tracks(sub, pub, str(pl_id or '').strip(), timeout)
        _note_reach(sub, None, 0.0)
        return trks, None
    except Exception as exc:
        return [], _redact_err_text(exc) or 'NAS 曲库读取失败'


def get_cue_range(cfg: object, song_id: str, timeout: float = 6.0, *, source: str | None = None,
                  album_id: str = '', probe_duration=None) -> dict | None:
    """Start/duration of a track inside a whole-image CUE album (fnOS Music only)."""
    sub = _extract_sub_dict(cfg, source=source)
    if not is_subsonic_active(sub) or _protocol_of(sub) != 'fnmusic':
        return None
    sid = str(song_id or '').strip()
    aid = str(album_id or '').strip()
    if not sid or not aid or not _SONG_ID_RE.fullmatch(sid) or not _SONG_ID_RE.fullmatch(aid):
        return None
    import thinksmart_fnmusic as fnm
    return fnm.get_cue_range(sub, sid, aid, timeout=timeout, probe_duration=probe_duration)


def _playlist_tracks(sub: dict, pub: dict, pid: str, timeout: float) -> list[dict]:
    sname = str(pub['name'])
    if pid == 'subsonic:random':
        sr = _api_get_json(sub, 'getRandomSongs', {'size': 60}, timeout=timeout)
        node = sr.get('randomSongs') if isinstance(sr.get('randomSongs'), dict) else {}
        return _song_list_from(node.get('song'), sname)
    if pid == 'subsonic:starred':
        sr = _api_get_json(sub, 'getStarred2', timeout=timeout)
        node = sr.get('starred2') if isinstance(sr.get('starred2'), dict) else {}
        tracks = _song_list_from(node.get('song'), sname)
        sig = _cfg_sig(sub)
        with _STAR_LOCK:
            if len(_STAR_CACHE) >= 8 and sig not in _STAR_CACHE:
                _STAR_CACHE.clear()
            _STAR_CACHE[sig] = (time.monotonic(), {t['subsonic_id'] for t in tracks})
        return tracks
    if pid in ('subsonic:recent', 'subsonic:newest'):
        rec_deadline = time.monotonic() + max(2.0, float(timeout or 6.0))
        albs, err = get_albums(sub, 'newest', size=8, timeout=min(float(timeout or 6.0), max(1.5, rec_deadline - time.monotonic())))
        if err:
            raise RuntimeError(err)
        tracks = []
        for alb in albs[:6]:
            rem_a = rec_deadline - time.monotonic()
            if rem_a <= 0.4:
                break
            with contextlib.suppress(Exception):
                sr_a = _api_get_json(sub, 'getAlbum', {'id': alb['id']}, timeout=min(float(timeout or 6.0), max(1.0, rem_a)))
                anode = sr_a.get('album') if isinstance(sr_a.get('album'), dict) else {}
                tracks.extend(_song_list_from(anode.get('song'), sname))
            if len(tracks) >= 60:
                break
        return tracks[:60]
    if pid.startswith('subsonic:album:'):
        aid = pid[len('subsonic:album:'):].strip()
        if not aid or not _SONG_ID_RE.fullmatch(aid):
            return []
        sr = _api_get_json(sub, 'getAlbum', {'id': aid}, timeout=timeout)
        anode = sr.get('album') if isinstance(sr.get('album'), dict) else {}
        return _song_list_from(anode.get('song'), sname)
    if pid.startswith('subsonic:pl:'):
        real_id = pid[len('subsonic:pl:'):].strip()
        if not real_id or not _SONG_ID_RE.fullmatch(real_id):
            return []
        sr = _api_get_json(sub, 'getPlaylist', {'id': real_id}, timeout=timeout)
        pnode = sr.get('playlist') if isinstance(sr.get('playlist'), dict) else {}
        return _song_list_from(pnode.get('entry'), sname)
    return []


_CJK_ST_PAIRS = (
    '伤傷', '爱愛', '梦夢', '风風', '语語', '岁歲', '恋戀', '泪淚', '华華', '国國',
    '粤粵', '独獨', '听聽', '说說', '谁誰', '让讓', '过過', '还還', '这這', '来來',
    '时時', '间間', '离離', '红紅', '蓝藍', '云雲', '飞飛', '鸟鳥', '鱼魚', '龙龍',
    '凤鳳', '声聲', '乐樂', '记記', '忆憶', '尘塵', '缘緣', '叹嘆', '愿願', '灯燈',
    '烟煙', '烛燭', '温溫', '旧舊', '双雙', '单單', '无無', '万萬', '阳陽', '阴陰',
    '飘飄', '远遠', '边邊', '乡鄉', '岛島', '岭嶺', '峡峽', '湾灣', '樱櫻', '叶葉',
    '树樹', '惊驚', '错錯', '对對', '给給', '总總', '会會', '没沒', '为為', '从從',
    '两兩', '点點', '头頭', '脸臉', '关關', '开開', '门門', '问問', '见見', '觉覺',
    '亲親', '欢歡', '难難', '绝絕', '断斷', '残殘', '终終', '经經', '网網', '线線',
    '结結', '续續', '轻輕', '车車', '轮輪', '转轉', '载載', '辉輝', '辈輩', '达達',
    '选選', '遗遺', '医醫', '释釋', '铁鐵', '银銀', '镜鏡', '长長', '闪閃', '阁閣',
    '阅閱', '际際', '随隨', '隐隱', '电電', '雾霧', '静靜', '响響', '页頁', '顶頂',
    '顺順', '须須', '预預', '领領', '频頻', '题題', '额額', '颜顏', '类類', '顾顧',
    '显顯', '饮飲', '饭飯', '饰飾', '馆館', '马馬', '驱驅', '验驗', '体體', '闹鬧',
    '郁鬱', '鲜鮮', '鲸鯨', '鸣鳴', '鸦鴉', '鸭鴨', '鸿鴻', '鸽鴿', '鹅鵝', '鹏鵬',
    '鹤鶴', '鹰鷹', '丽麗', '麦麥', '黄黃', '齐齊', '齿齒', '龄齡', '龟龜', '伦倫',
    '刘劉', '张張', '学學', '荣榮', '陈陳', '邓鄧', '许許', '谦謙', '杨楊', '钰鈺',
    '莹瑩', '苏蘇', '联聯', '谭譚', '咏詠', '罗羅', '卢盧', '赵趙', '传傳', '郑鄭',
    '恒恆', '费費', '驹駒', '宝寶', '滚滾', '辑輯', '录錄', '专專', '怀懷', '剧劇',
    '场場', '视視', '动動', '画畫', '戏戲', '钢鋼', '萨薩', '团團', '现現', '实實',
    '买買', '卖賣', '东東', '书書', '写寫', '归歸', '变變', '弯彎', '当當', '战戰',
    '拥擁', '择擇', '摇搖', '摆擺', '携攜', '敌敵', '数數', '昼晝', '晓曉', '杀殺',
    '极極', '桥橋', '档檔', '样樣', '检檢', '楼樓', '气氣', '决決', '浅淺', '济濟',
    '满滿', '灭滅', '灵靈', '热熱', '烧燒', '牵牽', '犹猶', '狱獄', '环環', '产產',
    '异異', '疯瘋', '痴癡', '尽盡', '盘盤', '众眾', '睁睜', '礼禮', '祸禍', '禅禪',
    '种種', '积積', '称稱', '稳穩', '穷窮', '竞競', '笔筆', '笼籠', '简簡', '节節',
    '苍蒼', '荡蕩', '药藥', '莲蓮', '获獲', '营營', '艺藝', '虚虛', '号號', '蚀蝕',
    '装裝', '补補', '袭襲', '观觀', '览覽', '触觸', '词詞', '诗詩', '话話', '认認',
    '设設', '访訪', '证證', '评評', '诉訴', '诚誠', '误誤', '请請', '诺諾', '读讀',
    '课課', '调調', '谈談', '谋謀', '谢謝', '谣謠', '谱譜', '贝貝', '负負', '财財',
    '贤賢', '质質', '贵貴', '贴貼', '贺賀', '贼賊', '资資', '赋賦', '赏賞', '赔賠',
    '赖賴', '赞贊', '赠贈', '赢贏', '跃躍', '踪蹤', '软軟', '较較', '辅輔', '辆輛',
    '输輸', '辞辭', '辽遼', '迁遷', '迈邁', '运運', '进進', '违違', '连連', '迟遲',
    '迹跡', '逊遜', '递遞', '遥遙', '邻鄰', '酿釀', '针針', '钉釘', '钟鐘', '钦欽',
    '钩鉤', '钮鈕', '钱錢', '钻鑽', '铃鈴', '铜銅', '铭銘', '锁鎖', '锐銳', '锡錫',
    '锦錦', '键鍵', '镇鎮', '闭閉', '闯闖', '闲閒', '闷悶', '闻聞', '阔闊', '队隊',
    '阵陣', '阶階', '陆陸', '险險', '雏雛', '韦韋', '韩韓', '韵韻', '项項', '顽頑',
    '顿頓', '颁頒', '颂頌', '颇頗', '颈頸', '颗顆', '颠顛', '饥饑', '饱飽', '饶饒',
    '驭馭', '驯馴', '驰馳', '驳駁', '驻駐', '驼駝', '驾駕', '驿驛', '骄驕', '骤驟',
    '鲁魯', '鲤鯉', '党黨',
)
_CJK_S2T_TABLE = str.maketrans({p[0]: p[1] for p in _CJK_ST_PAIRS})
_CJK_T2S_TABLE = str.maketrans({p[1]: p[0] for p in _CJK_ST_PAIRS})


def to_traditional_query(text: str) -> str:
    return str(text or '').translate(_CJK_S2T_TABLE)


def to_simplified_query(text: str) -> str:
    return str(text or '').translate(_CJK_T2S_TABLE)


def query_cjk_fallback(query: str) -> str:
    """Return opposite-script Chinese variant for zero-hit NAS search fallback, or '' if unchanged."""
    q = str(query or '').strip()
    if not q:
        return ''
    trad = to_traditional_query(q)
    if trad != q:
        return trad
    simp = to_simplified_query(q)
    if simp != q:
        return simp
    return ''


def search_songs(cfg: object, query: str, limit: int = 30, offset: int = 0, timeout: float = 5.0, *, source: str | None = None) -> list[dict]:
    if not str(query or '').strip():
        return []
    sub = _extract_sub_dict(cfg, source=source)
    began = time.monotonic()
    tracks, error = search_songs_checked(sub, query, limit, offset, _patience(sub, timeout))
    _note_reach(sub, error, time.monotonic() - began)
    return tracks


def search_songs_checked(cfg: object, query: str, limit: int = 30, offset: int = 0, timeout: float = 5.0, *, source: str | None = None) -> tuple[list[dict], str | None]:
    sub = _extract_sub_dict(cfg, source=source)
    pub = public_subsonic_config(sub)
    if not pub['active']:
        return [], 'NAS 曲库未启用或配置不完整'
    proto = _protocol_of(sub)
    if proto == 'fnmusic':
        import thinksmart_fnmusic as fnm
        return fnm.search_songs_checked(sub, query, limit=limit, offset=offset, timeout=timeout)
    if proto == 'smb':
        import thinksmart_smb_music as smbm
        return smbm.search_songs_checked(sub, query, limit=limit, offset=offset, timeout=timeout)
    q = str(query or '').strip()[:80]
    if not q:
        return [], None
    lim = max(1, min(60, int(limit or 30)))
    off = max(0, int(offset or 0))
    try:
        sr = _api_get_json(
            sub,
            'search3',
            {'query': q, 'songCount': lim, 'songOffset': off, 'artistCount': 0, 'albumCount': 0},
            timeout=timeout,
        )
    except Exception as exc:
        return [], str(exc)
    s3 = sr.get('searchResult3') if isinstance(sr.get('searchResult3'), dict) else {}
    tracks = _song_list_from(s3.get('song'), str(pub['name']))
    if not tracks and off == 0:
        alt_q = query_cjk_fallback(q)
        if alt_q:
            try:
                sr2 = _api_get_json(
                    sub,
                    'search3',
                    {'query': alt_q, 'songCount': lim, 'songOffset': 0, 'artistCount': 0, 'albumCount': 0},
                    timeout=min(float(timeout or 5.0), 4.0),
                )
                s3_alt = sr2.get('searchResult3') if isinstance(sr2.get('searchResult3'), dict) else {}
                tracks = _song_list_from(s3_alt.get('song'), str(pub['name']))
            except Exception:
                pass
    return tracks, None


_INLINE_LRC_TAG_RE = re.compile(r'<\d+:\d+(?:[.:]\d+)?>')


def _clean_lrc_text(txt: str) -> str:
    cleaned = _INLINE_LRC_TAG_RE.sub('', str(txt or ''))
    return ' '.join(cleaned.split())


_LRC_OFFSET_RE = re.compile(r'^\s*\[offset:\s*([+-]?\d{1,6})\s*\]', re.I | re.M)
_LRC_TS_TAG_RE = re.compile(r'\[(\d+):(\d+(?:[.:]\d+)?)\]')
_LRC_LEAD_TS_RE = re.compile(r'^((?:\s*\[\d+:\d+(?:[.:]\d+)?\])+)\s*(.*)$')


def _parse_lrc_lines(raw_text: str, early_ms: int = 0) -> list[dict]:
    """early_ms, like a positive [offset:] tag in the text, shows every line that much earlier."""
    raw = str(raw_text or '').lstrip('\ufeff').replace('\r\n', '\n').replace('\r', '\n')
    tag = _LRC_OFFSET_RE.search(raw)
    shift = (int(tag.group(1)) if tag else 0) / 1000 + early_ms / 1000
    parsed = []
    for line in raw.splitlines():
        s = line.strip()
        m_lead = _LRC_LEAD_TS_RE.match(s)
        if not m_lead:
            continue
        tags = _LRC_TS_TAG_RE.findall(m_lead.group(1))
        if not tags:
            continue
        txt = _clean_lrc_text(_LRC_TS_TAG_RE.sub(' ', m_lead.group(2)))
        if txt and not txt.startswith('offset:'):
            for mm, ss in tags:
                parsed.append({'time': round(max(0.0, int(mm) * 60 + float(ss.replace(':', '.')) - shift), 2), 'text': txt})
    parsed.sort(key=lambda x: x['time'])
    return parsed


def _plain_lyric_lines(lines) -> list[dict]:
    """Lyrics without times: the page shows them as one unsynchronised block."""
    texts = [t for t in (_clean_lrc_text(ln) for ln in lines) if t]
    return [{'time': 0.0 if i == 0 else 99999.0, 'text': t, 'unsynced': True} for i, t in enumerate(texts[:120])]


def lyric_lines(text: str, early_ms: int = 0) -> list[dict]:
    raw = str(text or '').lstrip('\ufeff')
    lines = _parse_lrc_lines(raw, early_ms)
    if lines or re.search(r'\[\d+:\d', raw):          # times without any words: an empty or broken file, not plain text
        return lines
    return _plain_lyric_lines(ln for ln in raw.splitlines() if not re.match(r'\s*\[[a-z#]+:[^\]]*\]\s*$', ln, re.I))


def get_lyrics(cfg: object, song_id: str, artist: str = '', title: str = '', timeout: float = 4.0, *, source: str | None = None) -> list[dict]:
    """Fetch synced lyrics via OpenSubsonic getLyricsBySongId with getLyrics fallback."""
    sub = _extract_sub_dict(cfg, source=source)
    if not is_subsonic_active(sub):
        return []
    proto = _protocol_of(sub)
    if proto == 'fnmusic':
        import thinksmart_fnmusic as fnm
        return fnm.get_lyrics(sub, song_id, timeout=timeout)
    if proto == 'smb':
        import thinksmart_smb_music as smbm
        return smbm.get_lyrics(sub, song_id, timeout=timeout)
    sid = str(song_id or '').strip()
    deadline = time.monotonic() + max(1.0, float(timeout or 4.0))
    plain_fallback: list[str] = []
    if sid and _SONG_ID_RE.fullmatch(sid):
        with contextlib.suppress(Exception):
            rem1 = max(1.0, deadline - time.monotonic())
            sr = _api_get_json(sub, 'getLyricsBySongId', {'id': sid}, timeout=rem1)
            ll = sr.get('lyricsList') if isinstance(sr.get('lyricsList'), dict) else {}
            items = ll.get('structuredLyrics') if isinstance(ll.get('structuredLyrics'), list) else []
            # Prefer synced structured lyrics first
            for item in items:
                if not isinstance(item, dict):
                    continue
                lines = item.get('line') if isinstance(item.get('line'), list) else []
                off_raw = item.get('offset')
                off_ms = 0
                if isinstance(off_raw, (int, float)) and not isinstance(off_raw, bool) and math.isfinite(float(off_raw)) and abs(float(off_raw)) < 600000:
                    off_ms = int(round(float(off_raw)))
                if item.get('synced'):
                    parsed = []
                    for ln in lines:
                        if not isinstance(ln, dict):
                            continue
                        val = _clean_lrc_text(ln.get('value') or '')
                        if not val:
                            continue
                        st_ms = ln.get('start')
                        if isinstance(st_ms, (int, float)) and not isinstance(st_ms, bool) and math.isfinite(float(st_ms)):
                            parsed.append({'time': round(max(0.0, float(st_ms) - off_ms) / 1000.0, 2), 'text': val})
                    if parsed:
                        parsed.sort(key=lambda x: x['time'])
                        return parsed
                else:
                    raw_blob = '\n'.join(str(ln.get('value') or '') for ln in lines if isinstance(ln, dict))
                    lrc = _parse_lrc_lines(raw_blob, early_ms=off_ms)
                    if lrc:
                        return lrc
                    if not plain_fallback:
                        plain_fallback = [
                            cleaned for ln in lines
                            if isinstance(ln, dict) and (cleaned := _clean_lrc_text(ln.get('value') or ''))
                        ]

    rem2 = deadline - time.monotonic()
    if (artist or title) and rem2 > 0.5:
        with contextlib.suppress(Exception):
            sr2 = _api_get_json(sub, 'getLyrics', {'artist': str(artist or '').strip(), 'title': str(title or '').strip()}, timeout=max(1.0, rem2))
            lyr = sr2.get('lyrics') if isinstance(sr2.get('lyrics'), dict) else {}
            val = str(lyr.get('value') or '')
            lines2 = lyric_lines(val)
            if lines2 and not lines2[0].get('unsynced'):
                return lines2
            if not plain_fallback and lines2:
                plain_fallback = [ln['text'] for ln in lines2 if ln.get('text')]

    return _plain_lyric_lines(plain_fallback)


def is_starred(cfg: object, song_id: str, timeout: float = 4.0, *, source: str | None = None) -> bool | None:
    sub = _extract_sub_dict(cfg, source=source)
    if not is_subsonic_active(sub):
        return None
    proto = _protocol_of(sub)
    if proto == 'fnmusic':
        import thinksmart_fnmusic as fnm
        return fnm.is_starred(sub, song_id, timeout=timeout)
    if proto == 'smb':
        return False
    sid = str(song_id or '').strip()
    if not _SONG_ID_RE.fullmatch(sid):
        return None
    sig = _cfg_sig(sub)
    now_m = time.monotonic()
    with _STAR_LOCK:
        hit = _STAR_CACHE.get(sig)
        if hit is not None and (now_m - hit[0]) < _STAR_CACHE_TTL:
            return sid in hit[1]
    try:
        sr = _api_get_json(sub, 'getStarred2', timeout=timeout)
        node = sr.get('starred2') if isinstance(sr.get('starred2'), dict) else {}
        songs = node.get('song') if isinstance(node.get('song'), list) else []
        ids = {str(x.get('id') or '').strip() for x in songs if isinstance(x, dict) and x.get('id')}
        with _STAR_LOCK:
            if len(_STAR_CACHE) >= 8 and sig not in _STAR_CACHE:
                _STAR_CACHE.clear()
            _STAR_CACHE[sig] = (time.monotonic(), ids)
        return sid in ids
    except Exception:
        return None


def set_star(cfg: object, song_id: str, on: bool, timeout: float = 4.0, *, source: str | None = None) -> dict[str, object]:
    sub = _extract_sub_dict(cfg, source=source)
    if not is_subsonic_active(sub):
        return {'ok': False, 'error': '私有曲库未启用'}
    proto = _protocol_of(sub)
    if proto == 'fnmusic':
        import thinksmart_fnmusic as fnm
        return fnm.set_star(sub, song_id, on, timeout=timeout)
    if proto == 'smb':
        return {'ok': False, 'error': '共享文件夹里的歌不能收藏'}
    sid = str(song_id or '').strip()
    if not _SONG_ID_RE.fullmatch(sid):
        return {'ok': False, 'error': '无效歌曲 ID'}
    ep = 'star' if on else 'unstar'
    try:
        _api_get_json(sub, ep, {'id': sid}, timeout=timeout)
    except Exception as exc:
        return {'ok': False, 'error': str(exc)}
    sig = _cfg_sig(sub)
    with _STAR_LOCK:
        hit = _STAR_CACHE.get(sig)
        if hit is not None:
            ids = set(hit[1])
            if on:
                ids.add(sid)
            else:
                ids.discard(sid)
            _STAR_CACHE[sig] = (time.monotonic(), ids)
    return {'ok': True, 'liked': bool(on), 'message': '已收藏到 NAS 曲库' if on else '已取消 NAS 收藏'}


def scrobble(cfg: object, song_id: str, submission: bool = True, timeout: float = 3.0, *, source: str | None = None) -> bool:
    sub = _extract_sub_dict(cfg, source=source)
    if _protocol_of(sub) != 'subsonic' or not is_subsonic_active(sub):
        return False
    sid = str(song_id or '').strip()
    if not _SONG_ID_RE.fullmatch(sid):
        return False
    try:
        _api_get_json(
            sub,
            'scrobble',
            {'id': sid, 'time': int(time.time() * 1000), 'submission': 'true' if submission else 'false'},
            timeout=timeout,
        )
        return True
    except Exception:
        return False


def build_stream_url(cfg: object, song_id: str, quality_level: str = 'lossless', *, resolve_dns: bool = True) -> str | None:
    sub = _extract_sub_dict(cfg)
    if _protocol_of(sub) != 'subsonic' or not is_subsonic_active(sub):
        return None
    sid = str(song_id or '').strip()
    if not _SONG_ID_RE.fullmatch(sid):
        return None
    params: dict[str, object] = {'id': sid}
    if bool(sub.get('raw_stream', True)):
        params['format'] = 'raw'
    elif quality_level == 'hq':
        params['maxBitRate'] = 320
        params['format'] = 'mp3'
    elif quality_level != 'lossless':
        params['maxBitRate'] = 128
        params['format'] = 'mp3'
    try:
        return _build_rest_url(sub, 'stream', params, resolve_dns=resolve_dns)
    except Exception:
        return None


def is_valid_configured_stream_url(cfg: object, url: object) -> bool:
    """Verify URL matches the currently configured Subsonic server origin and /rest/stream path."""
    if not isinstance(url, str):
        return False
    u_s = url.strip()
    if not u_s or any(ord(c) <= 0x20 or ord(c) == 0x7f for c in u_s):
        return False
    sub = _extract_sub_dict(cfg)
    if _protocol_of(sub) != 'subsonic' or not is_subsonic_active(sub):
        return False
    base, err = validate_subsonic_url(sub.get('url') or '', resolve_dns=True)
    if err or not base:
        return False
    try:
        b_sp = urllib.parse.urlsplit(base)
        u_sp = urllib.parse.urlsplit(url.strip())
    except ValueError:
        return False
    if u_sp.scheme != b_sp.scheme or u_sp.netloc.lower() != b_sp.netloc.lower():
        return False
    expected_path = (b_sp.path.rstrip('/') + '/rest/stream')
    if u_sp.path != expected_path:
        return False
    return _is_allowed_subsonic_host(u_sp.hostname or '', resolve_dns=True)


def prepare_source(cfg: object, *, source: str | None = None) -> None:
    """Shared folders only: read the file list in the background, before somebody opens it."""
    sub = _extract_sub_dict(cfg, source=source)
    if _protocol_of(sub) == 'smb' and is_subsonic_active(sub):
        with contextlib.suppress(Exception):
            import thinksmart_smb_music as smbm
            smbm.start_scan(sub)


def source_state(cfg: object, *, source: str | None = None) -> dict[str, object]:
    """Shared folders only: {'scanning', 'found', 'note'} for the library page."""
    sub = _extract_sub_dict(cfg, source=source)
    if _protocol_of(sub) == 'smb' and is_subsonic_active(sub):
        with contextlib.suppress(Exception):
            import thinksmart_smb_music as smbm
            return smbm.scan_state(sub)
    return {}


def cache_track_duration(cfg: object, song_id: str, duration_sec: int, *, source: str | None = None) -> None:
    sub = _extract_sub_dict(cfg, source=source)
    if _protocol_of(sub) == 'smb':
        with contextlib.suppress(Exception):
            import thinksmart_smb_music as smbm
            smbm.cache_track_duration(sub, song_id, duration_sec)


def open_stream(cfg: object, song_id: str, quality: str, byte_range: str = '', timeout: float = 20.0, *, source: str | None = None):
    """Open the authenticated NAS stream without exposing credentials to the decoder."""
    sub = _extract_sub_dict(cfg, source=source)
    if not is_subsonic_active(sub):
        raise ValueError('NAS 曲库未启用或配置不完整')
    sid = str(song_id or '').strip()
    if not _SONG_ID_RE.fullmatch(sid):
        raise ValueError('无效歌曲编号')
    proto = _protocol_of(sub)
    if proto == 'fnmusic':
        import thinksmart_fnmusic as fnm
        resp = fnm.open_stream(sub, sid, byte_range=byte_range, timeout=timeout)
        _note_reach(sub, None, 0.0)
        return resp
    if proto == 'smb':
        import thinksmart_smb_music as smbm
        resp = smbm.open_stream(sub, sid, byte_range=byte_range, timeout=timeout)
        _note_reach(sub, None, 0.0)
        return resp
    url = build_stream_url(sub, sid, quality, resolve_dns=False)
    if not url:
        raise ValueError('NAS 曲库未启用或曲目编号无效')
    headers = {'User-Agent': 'ThinkSmart-View-Music/1.0', 'Accept-Encoding': 'identity'}
    if byte_range and re.fullmatch(r'bytes=(?:\d{1,20}-\d{0,20}|-\d{1,20})', byte_range):
        headers['Range'] = byte_range
    try:
        upstream = _DIRECT_OPENER.open(urllib.request.Request(url, headers=headers), timeout=timeout)
    except urllib.error.HTTPError as he:
        if he.code == 416:
            return he
        he.close()
        if he.code in (404, 410):
            raise SongError('NAS 上找不到这首歌了，请刷新曲库') from None
        raise RuntimeError(f'服务器返回 HTTP {he.code}') from None
    except (OSError, http.client.HTTPException) as exc:
        raise RuntimeError(net_error_text(exc)) from None
    ctype = upstream.headers.get_content_type() if 'Content-Type' in upstream.headers else 'application/octet-stream'
    if upstream.status not in (200, 206) or not (
        ctype.startswith('audio/') or ctype in ('application/octet-stream', 'binary/octet-stream', 'application/ogg', 'application/x-ogg', 'video/mp4')
    ):
        body = b''
        with contextlib.suppress(Exception):
            body = upstream.read(4096)
        upstream.close()
        code = next((int(a or b) for a, b in re.findall(rb'"code"\s*:\s*(\d{1,4})|\bcode="(\d{1,4})"', body)), 0)
        if code and code != 70:             # 70 = this song is gone; the others concern the account or the server
            raise RuntimeError(_friendly_subsonic_error(code, ''))
        raise SongError('NAS 上找不到这首歌了，请刷新曲库' if code == 70 else 'NAS 未返回可播放的音频流')
    _note_reach(sub, None, 0.0)
    return upstream


def fetch_cover(cfg: object, cover_id: str, size: int = 500, timeout: float = 5.0, *, source: str | None = None) -> tuple[bytes, str] | None:
    sub = _extract_sub_dict(cfg, source=source)
    if not is_subsonic_active(sub):
        return None
    cid = str(cover_id or '').strip()
    if not _COVER_ID_RE.fullmatch(cid):
        return None
    proto = _protocol_of(sub)
    if proto == 'fnmusic':
        import thinksmart_fnmusic as fnm
        return fnm.fetch_cover(sub, cid, timeout=timeout, size=size)
    if proto == 'smb':
        import thinksmart_smb_music as smbm
        return smbm.fetch_cover(sub, cid, timeout=timeout, size=size)
    sz = max(64, min(1000, int(size or 500)))
    ckey = (_cfg_sig(sub), cid, sz)
    now_m = time.monotonic()
    with _COVER_LOCK:
        hit = _COVER_CACHE.get(ckey)
        if hit is not None:
            if hit[1] is None:
                if (now_m - hit[0]) < _NEGATIVE_COVER_TTL:
                    return None
            elif (now_m - hit[0]) < 1800.0:
                return hit[1], hit[2]
    try:
        url = _build_rest_url(sub, 'getCoverArt', {'id': cid, 'size': sz}, resolve_dns=False)
    except Exception:
        return None
    req = urllib.request.Request(url, headers={'User-Agent': 'ThinkSmart-View-Music/1.0'}, method='GET')
    neg_cache = False
    try:
        with _DIRECT_OPENER.open(req, timeout=timeout) as resp:
            ctype = str(resp.headers.get('Content-Type') or '').split(';', 1)[0].strip().lower()
            if ctype == 'image/jpg':
                ctype = 'image/jpeg'
            if ctype not in _RASTER_TYPES:
                neg_cache = True
                data = b''
            else:
                cl = str(resp.headers.get('Content-Length') or '').strip()
                if cl.isdigit() and int(cl) > MAX_COVER_BYTES:
                    neg_cache = True
                    data = b''
                else:
                    raw = resp.read(MAX_COVER_BYTES + 1)
                    if not raw or len(raw) > MAX_COVER_BYTES:
                        neg_cache = True
                        data = b''
                    else:
                        data = raw
    except urllib.error.HTTPError as he:
        he.close()
        if he.code in (404, 410):
            neg_cache = True
        data = b''
        ctype = ''
    except Exception:
        return None
    if not data:
        if neg_cache:
            with _COVER_LOCK:
                while len(_COVER_CACHE) >= _COVER_CACHE_MAX:
                    _COVER_CACHE.pop(next(iter(_COVER_CACHE)), None)
                _COVER_CACHE[ckey] = (time.monotonic(), None, '')
        return None
    with _COVER_LOCK:
        _COVER_CACHE.pop(ckey, None)
        resident = sum(len(entry[1] or b'') for entry in _COVER_CACHE.values())
        while _COVER_CACHE and (len(_COVER_CACHE) >= _COVER_CACHE_MAX or resident + len(data) > _COVER_CACHE_BYTES):
            resident -= len(_COVER_CACHE[next(iter(_COVER_CACHE))][1] or b'')
            _COVER_CACHE.pop(next(iter(_COVER_CACHE)), None)
        _COVER_CACHE[ckey] = (time.monotonic(), data, ctype)
    return data, ctype
