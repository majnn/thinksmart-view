"""Pure-Python SMB2/3 (smbprotocol) NAS music client for ThinkSmart View.

Zero kernel CIFS dependency and zero root mount required. Connects to LAN SMB
shares (`smb://host[:port]/share[/subpath]` or `\\\\host\\share[\\subpath]`),
indexes lossless/compressed audio files, reads folder covers / embedded FLAC,
ID3v2 & MP4 covers / sidecar or embedded lyrics, and serves HTTP Range-capable streams.

2026-12-10 Claude r32, checked against a real Samba 4.19 server:
- sign-in: an account is always signed (SMB 3.1.1 servers refuse an unsigned one), a guest is not (it has no key);
- the file list is built by one background scan, shown while it grows, kept on disk and used at once after a
  restart, so playing the next song never waits for a full scan;
- a lost connection is replaced once per call, and a song that is playing goes on from the same byte.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import ipaddress
import json
import logging
import mimetypes
import os
import random
import re
import socket
import stat
import struct
import sys
import threading
import time
import unicodedata
import urllib.parse
from pathlib import Path

log = logging.getLogger('qqmusic.smb')

_AUDIO_EXTS = frozenset({
    '.flac', '.wav', '.mp3', '.m4a', '.aac', '.ogg', '.opus', '.wma',
    '.ape', '.alac', '.aiff', '.aif', '.wv', '.dsf', '.dff', '.tta', '.mpc',
})
_LOSSLESS_EXTS = frozenset({'.flac', '.wav', '.alac', '.ape', '.aiff', '.aif', '.wv', '.dsf', '.dff', '.tta'})
_PICTURE_EXTS = frozenset({'.jpg', '.jpeg', '.png', '.webp', '.bmp', '.gif'})
_COVER_STEMS = ('cover', 'folder', 'front', '封面', 'album', 'albumart')
_TAGGED_COVER_EXTS = frozenset({'.flac', '.mp3', '.m4a', '.alac'})
_SKIP_DIRS = frozenset({'@eaDir', '#recycle', '#snapshot', '@recycle', '$RECYCLE.BIN', 'System Volume Information', '.Trash', '.Spotlight-V100', 'lost+found'})
_SKIP_DIRS_LOWER = frozenset(s.lower() for s in _SKIP_DIRS)
_FORBIDDEN_SHARES = frozenset({'IPC$', 'ADMIN$', 'PRINT$', 'FAX$'})
_DRIVE_SHARE_RE = re.compile(r'^[A-Za-z]\$$')
_FILE_ATTRIBUTE_REPARSE_POINT = 0x0400
_MIME_MAP = {
    '.flac': 'audio/flac',
    '.wav': 'audio/wav',
    '.mp3': 'audio/mpeg',
    '.m4a': 'audio/mp4',
    '.alac': 'audio/mp4',
    '.aac': 'audio/aac',
    '.ogg': 'audio/ogg',
    '.opus': 'audio/opus',
    '.wma': 'audio/x-ms-wma',
    '.ape': 'audio/x-ape',
    '.aiff': 'audio/aiff',
    '.aif': 'audio/aiff',
    '.wv': 'audio/x-wavpack',
    '.dsf': 'audio/x-dsf',
    '.dff': 'audio/x-dff',
    '.tta': 'audio/x-tta',
    '.mpc': 'audio/x-musepack',
}
_INDEX_TTL = 600.0            # browsing a list older than this looks for new files in the background
_SCAN_RETRY_S = 8.0           # after a failed scan, wait this long before trying again by itself
_SCAN_LIMIT_S = 900.0
_PUBLISH_S = 1.0              # a first scan shows what it has found so far this often
_MAX_DEPTH = 8
_MAX_TRACKS = 12000
_MAX_COVER_BYTES = 6 * 1024 * 1024
_SERVE_COVER_BYTES = 2 * 1024 * 1024
_COVER_CACHE_MAX = 64
_COVER_CACHE_BYTES = 4 * 1024 * 1024
_NEGATIVE_COVER_TTL = 300.0
_POOL_IDLE_TTL = 300.0
_RASTER_TYPES = frozenset({'image/jpeg', 'image/png', 'image/webp', 'image/gif', 'image/avif', 'image/bmp'})
_COVER_MIME_MAP = {
    '.jpg': 'image/jpeg',
    '.jpeg': 'image/jpeg',
    '.png': 'image/png',
    '.webp': 'image/webp',
    '.gif': 'image/gif',
    '.bmp': 'image/bmp',
}

_LIB_LOCK = threading.Lock()
_DISK_LOCK = threading.Lock()
_SMB_INIT_MOD = None
_LIBS: dict[str, '_Lib'] = {}
_INDEX_DIR: Path | None = None
_COVER_LOCK = threading.Lock()
_COVER_CACHE: dict[tuple[str, str, int], tuple[float, bytes | None, str]] = {}
_POOL_LOCK = threading.Lock()
_POOLS: dict[tuple[str, str], '_Pool'] = {}
_POOL_REAP_TIMER: threading.Timer | None = None
_ACTIVE_STREAMS = 0
_PLAYBACK_BUSY = False


def set_playback_busy(active: bool) -> None:
    global _PLAYBACK_BUSY
    _PLAYBACK_BUSY = bool(active)


def _adj_active_streams(delta: int) -> None:
    global _ACTIVE_STREAMS
    with _POOL_LOCK:
        _ACTIVE_STREAMS = max(0, _ACTIVE_STREAMS + delta)


class SmbError(RuntimeError):
    """Its text is meant for the person in front of the screen."""


class SmbSongError(SmbError):
    song_only = True            # the next song may well play


class _Pool:
    """One signed-in connection on either the metadata channel or the audio streaming channel."""
    __slots__ = ('at', 'cache', 'users', 'target', 'retired', 'smb', 'lock')

    def __init__(self):
        self.at = time.monotonic()
        self.cache: dict = {}
        self.users = 0          # open songs: an idle timer must not cut a long one off
        self.target: tuple[str, int, str, str] | None = None
        self.retired = False
        self.smb = None
        self.lock = threading.Lock()


class _Track:
    __slots__ = ('tid', 'rel', 'size', 'title', 'artist', 'album', 'cover', 'lrc', 'duration')


class _Folder:
    __slots__ = ('fid', 'name', 'rel', 'cover', 'mtime', 'tracks', 'picture')


class _Index:
    __slots__ = ('at', 'tracks', 'by_id', 'folders', 'covers', 'partial', 'cut', 'skipped', 'words')

    def __init__(self):
        self.at = time.monotonic()
        self.tracks: list[_Track] = []
        self.by_id: dict[str, _Track] = {}
        self.folders: dict[str, _Folder] = {}
        self.covers: dict[str, str] = {}      # id of a folder picture -> its path on the share
        self.partial = True
        self.cut = False                      # more than _MAX_TRACKS songs or _SCAN_LIMIT_S
        self.skipped = 0                      # sub-folders this account may not open
        self.words: list[tuple[str, str, str, str]] | None = None

    def snapshot(self) -> '_Index':
        new = _Index()
        new.tracks, new.by_id = list(self.tracks), dict(self.by_id)
        new.folders, new.covers = dict(self.folders), dict(self.covers)
        new.skipped = self.skipped
        return new


class _Lib:
    """The file list of one configured share and the scan that fills it."""

    def __init__(self, sig: str):
        self.sig = sig
        self.idx: _Index | None = None
        self.lock = threading.Lock()
        self.scan: threading.Thread | None = None
        self.done = threading.Event()
        self.done.set()
        self.stop = False
        self.err: Exception | None = None
        self.err_at = -1e9
        self.found = 0
        self.disk_tried = False
        self.new_durations = 0
        self.save_timer: threading.Timer | None = None


# ---------------------------------------------------------------- connection

def _close_conn_cache(smbclient_mod, cache: dict | None) -> None:
    if smbclient_mod is not None and cache and hasattr(smbclient_mod, 'reset_connection_cache'):
        with contextlib.suppress(Exception):
            smbclient_mod.reset_connection_cache(fail_on_error=False, connection_cache=cache)


def _schedule_pool_reaper_locked() -> None:
    global _POOL_REAP_TIMER
    if _POOL_REAP_TIMER is None and _POOLS:
        t = threading.Timer(_POOL_IDLE_TTL + 5.0, _reap_idle_pools)
        t.daemon = True
        t.start()
        _POOL_REAP_TIMER = t


def _reap_idle_pools() -> None:
    global _POOL_REAP_TIMER
    now = time.monotonic()
    stale: list[tuple[object, dict]] = []
    with _POOL_LOCK:
        _POOL_REAP_TIMER = None
        for k in list(_POOLS):
            p = _POOLS[k]
            if p.users <= 0 and (now - p.at) > _POOL_IDLE_TTL:
                _POOLS.pop(k)
                if p.cache:
                    stale.append((p.smb, p.cache))
                    p.cache = {}
        _schedule_pool_reaper_locked()
    fallback_smb = sys.modules.get('smbclient')
    for psmb, c in stale:
        _close_conn_cache(psmb or fallback_smb, c)


def _acquire_pool(sub: dict, smbclient_mod, channel: str = 'meta') -> _Pool:
    sig = _cfg_sig(sub)
    pkey = (sig, channel)
    now = time.monotonic()
    stale: list[tuple[object, dict]] = []
    with _POOL_LOCK:
        for k in list(_POOLS):
            if k[0] != sig:
                old_p = _POOLS.pop(k)
                old_p.retired = True
                if old_p.users <= 0 and old_p.cache:
                    stale.append((old_p.smb, old_p.cache))
                    old_p.cache = {}
        pool = _POOLS.get(pkey)
        if pool is None:
            pool = _POOLS[pkey] = _Pool()
        pool.at = now
        pool.users += 1
        if smbclient_mod is not None:
            pool.smb = smbclient_mod
        _schedule_pool_reaper_locked()
    for psmb, c in stale:
        _close_conn_cache(psmb or smbclient_mod, c)
    return pool


def _release_pool(pool: _Pool | None, *, broken: bool = False) -> None:
    if pool is None:
        return
    drop_cache = None
    drop_smb = None
    with _POOL_LOCK:
        if broken:
            _retire_pool_locked(pool)
        pool.users = max(0, pool.users - 1)
        pool.at = time.monotonic()
        if pool.users == 0 and pool.retired and pool.cache:
            drop_cache = pool.cache
            drop_smb = pool.smb
            pool.cache = {}
    if drop_cache:
        _close_conn_cache(drop_smb or sys.modules.get('smbclient'), drop_cache)


def _get_pool(sub: dict, smbclient_mod, channel: str = 'meta') -> _Pool:
    sig = _cfg_sig(sub)
    pkey = (sig, channel)
    now = time.monotonic()
    stale: list[tuple[object, dict]] = []
    with _POOL_LOCK:
        for k in list(_POOLS):
            if k[0] != sig:
                old_p = _POOLS.pop(k)
                old_p.retired = True
                if old_p.users <= 0 and old_p.cache:
                    stale.append((old_p.smb, old_p.cache))
                    old_p.cache = {}
        pool = _POOLS.get(pkey)
        if pool is None:
            pool = _POOLS[pkey] = _Pool()
        pool.at = now
        if smbclient_mod is not None:
            pool.smb = smbclient_mod
        _schedule_pool_reaper_locked()
    for psmb, c in stale:
        _close_conn_cache(psmb or smbclient_mod, c)
    return pool


def _drop_pool(sub: dict, pool: _Pool, smbclient_mod, channel: str = 'meta') -> None:
    """Forget a broken connection; active streams finish or retire it instead of cutting the socket mid-song."""
    pkey = (_cfg_sig(sub), channel)
    close_cache = None
    drop_smb = None
    with _POOL_LOCK:
        if _POOLS.get(pkey) is pool:
            _POOLS.pop(pkey, None)
        if pool.users > 0:
            pool.retired = True
        else:
            close_cache = pool.cache
            drop_smb = pool.smb
            pool.cache = {}
    if close_cache:
        _close_conn_cache(drop_smb or smbclient_mod, close_cache)


def _retire_pool_locked(pool: _Pool) -> None:
    for k in [key for key, val in _POOLS.items() if val is pool]:
        _POOLS.pop(k, None)
    pool.retired = True


def _cancel_lib_timer(lib: _Lib) -> None:
    with lib.lock:
        tmr = lib.save_timer
        lib.save_timer = None
    if tmr is not None:
        tmr.cancel()


def clear_caches() -> None:
    """The settings were saved. A song that is playing keeps its connection; the list is read again from disk."""
    libs_old: list[_Lib] = []
    with _LIB_LOCK:
        for lib in _LIBS.values():
            lib.stop = True
            libs_old.append(lib)
        _LIBS.clear()
    for lib in libs_old:
        _cancel_lib_timer(lib)
    with _COVER_LOCK:
        _COVER_CACHE.clear()
    stale: list[tuple[object, dict]] = []
    with _POOL_LOCK:
        for k in list(_POOLS):
            p = _POOLS.pop(k)
            p.retired = True
            if p.users <= 0 and p.cache:
                stale.append((p.smb, p.cache))
                p.cache = {}
    fallback_smb = sys.modules.get('smbclient')
    for psmb, c in stale:
        _close_conn_cache(psmb or fallback_smb, c)


def _subsonic_helpers():
    import thinksmart_subsonic as ss
    return ss


def _import_smbclient():
    global _SMB_INIT_MOD
    cached = sys.modules.get('smbclient')
    if cached is not None and _SMB_INIT_MOD is cached:
        return cached
    here = Path(__file__).resolve().parent
    for extra in (
        str(here / 'thinksmart_smb_vendor.zip'),
        '/usr/local/bin/thinksmart_smb_vendor.zip',
        str(here.parent.parent / 'vendor'),
        '/opt/thinksmart-addons/vendor',
        '/usr/lib/python3/dist-packages',
    ):
        if extra and (os.path.isdir(extra) or os.path.isfile(extra)) and extra not in sys.path:
            sys.path.append(extra)
    # A server that stops answering is given up after two silent periods of this length. The library's own value is
    # ten minutes, long enough to block every playback thread of the music service.
    os.environ.setdefault('SMB_EXPERIMENTAL_TRANSPORT_RECEIVE_TIMEOUT', '10')
    try:
        import smbclient  # type: ignore
        if hasattr(smbclient, 'ClientConfig'):
            with contextlib.suppress(Exception):
                # password='': without it an empty password becomes None, the library looks for a Kerberos/NTLM
                # credential file and no guest can ever sign in.
                smbclient.ClientConfig(skip_dfs=True, password='')
        for name in ('smbprotocol', 'smbclient', 'spnego'):
            # every failure also reaches the caller as an exception; the library would add a stack trace for each
            logging.getLogger(name).setLevel(logging.CRITICAL)
        _SMB_INIT_MOD = smbclient
        return smbclient
    except ImportError as e:
        raise RuntimeError('未安装 smbprotocol / python3-cryptography 依赖，请在设备检查 /opt/thinksmart-addons/vendor 与系统依赖') from e


def _split_host_port(raw_host: str) -> tuple[str | None, int | None, str | None]:
    hp = str(raw_host or '').strip()
    if not hp:
        return None, None, 'SMB 地址缺少主机 IP 或域名'
    if '@' in hp:
        return None, None, '请将账号密码填在下方输入框，不要写在地址中'
    if hp.startswith('['):
        rb = hp.find(']')
        if rb <= 1:
            return None, None, 'SMB 地址格式无效'
        host = hp[1:rb].strip()
        rest = hp[rb + 1:]
        if not rest:
            return host, None, None
        if not rest.startswith(':'):
            return None, None, 'SMB 端口号无效'
        port_s = rest[1:]
    elif hp.count(':') >= 2:
        # Bare IPv6 address (e.g. from UNC \\fd00::10\music)
        try:
            ipaddress.ip_address(hp)
        except ValueError:
            return None, None, 'SMB IPv6 地址无效'
        return hp, None, None
    elif ':' in hp:
        host, port_s = hp.rsplit(':', 1)
    else:
        return hp, None, None
    if not port_s.isdigit():
        return None, None, 'SMB 端口号无效'
    port = int(port_s)
    if not (1 <= port <= 65535):
        return None, None, 'SMB 端口号超出范围'
    return host.strip(), port, None


def validate_smb_url(raw_url: object, resolve_dns: bool = True) -> tuple[str | None, str | None]:
    """Validate and normalize `smb://host[:port]/share[/subpath]` or `\\\\host\\share[\\subpath]`."""
    ss = _subsonic_helpers()
    s = ss.tidy_address(raw_url)
    if not s:
        return '', None
    if len(s) > 300 or any(ord(c) < 0x20 or ord(c) == 0x7f for c in s):
        return None, 'SMB 地址长度超限或包含非法字符'
    if s[:4].lower() == 'smb:':             # a Windows path (\\\\host\\share) may follow the prefilled start
        s = 'smb://' + s[4:].lstrip('/\\').replace('\\', '/')
    if s.startswith('\\\\') or s.startswith('//') or '://' not in s:
        body = s.lstrip('\\/').replace('\\', '/')
        segs = body.split('/')
        host_part = segs[0] if segs else ''
        host, port, h_err = _split_host_port(host_part)
        if h_err or not host:
            return None, h_err or 'SMB 地址缺少主机 IP 或域名'
        raw_parts = segs[1:]
        parts = []
        for p in raw_parts:
            if not p or p == '.':
                continue
            if p == '..' or '\\' in p or any(ord(c) < 0x20 or ord(c) == 0x7f for c in p):
                return None, 'SMB 共享路径包含非法目录跳转'
            parts.append(p)
    else:
        try:
            sp = urllib.parse.urlsplit(s)
        except ValueError:
            return None, 'SMB 地址格式无效'
        if sp.scheme.lower() != 'smb':
            return None, 'SMB 地址须以 smb:// 或 \\\\ 开头'
        if sp.username is not None or sp.password is not None:
            return None, '请将账号密码填在下方输入框，不要写在地址中'
        if sp.query or sp.fragment:
            return None, 'SMB 地址不能包含 ? 或 # 查询片段'
        host = (sp.hostname or '').strip()
        if not host:
            return None, 'SMB 地址缺少主机 IP 或域名'
        try:
            port = sp.port
        except ValueError:
            return None, 'SMB 端口号无效'
        if port is not None and not (1 <= port <= 65535):
            return None, 'SMB 端口号超出范围'
        raw_parts = [p for p in (sp.path or '').replace('\\', '/').split('/') if p]
        parts = []
        for seg in raw_parts:
            dec = urllib.parse.unquote(seg)
            if not dec or dec == '.':
                continue
            if dec == '..' or '/' in dec or '\\' in dec or any(ord(c) < 0x20 or ord(c) == 0x7f for c in dec):
                return None, 'SMB 地址包含非法路径段'
            parts.append(dec)
    if not ss._is_allowed_subsonic_host(host, resolve_dns=resolve_dns):
        return None, 'SMB 主机不允许指向本机回环或链路本地地址'
    if not parts:
        return None, '地址最后还要写共享文件夹的名字，例如 smb://192.168.1.10/music'
    if _is_forbidden_share(parts[0]):
        return None, '不允许访问系统管理共享（如 IPC$、ADMIN$、C$）'
    host_fmt = f'[{host}]' if ':' in host else host
    netloc = f'{host_fmt}:{port}' if (port is not None and port != 445) else host_fmt
    enc_parts = [p.replace('%', '%25').replace('#', '%23').replace('?', '%3F') for p in parts]
    norm = f'smb://{netloc}/' + '/'.join(enc_parts)
    return norm, None


def _resolve_smb_host(host: str, port: int) -> str:
    ss = _subsonic_helpers()
    try:
        ip_obj = ipaddress.ip_address(host)
        if ss._is_forbidden_ip(ip_obj):
            raise SmbError('SMB 主机不允许指向本机回环或链路本地地址')
        return host
    except ValueError:
        pass
    try:
        addrs = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        addrs = []
    if not addrs:
        raise SmbError(f'找不到主机「{host}」，请改填它的 IP 地址，例如 smb://192.168.1.10/music')
    for entry in addrs:
        ip_s = entry[4][0].split('%', 1)[0]
        if ss._is_forbidden_ip(ipaddress.ip_address(ip_s)):
            raise SmbError('SMB 主机不允许指向本机回环或链路本地地址')
    v4 = [entry[4][0].split('%', 1)[0] for entry in addrs if entry[0] == socket.AF_INET]
    return v4[0] if v4 else addrs[0][4][0].split('%', 1)[0]


def _is_forbidden_share(share: str) -> bool:
    up = str(share or '').strip().upper()
    return up in _FORBIDDEN_SHARES or bool(_DRIVE_SHARE_RE.fullmatch(up))


def _is_safe_entry_name(nm: str) -> bool:
    if not nm or nm in ('.', '..') or nm.startswith('.'):
        return False
    if '/' in nm or '\\' in nm:
        return False
    return not any(ord(c) < 0x20 or ord(c) == 0x7f for c in nm)


def _parse_smb_target(raw_url: str, resolve_dns: bool = True) -> tuple[str, int, str, str]:
    norm, err = validate_smb_url(raw_url, resolve_dns=False)
    if err or not norm:
        raise SmbError(err or 'SMB 共享地址无效')
    body = norm[len('smb://'):]
    netloc, _, path_part = body.partition('/')
    host, port_opt, h_err = _split_host_port(netloc)
    if h_err or not host:
        raise SmbError(h_err or 'SMB 共享地址无效')
    port = port_opt or 445
    if resolve_dns:
        host = _resolve_smb_host(host, port)
    parts = [urllib.parse.unquote(p) for p in path_part.split('/') if p]
    if not parts:
        raise SmbError('SMB 地址缺少共享名')
    share = parts[0]
    if _is_forbidden_share(share):
        raise SmbError('不允许访问系统管理共享（如 IPC$、ADMIN$、C$）')
    subpath = '/'.join(parts[1:])
    return host, port, share, subpath


def _smb_path(host: str, share: str, rel: str = '') -> str:
    if rel:
        segs = [s for s in str(rel).replace('\\', '/').split('/') if s]
        for s in segs:
            if s in ('.', '..') or any(ord(c) < 0x20 or ord(c) == 0x7f for c in s):
                raise SmbError('SMB 路径包含非法目录段')
        rel_win = '\\'.join(segs)
    else:
        rel_win = ''
    return f'\\\\{host}\\{share}\\{rel_win}' if rel_win else f'\\\\{host}\\{share}'


def _cfg_sig(sub: dict) -> str:
    creds = ('smb', sub.get('url'), sub.get('username'), sub.get('subsonic_password'))
    return hashlib.sha256(repr(creds).encode('utf-8')).hexdigest()


def _smb_kwargs(sub: dict, port: int, timeout: float, *, conn_cache: dict | None = None) -> dict:
    user = str(sub.get('username') or '').strip()
    kw: dict = {
        'port': port,
        'connection_timeout': max(2.0, min(15.0, float(timeout or 6.0))),
        # Samba and Windows drop an account that does not sign on SMB 3.1.1 (STATUS_ACCESS_DENIED at the share).
        # A guest has no session key, so it cannot sign.
        'require_signing': bool(user),
        'username': user or 'Guest',
        'password': str(sub.get('subsonic_password') or '') if user else '',
    }
    if conn_cache is not None:
        kw['connection_cache'] = conn_cache
    return kw


def _sign_in(smbclient_mod, sub: dict, target: tuple, timeout: float, cache: dict) -> dict:
    """Connect, sign in and open the share; smbclient finds all three in `cache` afterwards."""
    host, port, share, _root = target
    kw = _smb_kwargs(sub, port, timeout, conn_cache=cache)
    register = getattr(smbclient_mod, 'register_session', None)
    if register is None:
        return kw
    session = register(host, username=kw['username'], password=kw['password'], port=port,
                       connection_timeout=kw['connection_timeout'], connection_cache=cache,
                       require_signing=kw['require_signing'])
    if getattr(session, 'signing_key', None) is None:
        # A guest session cannot double-check the negotiation (it has no key) and smbclient insists on it.
        share_path = _smb_path(host, share)
        share_low = share_path.lower()
        tct = getattr(session, 'tree_connect_table', None)
        already = False
        if isinstance(tct, dict):
            with contextlib.suppress(RuntimeError):
                already = any(str(getattr(t, 'share_name', '') or '').lower() == share_low for t in list(tct.values()))
        if not already:
            from smbprotocol.tree import TreeConnect  # type: ignore
            TreeConnect(session, share_path).connect(require_secure_negotiate=False)
    return kw


def _nt_status(exc: BaseException) -> int:
    for name in ('ntstatus', 'status'):
        val = getattr(exc, name, None)
        if isinstance(val, int) and not isinstance(val, bool):
            return val
    return 0


# USER_SESSION_DELETED, NETWORK_NAME_DELETED, NETWORK_SESSION_EXPIRED, FILE_CLOSED, INVALID_HANDLE, CONNECTION_*
_LOST_STATUS = frozenset({0xC0000203, 0xC00000C9, 0xC000035C, 0xC0000128, 0xC0000008, 0xC000020C, 0xC000020D, 0xC0000241})


def _is_lost_connection(exc: BaseException) -> bool:
    st = _nt_status(exc)
    if st:
        return st in _LOST_STATUS
    if type(exc).__name__ in ('SMBConnectionClosed', 'TimeoutError', 'ConnectionResetError', 'BrokenPipeError', 'ConnectionAbortedError'):
        return True
    text = str(exc)
    return 'Connection timeout' in text or 'socket was closed' in text or 'Bad file descriptor' in text


def _is_credit_shortage(exc: BaseException) -> bool:
    return 'credits are available' in str(exc).lower()


def _with_share(sub: dict, timeout: float, fn, *, hold: bool = False, channel: str = 'meta'):
    """Run fn(smbclient, kwargs, target) on the channel's connection; a connection that died is replaced once."""
    smb = _import_smbclient()
    for last in (False, True):
        pool = _acquire_pool(sub, smb, channel=channel)
        keep_held = False
        broken = False
        try:
            with pool.lock:
                if pool.target is None:
                    pool.target = _parse_smb_target(str(sub.get('url') or ''), resolve_dns=True)
                kw = _sign_in(smb, sub, pool.target, timeout, pool.cache)
            res = fn(smb, kw, pool.target)
            pool.at = time.monotonic()
            if hold:
                keep_held = True
                return res, pool
            return res
        except Exception as exc:
            if _is_credit_shortage(exc) and not last:
                _release_pool(pool, broken=False)
                pool = None
                time.sleep(0.08)
                continue
            lost = _is_lost_connection(exc)
            is_file_lvl = isinstance(exc, (FileNotFoundError, IsADirectoryError, PermissionError))
            nt_st = _nt_status(exc)
            broken = bool(lost or (not nt_st and not is_file_lvl and not _is_credit_shortage(exc) and not isinstance(exc, SmbError)))
            if lost and not last:
                _release_pool(pool, broken=True)
                pool = None
                continue
            raise
        finally:
            if pool is not None and not keep_held:
                _release_pool(pool, broken=broken)
    raise SmbError('SMB 连接已断开')


def _friendly_error(exc: BaseException, sub: dict) -> str:
    """What went wrong, in words that say what to change."""
    if isinstance(exc, SmbError):
        return str(exc)
    user = str(sub.get('username') or '').strip()
    share = sub_path = host = ''
    with contextlib.suppress(Exception):
        host, _port, share, sub_path = _parse_smb_target(str(sub.get('url') or ''), resolve_dns=False)
    st = _nt_status(exc)
    text = str(exc)
    if st in (0xC000006D, 0xC000006A, 0xC0000064, 0xC0000072, 0xC000006E, 0xC000015B) and not user:
        return '服务器不允许免密码访问，请填写账号和密码'
    if st in (0xC000006D, 0xC000006A, 0xC0000064):
        return '用户名或密码不对，请重新填写'
    if st == 0xC0000072:
        return f'账号「{user}」在服务器上已被停用'
    if st == 0xC0000234:
        return '密码输错次数太多，账号被服务器暂时锁定，请过一会儿再试'
    if st in (0xC0000071, 0xC0000224):
        return '这个账号的密码已过期，请先在服务器上修改密码'
    if st in (0xC000006E, 0xC000015B):
        return f'服务器不允许账号「{user}」从网络登录，请换一个账号'
    if st == 0xC00000CC:
        return f'服务器上没有名为「{share}」的共享文件夹，请核对共享名'
    if st in (0xC0000034, 0xC000003A, 0xC0000225):
        return f'共享「{share}」里找不到文件夹「{sub_path}」' if sub_path else '文件或文件夹不存在，可能已被移动或改名'
    if st == 0xC0000103:
        return '这个地址指向一个文件，请填写文件夹'
    if st == 0xC0000022:
        return f'账号「{user}」没有权限打开共享「{share}」' if user else f'共享「{share}」不能免密码访问，请填写账号和密码'
    if 'authenticated as a guest' in text:
        return f'服务器上没有账号「{user}」，请核对用户名；如果共享允许免密码访问，把账号和密码都清空即可'
    if 'Failed to connect' in text or isinstance(exc, (ConnectionError, TimeoutError)):
        low = text.lower()
        if 'refused' in low:
            return f'服务器 {host} 没有开启 SMB 共享（445 端口连不上），请在 NAS 上打开 SMB 文件服务'
        return f'连不上服务器 {host}，请检查地址是否正确、服务器是否开机、设备是否在同一个网络'
    if _is_lost_connection(exc):
        return '服务器中断了连接。如果它只支持旧版 SMB1，请在 NAS 上开启 SMB2 或 SMB3'
    return 'SMB 出错：' + (_subsonic_helpers()._redact_err_text(exc) or type(exc).__name__)


# ---------------------------------------------------------------- file list

def set_index_dir(path: str | os.PathLike | None) -> None:
    """Where the music service keeps the last file list. Unset (tests, other users of this module): memory only."""
    global _INDEX_DIR
    _INDEX_DIR = Path(path) if path else None


def _scandir_list(smbclient_mod, path: str, kw: dict, *, cancelled=None, max_entries: int = 10000) -> list:
    it = smbclient_mod.scandir(path, **kw)
    if hasattr(it, '__enter__'):
        with it as entries:
            out = []
            for ent in entries:
                if cancelled is not None and cancelled():
                    break
                out.append(ent)
                if len(out) >= max_entries:
                    break
            return out
    try:
        out = []
        for ent in it:
            if cancelled is not None and cancelled():
                break
            out.append(ent)
            if len(out) >= max_entries:
                break
        return out
    finally:
        if hasattr(it, 'close'):
            with contextlib.suppress(Exception):
                it.close()


def _short_id(prefix: str, text: str) -> str:
    return f'{prefix}_{hashlib.sha1(text.encode("utf-8", "surrogatepass")).hexdigest()[:16]}'


def _nat_key(name: str) -> list:
    """1, 2, 10 in that order; Chinese names by pinyin (GB18030 lists the common characters that way)."""
    out = []
    for n, part in enumerate(re.split(r'(\d+)', name.lower())):
        if n % 2:
            out.append((0, int(part), b''))
        elif part:
            out.append((1, 0, part.encode('gb18030', 'replace')))
    return out


_NUMBERED_RE = re.compile(r'^\d{1,3}[\s._、-]')
_DISC_RE = re.compile(r'^(?:cd|disc|disk|碟|光盘)\s*[-_.]?\s*\d{1,2}(?=$|[\s._\-/()\[\]]|[^\x00-\x7f])', re.I)
_CJK_RE = re.compile(r'[㐀-鿿぀-ヿ가-힯]')


def _split_name(fname: str, numbered: bool) -> tuple[str, list[str]]:
    """File name without its track number, and its parts around ` - `."""
    stem = os.path.splitext(fname)[0].strip()
    if numbered or re.match(r'^(?:\d{1,2}[-.])?0\d', stem):
        stem = re.sub(r'^(?:\d{1,2}[-.](?=\d))?\d{1,3}(?:[\s._、-]+(?=\S)|(?=[^\d\s]))', '', stem, count=1).strip() or stem
    parts = [p.strip() for p in re.split(r'\s+[-–—]\s+', stem) if p.strip()]
    if len(parts) < 2 and stem.count('-') == 1:
        pair = [p.strip() for p in stem.split('-')]
        if any(_CJK_RE.search(p) for p in pair) and all(_CJK_RE.search(p) or len(re.findall(r'[A-Za-z]', p)) > 2 for p in pair):
            parts = pair
    return stem, parts


def _naming_of(files: list[str]) -> tuple[bool, bool]:
    """(numbered, title first) of one folder, seen from all its names together: `7 Years` alone is a title, and
    `晴天 - 周杰伦`, `稻香 - 周杰伦` have the artist last although `歌手 - 歌名` is what most programs write."""
    marked = sum(1 for f in files if _NUMBERED_RE.match(f))
    numbered = marked >= 2 and marked >= len(files) * 0.6
    pairs = [p for _, p in (_split_name(f, numbered) for f in files) if len(p) == 2]
    first, second = len({p[0].lower() for p in pairs}), len({p[1].lower() for p in pairs})
    return numbered, len(pairs) >= 2 and (second == 1 < first or (len(pairs) >= 10 and second < first * 0.7))


def _parse_filename(fname: str, folder_name: str, parent_name: str = '', numbered: bool = False, title_first: bool = False) -> tuple[str, str, str]:
    """Title, artist and album from `NN Artist - Title.ext`, with the folders (artist/album/file) filling the gaps."""
    stem, parts = _split_name(fname, numbered)
    artist, title = '', stem or '未知歌曲'
    if len(parts) == 2 and title_first:
        title, artist = parts
    elif len(parts) >= 2:
        artist = parts[0]
        rest = parts[2:] if len(parts) > 2 and parts[1].lower() == folder_name.lower() else parts[1:]
        title = ' - '.join(rest)
    return title, artist or parent_name or folder_name or '未知歌手', folder_name or '根目录'


def _pick_cover(pictures: list[str]) -> str:
    best = (9, [], '')
    for nm in pictures:
        stem = os.path.splitext(nm.lower())[0]
        if 'small' in stem or 'thumb' in stem:
            rank = 5
        elif stem in _COVER_STEMS:
            rank = _COVER_STEMS.index(stem) / 10
        elif stem.startswith(_COVER_STEMS):
            rank = 1
        elif len(pictures) <= 3:
            rank = 2                # one odd picture beside the songs is nearly always the cover
        else:
            continue
        best = min(best, (rank, _nat_key(nm), nm))
    return best[2]


def _add_folder(idx: _Index, root: str, share: str, rel_dir: str, mtime: int, picture: str, files: list) -> None:
    """Add one folder. files: [(file name, size, name of its .lrc or '', seconds or 0)], already in play order."""
    below = rel_dir[len(root):].strip('/') if root and rel_dir.startswith(root) else rel_dir
    parts = [p for p in below.split('/') if p]
    label = parts[-1] if parts else (os.path.basename(root) or share)
    named = parts[:-1] if len(parts) > 1 and _DISC_RE.match(parts[-1]) else parts
    album = named[-1] if named else label
    parent = named[-2] if len(named) > 1 else ''
    f = _Folder()
    f.fid, f.rel, f.mtime, f.tracks, f.picture = _short_id('smbd', rel_dir or '/'), below or '/', mtime, [], picture
    f.name = f'{album} · {label}' if album != label else label
    f.cover = ''
    if picture:
        f.cover = _short_id('smbc', picture)
        idx.covers[f.cover] = picture
    naming = _naming_of([nm for nm, *_ in files])
    by_name = not parts              # songs lying in the top folder: its name says nothing about the artist
    for nm, size, lrc, secs in files:
        t = _Track()
        t.rel = f'{rel_dir}/{nm}' if rel_dir else nm
        t.tid = _short_id('smb', t.rel)
        t.size, t.duration, t.cover = size, secs, f.cover
        t.lrc = (f'{rel_dir}/{lrc}' if rel_dir else lrc) if lrc else ''
        t.title, t.artist, t.album = _parse_filename(nm, '' if by_name else album, parent, *naming)
        if by_name:
            t.album = label
        f.tracks.append(t)
        idx.tracks.append(t)
        idx.by_id[t.tid] = t
    if f.tracks:
        idx.folders[f.fid] = f


def _unique_folder_names(idx: _Index) -> None:
    """ArtistA/Live and ArtistB/Live -> 「ArtistA · Live」 and 「ArtistB · Live」."""
    count: dict[str, int] = {}
    for f in idx.folders.values():
        count[f.name] = count.get(f.name, 0) + 1
    for f in idx.folders.values():
        if count[f.name] > 1 and '/' in f.rel:
            rel_dir = os.path.dirname(f.rel)
            parent = os.path.basename(rel_dir)
            if parent and f.name.startswith(f'{parent} · '):
                gp = os.path.basename(os.path.dirname(rel_dir))
                if gp:
                    parent = gp
            if parent:
                f.name = f'{parent} · {f.name}'


def _entry_seconds(info) -> int:
    val = getattr(info, 'last_write_time', None)
    with contextlib.suppress(Exception):
        return int(val.timestamp())
    return 0


def _read_dir(sub: dict, rel_dir: str, timeout: float, *, cancelled=None) -> tuple[list, list, list, dict]:
    """(sub-folders [(name, file id, mtime)], songs [(name, size)], pictures, {stem: .lrc name})"""
    entries = _with_share(sub, timeout, lambda smb, kw, tgt: _scandir_list(smb, _smb_path(tgt[0], tgt[2], rel_dir), kw, cancelled=cancelled))
    dirs, songs, pictures, lrcs = [], [], [], {}
    for ent in entries:
        if cancelled is not None and cancelled():
            break
        nm = ent.name
        if not _is_safe_entry_name(nm):
            continue
        info = getattr(ent, 'smb_info', None)
        if int(getattr(info, 'file_attributes', 0) or 0) & _FILE_ATTRIBUTE_REPARSE_POINT:
            continue
        try:
            is_dir = ent.is_dir(follow_symlinks=False)
        except Exception:
            is_dir = False
        if is_dir:
            if nm.lower() not in _SKIP_DIRS_LOWER:
                dirs.append((nm, int(getattr(info, 'file_id', 0) or 0), _entry_seconds(info)))
            continue
        stem, ext = os.path.splitext(nm)
        ext = ext.lower()
        if ext == '.lrc':
            lrcs[unicodedata.normalize('NFC', stem).lower()] = nm
        elif ext in _PICTURE_EXTS:
            pictures.append(nm)
        elif ext in _AUDIO_EXTS:
            size = getattr(info, 'end_of_file', None)
            if size is None:
                try:
                    size = ent.stat(follow_symlinks=False).st_size
                except Exception:
                    size = 1
            if int(size or 0) > 0:
                songs.append((nm, int(size)))
    dirs.sort(key=lambda d: _nat_key(d[0]))
    songs.sort(key=lambda s: _nat_key(s[0]))
    return dirs, songs, pictures, lrcs


def _scan(lib: _Lib, sub: dict, timeout: float) -> None:
    started = time.monotonic()
    old = lib.idx
    known = {t.rel: (t.size, t.duration) for t in old.tracks if t.duration} if old else {}
    show_growth = old is None or old.partial
    idx = _Index()
    try:
        _host, _port, share, root = _parse_smb_target(str(sub.get('url') or ''), resolve_dns=False)
        root_fid = 0
        with contextlib.suppress(Exception):
            def _root_fid_fn(smb, kw, tgt):
                st_fn = getattr(smb, 'stat', None)
                if not callable(st_fn):
                    return 0
                try:
                    st = st_fn(_smb_path(tgt[0], tgt[2], root), **kw)
                    return int(getattr(getattr(st, 'smb_info', None), 'file_id', 0) or 0)
                except Exception:
                    return 0
            root_fid = _with_share(sub, timeout, _root_fid_fn) or 0
        todo = [(root, 0, 0, '', frozenset({root_fid}) if root_fid else frozenset())]
        shown = started
        while todo and not lib.stop:
            rel_dir, depth, mtime, outer_picture, above = todo.pop()
            try:
                dirs, songs, pictures, lrcs = _read_dir(sub, rel_dir, timeout, cancelled=lambda: lib.stop)
            except Exception as exc:
                if lib.stop or depth == 0 or not _nt_status(exc) or _is_lost_connection(exc):
                    raise
                idx.skipped += 1
                continue
            if lib.stop:
                return
            own = _pick_cover(pictures)
            picture = (f'{rel_dir}/{own}' if rel_dir else own) if own else ''
            if not picture and _DISC_RE.match(os.path.basename(rel_dir)):
                picture = outer_picture          # 专辑/CD1 uses the cover of 专辑
            if songs:
                room = _MAX_TRACKS - len(idx.tracks)
                files = []
                for nm, size in songs[:room]:
                    rel = f'{rel_dir}/{nm}' if rel_dir else nm
                    was = known.get(rel)
                    lrc_key = unicodedata.normalize('NFC', os.path.splitext(nm)[0]).lower()
                    files.append((nm, size, lrcs.get(lrc_key, ''), was[1] if was and was[0] == size else 0))
                _add_folder(idx, root, share, rel_dir, mtime, picture, files)
                lib.found = len(idx.tracks)
                if len(songs) >= room:
                    idx.cut = len(songs) > room or bool(todo or dirs)
                    break
            if time.monotonic() - started > _SCAN_LIMIT_S:
                idx.cut = bool(todo or dirs)
                break
            if depth < _MAX_DEPTH:
                for nm, fid, when in reversed(dirs):
                    if not fid or fid not in above:       # a folder that contains itself (server-side link)
                        todo.append((f'{rel_dir}/{nm}' if rel_dir else nm, depth + 1, when, picture, above | {fid} if fid else above))
            if show_growth and idx.tracks and time.monotonic() - shown >= _PUBLISH_S:
                shown = time.monotonic()
                lib.idx = idx.snapshot()
            if _ACTIVE_STREAMS > 0 or _PLAYBACK_BUSY:
                time.sleep(0.05 if show_growth else 0.15)
        if lib.stop:
            return
        _unique_folder_names(idx)
        idx.partial = False
        idx.at = time.monotonic()
        with lib.lock:
            cur_old = lib.idx
            if cur_old is not None:
                cur_known = {t.rel: (t.size, t.duration) for t in cur_old.tracks if t.duration}
                for t in idx.tracks:
                    if not t.duration:
                        hit_k = cur_known.get(t.rel)
                        if hit_k and hit_k[0] == t.size:
                            t.duration = hit_k[1]
            lib.idx = idx
            lib.err = None
        _cancel_lib_timer(lib)
        _save_disk(lib, sub)
        log.info('SMB: %d songs in %d folders, %.1f s%s%s', len(idx.tracks), len(idx.folders), idx.at - started,
                 f', {idx.skipped} folders not readable' if idx.skipped else '', ', list cut' if idx.cut else '')
    except Exception as exc:
        lib.err = exc if isinstance(exc, SmbError) else SmbError(_friendly_error(exc, sub))
        lib.err_at = time.monotonic()
        if show_growth and idx.tracks and not lib.stop:
            lib.idx = idx.snapshot()
        log.warning('SMB scan stopped: %s', lib.err)
    finally:
        with lib.lock:
            lib.scan = None
        lib.done.set()


def _lib_for(sub: dict) -> _Lib:
    sig = _cfg_sig(sub)
    evicted: list[_Lib] = []
    with _LIB_LOCK:
        lib = _LIBS.get(sig)
        if lib is None:
            for other in _LIBS.values():
                other.stop = True
                evicted.append(other)
            _LIBS.clear()
            lib = _LIBS[sig] = _Lib(sig)
    for other in evicted:
        _cancel_lib_timer(other)
    return lib


def _library(sub: dict, *, wait: float = 0.0, refresh: str = 'stale', timeout: float = 6.0) -> _Lib:
    """The file list. refresh: 'now' = look again and wait for it, 'stale' = look again in the background when the
    list is old, 'never' = take what there is (a song is about to play). Only the very first call has to wait."""
    lib = _lib_for(sub)
    with lib.lock:
        if lib.idx is None and not lib.disk_tried:
            lib.disk_tried = True
            lib.idx = _load_disk(sub)
        now = time.monotonic()
        idx = lib.idx
        if refresh == 'now' or idx is None or idx.partial:
            want = refresh == 'now' or now - lib.err_at > _SCAN_RETRY_S
        else:
            want = refresh == 'stale' and now - idx.at > _INDEX_TTL and now - lib.err_at > _SCAN_RETRY_S
        if want and lib.scan is None:
            lib.done.clear()
            lib.found = 0
            lib.scan = threading.Thread(target=_scan, args=(lib, dict(sub), timeout), daemon=True, name='smb-scan')
            lib.scan.start()
    if wait > 0 and (refresh == 'now' or idx is None):
        while not lib.done.wait(0.1):
            waited = time.monotonic() - now
            if waited >= wait or (waited >= 1.5 and lib.idx is not None):      # a large share: go on with what is known, the rest follows
                break
    if lib.idx is None and lib.err is not None:
        raise lib.err
    return lib


def start_scan(sub: dict) -> None:
    """The share was just switched on: have the list ready by the time someone opens it."""
    with contextlib.suppress(Exception):
        _library(sub)


def scan_state(sub: dict) -> dict:
    """For the library page: is the list still growing, and is anything missing from it?"""
    with _LIB_LOCK:
        lib = _LIBS.get(_cfg_sig(sub))
    if lib is None:
        return {}
    idx = lib.idx
    if lib.scan is not None:
        first = idx is None or idx.partial
        return {'scanning': True, 'found': lib.found, 'note': f'正在读取共享文件夹，已找到 {lib.found} 首…' if first else '正在检查有没有新歌…'}
    if idx is not None and idx.cut:
        return {'scanning': False, 'found': len(idx.tracks), 'note': f'歌曲太多，只列出前 {len(idx.tracks)} 首；可以在地址后面加上子文件夹来缩小范围'}
    if idx is not None and idx.skipped:
        return {'scanning': False, 'found': len(idx.tracks), 'note': f'有 {idx.skipped} 个文件夹没有权限打开，已跳过'}
    return {'scanning': False, 'found': len(idx.tracks) if idx is not None else 0, 'note': ''}


def _disk_key(sub: dict) -> str:
    return hashlib.sha256(repr(('smb', sub.get('url'), sub.get('username'))).encode('utf-8')).hexdigest()[:32]


def _save_disk(lib: _Lib, sub: dict) -> None:
    """One JSON line per folder, so the writer never holds the interpreter for long while music is playing."""
    with _DISK_LOCK:
        idx, base = lib.idx, _INDEX_DIR
        if base is None or idx is None or idx.partial or lib.stop:
            return
        tmp = base / f'.smb-index.{os.getpid()}.{threading.get_ident()}.tmp'
        try:
            base.mkdir(parents=True, mode=0o700, exist_ok=True)
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, 'O_NOFOLLOW', 0), 0o600)
            with os.fdopen(fd, 'w', encoding='utf-8', errors='surrogatepass') as out:
                age = time.monotonic() - idx.at
                out.write(json.dumps({'v': 1, 'key': _disk_key(sub), 'at': int(time.time() - age), 'cut': idx.cut, 'skipped': idx.skipped}) + '\n')
                for f in idx.folders.values():
                    rel_dir = os.path.dirname(f.tracks[0].rel)
                    out.write(json.dumps([rel_dir, f.mtime, f.picture, [
                        [os.path.basename(t.rel), t.size, os.path.basename(t.lrc), t.duration] for t in f.tracks
                    ]], ensure_ascii=False, separators=(',', ':')) + '\n')
            with _LIB_LOCK:
                is_active_lib = not lib.stop and (_LIBS.get(lib.sig) is lib)
            if not is_active_lib:
                with contextlib.suppress(OSError):
                    os.unlink(tmp)
                return
            os.replace(tmp, base / 'smb-index.jsonl')
            with lib.lock:
                lib.new_durations = 0
        except Exception as exc:
            log.warning('SMB list not saved: %s', exc)
            with contextlib.suppress(OSError):
                os.unlink(tmp)


def _load_disk(sub: dict) -> _Index | None:
    base = _INDEX_DIR
    if base is None:
        return None
    try:
        _host, _port, share, root = _parse_smb_target(str(sub.get('url') or ''), resolve_dns=False)
        with open(base / 'smb-index.jsonl', encoding='utf-8', errors='surrogatepass') as src:
            head = json.loads(src.readline() or '{}')
            if head.get('v') != 1 or head.get('key') != _disk_key(sub):
                return None
            idx = _Index()
            for line in src:
                room = _MAX_TRACKS - len(idx.tracks)
                if room <= 0:
                    break
                rel_dir, mtime, picture, files = json.loads(line)
                _add_folder(idx, root, share, str(rel_dir), int(mtime), str(picture),
                            [(str(n), int(sz), str(lr), int(sec)) for n, sz, lr, sec in files[:room]])
        _unique_folder_names(idx)
        idx.partial, idx.cut, idx.skipped = False, bool(head.get('cut')), int(head.get('skipped') or 0)
        age = time.time() - float(head.get('at') or 0)
        idx.at = time.monotonic() - (age if 0 <= age < 1e8 else _INDEX_TTL + 1)
        return idx
    except FileNotFoundError:
        return None
    except Exception as exc:
        log.warning('SMB list on disk not usable: %s', exc)
        return None


def _public_track(t: _Track, server_name: str) -> dict:
    ext = os.path.splitext(t.rel)[1].lower()
    fmt = ext.lstrip('.').upper()
    cid = t.cover or (f'smbe_{t.tid[4:]}' if ext in _TAGGED_COVER_EXTS else '')
    base = f'/api/music/subsonic/cover/{cid}' if cid else ''
    return {
        'mid': f'smb:{t.tid}',
        'subsonic_id': t.tid,
        'media_mid': '',
        'title': t.title,
        'artist': t.artist,
        'album': t.album,
        'cover': f'{base}?size=500&source=smb' if base else '',
        'thumb': f'{base}?size=240&source=smb' if base else '',
        'duration': t.duration,
        'vip': False,
        'source': server_name or 'SMB共享',
        'quality': f'无损 {fmt}' if ext in _LOSSLESS_EXTS else (fmt or 'SMB'),
        'url': None,
        'is_local': False,
        'is_live': False,
        'is_subsonic': True,
        'nas_source': 'smb',
    }


def _server_name(sub: dict) -> str:
    return str(sub.get('name') or 'SMB共享').strip() or 'SMB共享'


# ---------------------------------------------------------------- what the music service calls

def ping(sub: dict, timeout: float = 6.0) -> dict[str, object]:
    smbclient = None
    tmp_cache: dict = {}
    try:
        smbclient = _import_smbclient()
        target = _parse_smb_target(str(sub.get('url') or ''), resolve_dns=True)
        kw = _sign_in(smbclient, sub, target, timeout, tmp_cache)
        root_p = _smb_path(target[0], target[2], target[3])
        st = smbclient.stat(root_p, **kw)
        if not stat.S_ISDIR(st.st_mode):
            return {'ok': False, 'error': '这个地址指向一个文件，请填写文件夹'}
        dirs = songs = 0
        for ent in _scandir_list(smbclient, root_p, kw, max_entries=500):
            if not _is_safe_entry_name(ent.name) or ent.name.lower() in _SKIP_DIRS_LOWER:
                continue
            info = getattr(ent, 'smb_info', None)
            if int(getattr(info, 'file_attributes', 0) or 0) & _FILE_ATTRIBUTE_REPARSE_POINT:
                continue
            if ent.is_dir(follow_symlinks=False):
                dirs += 1
            elif os.path.splitext(ent.name)[1].lower() in _AUDIO_EXTS:
                songs += 1
        what = '、'.join(x for x in (f'{dirs} 个文件夹' if dirs else '', f'{songs} 首歌' if songs else '') if x)
        return {
            'ok': True,
            'server_type': 'SMB 共享',
            'server_version': f'已连通 · {what or "这里没有文件夹和歌曲，请确认地址"}',
            'detail': f'看到 {what}' if what else '这里没有文件夹和歌曲，请确认地址',
            'api_version': 'SMB2/3',
            'open_subsonic': False,
        }
    except Exception as e:
        return {'ok': False, 'error': _friendly_error(e, sub)}
    finally:
        _close_conn_cache(smbclient, tmp_cache)


def get_playlists(sub: dict, timeout: float = 6.0, force: bool = False) -> tuple[list[dict], str | None]:
    """Both parts can be filled: the last known list plus why the server cannot be reached now."""
    name = _server_name(sub)
    try:
        lib = _library(sub, wait=min(4.0, timeout), refresh='now' if force else 'stale', timeout=timeout)
    except Exception as e:
        return [], _friendly_error(e, sub)
    idx = lib.idx or _Index()
    folders = sorted(idx.folders.values(), key=lambda f: _nat_key(f.name))
    out = [
        {'id': 'smb:random', 'name': f'{name} · 随机漫游', 'count': len(idx.tracks), 'cover': '', 'is_subsonic': True, 'nas_source': 'smb', 'kind': 'random'},
        {'id': 'smb:albums', 'name': f'{name} · 文件夹列表', 'count': len(folders), 'cover': '', 'is_subsonic': True, 'nas_source': 'smb', 'kind': 'albums'},
    ]
    for f in folders:
        out.append({
            'id': f'smb:pl:{f.fid}',
            'name': f.name,
            'count': len(f.tracks),
            'cover': f'/api/music/subsonic/cover/{f.cover}?size=500&source=smb' if f.cover else '',
            'is_subsonic': True,
            'nas_source': 'smb',
            'kind': 'playlist',
        })
    return out, (str(lib.err) if lib.err is not None and lib.scan is None else None)


def get_albums(sub: dict, album_type: str = 'newest', size: int = 40, offset: int = 0, timeout: float = 6.0) -> tuple[list[dict], str | None]:
    try:
        lib = _library(sub, wait=min(4.0, timeout), timeout=timeout)
        idx = lib.idx or _Index()
    except Exception as e:
        return [], _friendly_error(e, sub)
    if album_type == 'random':
        folders = list(idx.folders.values())
        random.shuffle(folders)
    elif album_type == 'newest':
        folders = sorted(idx.folders.values(), key=lambda f: (-f.mtime, _nat_key(f.name)))
    elif album_type == 'alphabeticalByArtist':
        folders = sorted(idx.folders.values(), key=lambda f: (_nat_key(f.tracks[0].artist), _nat_key(f.name)))
    else:
        folders = sorted(idx.folders.values(), key=lambda f: _nat_key(f.name))
    off = max(0, int(offset or 0))
    sz = max(1, min(100, int(size or 40)))
    return [{
        'id': f.fid,
        'pl_id': f'smb:album:{f.fid}',
        'name': f.name,
        'artist': f.tracks[0].artist,
        'song_count': len(f.tracks),
        'year': None,
        'cover': f"/api/music/subsonic/cover/{f.cover}?size=240&source=smb" if f.cover else _public_track(f.tracks[0], '')['thumb'],
        'nas_source': 'smb',
    } for f in folders[off:off + sz]], (str(lib.err) if lib.err is not None and lib.scan is None else None)


def get_playlist_tracks_checked(sub: dict, pl_id: str, timeout: float = 6.0) -> tuple[list[dict], str | None]:
    pid = str(pl_id or '').strip()
    for pref in ('smb:', 'subsonic:'):
        if pid.startswith(pref):
            pid = pid[len(pref):]
            break
    if pid == 'starred':
        return [], None
    try:
        lib = _library(sub, wait=min(6.0, timeout), timeout=timeout)
    except Exception as e:
        return [], _friendly_error(e, sub)
    idx, name = lib.idx or _Index(), _server_name(sub)
    if pid in ('newest', 'recent'):
        recent_folders = sorted(idx.folders.values(), key=lambda f: (-f.mtime, _nat_key(f.name)))
        out = []
        for fld in recent_folders:
            for trk in fld.tracks:
                out.append(_public_track(trk, name))
                if len(out) >= 300:
                    return out, None
        return out, None
    if pid == 'random':
        return [_public_track(t, name) for t in random.sample(idx.tracks, min(100, len(idx.tracks)))], None
    kind, _, fid = pid.partition(':')
    if kind in ('pl', 'album') and fid:
        f = idx.folders.get(fid)
        return ([_public_track(t, name) for t in f.tracks], None) if f else ([], '这个文件夹已经不在了，请刷新曲库')
    return [], '未知歌单 ID'


_NORM_RE = re.compile(r"[\s\-_·・.,，。!！?？'\"“”‘’()（）\[\]【】《》<>&/+、:：~～]+")


def _norm(text: str) -> str:
    s = unicodedata.normalize('NFKC', text).lower()
    ss = _subsonic_helpers()
    if hasattr(ss, 'to_simplified_query'):
        s = ss.to_simplified_query(s)
    return _NORM_RE.sub('', s)


def _search(idx: _Index, query: str) -> list[_Track]:
    """Title first, then artist, then folder; several words (周杰伦 晴天, 周杰伦的晴天) must all be found."""
    if idx.words is None or len(idx.words) != len(idx.tracks):
        paths: dict[str, str] = {}
        words = []
        for t in idx.tracks:
            rel_dir = os.path.dirname(t.rel)
            if rel_dir not in paths:
                paths[rel_dir] = _norm(rel_dir)
            words.append((_norm(t.title), _norm(t.artist), _norm(t.album), paths[rel_dir]))
        idx.words = words
    whole = _norm(query)
    if not whole:
        return []

    def run(need: list[str]) -> list[_Track]:
        hits = []
        for n, (title, artist, album, path) in enumerate(idx.words):
            if title == whole:
                rank = 0
            elif title.startswith(whole):
                rank = 1
            elif whole in title:
                rank = 2
            elif whole in artist:
                rank = 3
            elif whole in album:
                rank = 4
            elif all(w in title or w in artist for w in need):
                rank = 5
            elif all(w in title or w in artist or w in album or w in path for w in need):
                rank = 6
            else:
                continue
            hits.append((rank, n))
        hits.sort()
        return [idx.tracks[n] for _, n in hits]

    found = run([w for w in (_norm(p) for p in re.split(r'[\s,，、/&+·]+', query)) if w] or [whole])
    if not found and '的' in query:
        need = [w for w in (_norm(p) for p in re.split(r'[\s,，、/&+·的]+', query)) if w]
        found = run(need) if need else []
    return found


def search_songs_checked(sub: dict, query: str, limit: int = 30, offset: int = 0, timeout: float = 6.0) -> tuple[list[dict], str | None]:
    if not str(query or '').strip():
        return [], None
    try:
        lib = _library(sub, wait=min(6.0, timeout), timeout=timeout)
    except Exception as e:
        return [], _friendly_error(e, sub)
    if lib.err is not None and (lib.scan is None or lib.idx is None or lib.err_at > lib.idx.at):
        return [], str(lib.err)       # the server is away: do not offer songs that cannot start
    off = max(0, int(offset or 0))
    lim = max(1, min(100, int(limit or 30)))
    name = _server_name(sub)
    return [_public_track(t, name) for t in _search(lib.idx or _Index(), str(query))[off:off + lim]], None


def _find_track(sub: dict, song_id: str, timeout: float) -> _Track:
    sid = str(song_id or '').strip()
    lib = _library(sub, wait=min(8.0, timeout), refresh='never', timeout=timeout)
    trk = lib.idx.by_id.get(sid) if lib.idx else None
    if trk is None and lib.scan is not None:          # first scan after a change of settings: it may still turn up
        deadline = time.monotonic() + min(8.0, timeout)
        while trk is None and time.monotonic() < deadline and not lib.done.wait(0.3):
            trk = lib.idx.by_id.get(sid) if lib.idx else None
        trk = trk or (lib.idx.by_id.get(sid) if lib.idx else None)
    if trk is None:
        if lib.err is not None and (lib.idx is None or lib.idx.partial):
            raise lib.err
        raise SmbSongError('这首歌已经不在共享文件夹里了，请刷新曲库')
    return trk


def _decode_text(raw: bytes) -> str:
    for enc in ('utf-8-sig', 'utf-16') if raw[:2] in (b'\xff\xfe', b'\xfe\xff') else ('utf-8-sig', 'gb18030', 'utf-16'):
        with contextlib.suppress(UnicodeError):
            return raw.decode(enc)
    return raw.decode('utf-8', 'replace')


def get_lyrics(sub: dict, song_id: str, timeout: float = 4.0) -> list[dict]:
    """The .lrc beside the song, else the lyrics inside a FLAC or MP3 file."""
    ss = _subsonic_helpers()
    try:
        trk = _find_track(sub, song_id, timeout)
        plain_lrc: list[dict] = []
        if trk.lrc:
            with contextlib.suppress(Exception):
                raw = _read_file(sub, trk.lrc, timeout, lambda f: f.read(256 * 1024))
                lines = ss.lyric_lines(_decode_text(raw))
                if lines and not lines[0].get('unsynced'):
                    return lines
                plain_lrc = lines
        ext = os.path.splitext(trk.rel)[1].lower()
        text = ''
        if ext == '.flac':
            text = _read_file(sub, trk.rel, timeout, _read_flac_lyrics)
        elif ext == '.mp3':
            text = _read_file(sub, trk.rel, timeout, _read_id3_lyrics)
        emb = ss.lyric_lines(text) if text else []
        return emb if (emb and not emb[0].get('unsynced')) else (plain_lrc or emb)
    except Exception:
        return []


def _read_file(sub: dict, rel: str, timeout: float, fn):
    def go(smb, kw, tgt):
        path = _smb_path(tgt[0], tgt[2], rel)
        try:
            f = smb.open_file(path, mode='rb', share_access='rwd', buffering=262144, **kw)
        except TypeError:
            f = smb.open_file(path, mode='rb', share_access='rwd', **kw)
        with f:
            return fn(f)
    return _with_share(sub, timeout, go)


def _seek_past_id3v2(fobj) -> bytes:
    """Skip optional ID3v2 header at byte 0 and return the next 4 bytes (or seek back if absent)."""
    head4 = fobj.read(4)
    if len(head4) < 4:
        return head4
    if head4[:3] == b'ID3':
        rest6 = fobj.read(6)
        if len(rest6) == 6 and head4[3] < 0xFF and rest6[0] < 0xFF and all(b < 0x80 for b in rest6[2:6]):
            flags = rest6[1]
            tag_sz = ((rest6[2] & 0x7F) << 21) | ((rest6[3] & 0x7F) << 14) | ((rest6[4] & 0x7F) << 7) | (rest6[5] & 0x7F)
            skip = 10 + tag_sz + (10 if (head4[3] == 4 and (flags & 0x10)) else 0)
            fobj.seek(skip, os.SEEK_SET)
            return fobj.read(4)
    return head4


def _read_flac_lyrics(fobj) -> str:
    if _seek_past_id3v2(fobj) != b'fLaC':
        return ''
    for _ in range(64):
        hdr = fobj.read(4)
        if len(hdr) < 4:
            return ''
        size = int.from_bytes(hdr[1:4], 'big')
        if hdr[0] & 0x7F == 4 and 8 <= size <= 1024 * 1024:
            block = fobj.read(size)
            if len(block) < 8:
                return ''
            vendor_len = int.from_bytes(block[:4], 'little')
            pos = 4 + vendor_len
            if pos + 4 > len(block):
                return ''
            count = int.from_bytes(block[pos:pos + 4], 'little')
            pos += 4
            plain_fb = ''
            for _n in range(min(count, 2000)):
                if pos + 4 > len(block):
                    break
                n = int.from_bytes(block[pos:pos + 4], 'little')
                if pos + 4 + n > len(block):
                    break
                key, eq, val = block[pos + 4:pos + 4 + n].partition(b'=')
                pos += 4 + n
                if eq:
                    ku = key.upper()
                    if ku in (b'SYNCEDLYRICS', b'LYRICS', b'UNSYNCEDLYRICS', b'UNSYNCED LYRICS'):
                        txt = val.decode('utf-8', 'replace')
                        if txt.strip():
                            if ku == b'SYNCEDLYRICS' or re.search(r'\[\d+:\d', txt):
                                return txt
                            if not plain_fb:
                                plain_fb = txt
            return plain_fb
        if hdr[0] & 0x80:
            return ''
        fobj.seek(size, os.SEEK_CUR)
    return ''


def _decode_uslt_frame(body: bytes, ver: int, tag_flags: int, frame_flags: int) -> str:
    if ver == 4:
        if frame_flags & 0x0C:
            return ''
        if frame_flags & 0x01:
            body = body[4:]
        if (tag_flags & 0x80) or (frame_flags & 0x02):
            body = body.replace(b'\xff\x00', b'\xff')
    elif frame_flags & 0xFF:
        return ''
    if len(body) <= 4:
        return ''
    wide = body[0] in (1, 2)
    enc = {0: 'gb18030', 1: 'utf-16', 2: 'utf-16-be', 3: 'utf-8'}.get(body[0], 'utf-8')
    rest = body[4:]
    cut = 0
    while cut < len(rest) and rest[cut:cut + (2 if wide else 1)] != (b'\0\0' if wide else b'\0'):
        cut += 2 if wide else 1
    val = rest[cut + (2 if wide else 1):].decode(enc, 'replace').strip('﻿\0')
    return val if val.strip() else ''


def _read_id3_lyrics(fobj) -> str:
    hdr = fobj.read(10)
    if len(hdr) < 10 or hdr[:3] != b'ID3' or hdr[3] not in (3, 4):
        return ''
    ver = hdr[3]
    flags = hdr[5]
    end = ((hdr[6] & 0x7F) << 21) | ((hdr[7] & 0x7F) << 14) | ((hdr[8] & 0x7F) << 7) | (hdr[9] & 0x7F)
    if end <= 10:
        return ''
    if ver == 3 and (flags & 0x80):
        # Whole-tag unsync in ID3v2.3 shifts offsets; read bounded buffer.
        tag = fobj.read(min(end, 2 * 1024 * 1024)).replace(b'\xff\x00', b'\xff')
        pos = 0
        if flags & 0x40:
            if len(tag) < 4:
                return ''
            pos = 4 + int.from_bytes(tag[0:4], 'big')
        while pos + 10 <= len(tag):
            fid = tag[pos:pos + 4]
            if fid == b'\x00\x00\x00\x00':
                break
            size = int.from_bytes(tag[pos + 4:pos + 8], 'big')
            frame_flags = int.from_bytes(tag[pos + 8:pos + 10], 'big')
            pos += 10
            if size <= 0 or pos + size > len(tag):
                break
            if fid == b'USLT' and 4 < size <= 512 * 1024:
                val = _decode_uslt_frame(tag[pos:pos + size], ver, flags, frame_flags)
                if val:
                    return val
            pos += size
        return ''
    # Stream frame headers directly so multi-MB APIC covers before USLT are skipped with zero RAM copy.
    pos = 0
    if flags & 0x40:
        ext4 = fobj.read(4)
        if len(ext4) < 4:
            return ''
        if ver == 4:
            ext_sz = max(4, ((ext4[0] & 0x7F) << 21) | ((ext4[1] & 0x7F) << 14) | ((ext4[2] & 0x7F) << 7) | (ext4[3] & 0x7F))
            skip = ext_sz - 4
        else:
            skip = int.from_bytes(ext4, 'big')
        if skip > 0:
            fobj.seek(skip, os.SEEK_CUR)
        pos += 4 + max(0, skip)
    for _ in range(256):
        if pos + 10 > end:
            break
        fhdr = fobj.read(10)
        if len(fhdr) < 10:
            break
        fid = fhdr[0:4]
        if fid == b'\x00\x00\x00\x00':
            break
        size = int.from_bytes(fhdr[4:8], 'big') if ver == 3 else (
            ((fhdr[4] & 0x7F) << 21) | ((fhdr[5] & 0x7F) << 14) | ((fhdr[6] & 0x7F) << 7) | (fhdr[7] & 0x7F))
        frame_flags = int.from_bytes(fhdr[8:10], 'big')
        pos += 10
        if size <= 0 or pos + size > end:
            break
        if fid == b'USLT' and 4 < size <= 512 * 1024:
            body = fobj.read(size)
            if len(body) < size:
                break
            val = _decode_uslt_frame(body, ver, flags, frame_flags)
            if val:
                return val
        else:
            fobj.seek(size, os.SEEK_CUR)
        pos += size
    return ''


def _parse_flac_picture_block(block: bytes) -> tuple[bytes, str] | None:
    if len(block) <= 32:
        return None
    try:
        mime_len = struct.unpack('>I', block[4:8])[0]
        if mime_len > 256 or 8 + mime_len + 4 > len(block):
            return None
        mime = block[8:8 + mime_len].decode('ascii', 'ignore').lower()
        if mime == 'image/jpg':
            mime = 'image/jpeg'
        p = 8 + mime_len
        desc_len = struct.unpack('>I', block[p:p + 4])[0]
        p += 4 + desc_len + 16
        if p + 4 > len(block):
            return None
        data_len = struct.unpack('>I', block[p:p + 4])[0]
        p += 4
        if data_len <= 0 or p + data_len > len(block):
            return None
        img = block[p:p + data_len]
        if img and mime in _RASTER_TYPES:
            return img, mime
    except Exception:
        pass
    return None


def _extract_flac_picture(head: bytes) -> tuple[bytes, str] | None:
    if len(head) < 8 or head[:4] != b'fLaC':
        return None
    pos = 4
    while pos + 4 <= len(head):
        hdr = head[pos]
        is_last = bool(hdr & 0x80)
        btype = hdr & 0x7F
        blen = int.from_bytes(head[pos + 1:pos + 4], 'big')
        pos += 4
        if pos + blen > len(head):
            break
        if btype == 6:
            got = _parse_flac_picture_block(head[pos:pos + blen])
            if got:
                return got
        pos += blen
        if is_last:
            break
    return None


def _read_flac_picture_stream(fobj) -> tuple[bytes, str] | None:
    if _seek_past_id3v2(fobj) != b'fLaC':
        return None
    for _ in range(64):
        hdr = fobj.read(4)
        if len(hdr) < 4:
            return None
        is_last = bool(hdr[0] & 0x80)
        btype = hdr[0] & 0x7F
        blen = int.from_bytes(hdr[1:4], 'big')
        if btype == 6 and 32 < blen <= _MAX_COVER_BYTES + 4096:
            block = fobj.read(blen)
            if len(block) < blen:
                return None
            got = _parse_flac_picture_block(block)
            if got:
                return got
        elif blen > 0:
            fobj.seek(blen, os.SEEK_CUR)
        if is_last:
            return None
    return None


def _extract_id3_picture(head: bytes) -> tuple[bytes, str] | None:
    if len(head) < 10 or head[:3] != b'ID3':
        return None
    ver = head[3]
    if ver not in (3, 4):
        return None
    flags = head[5]
    tag_size = ((head[6] & 0x7F) << 21) | ((head[7] & 0x7F) << 14) | ((head[8] & 0x7F) << 7) | (head[9] & 0x7F)
    tag = head[10:min(len(head), 10 + tag_size)]
    if ver == 3 and (flags & 0x80):
        tag = tag.replace(b'\xff\x00', b'\xff')
    pos = 0
    if flags & 0x40:
        if len(tag) < 4:
            return None
        if ver == 4:
            ext_sz = ((tag[0] & 0x7F) << 21) | ((tag[1] & 0x7F) << 14) | ((tag[2] & 0x7F) << 7) | (tag[3] & 0x7F)
            pos = max(4, ext_sz)
        else:
            ext_sz = struct.unpack('>I', tag[0:4])[0]
            pos = 4 + ext_sz
    while pos + 10 <= len(tag):
        fid = tag[pos:pos + 4]
        if fid == b'\x00\x00\x00\x00':
            break
        if ver == 4:
            fsize = ((tag[pos + 4] & 0x7F) << 21) | ((tag[pos + 5] & 0x7F) << 14) | ((tag[pos + 6] & 0x7F) << 7) | (tag[pos + 7] & 0x7F)
        else:
            fsize = struct.unpack('>I', tag[pos + 4:pos + 8])[0]
        frame_flags = struct.unpack('>H', tag[pos + 8:pos + 10])[0]
        pos += 10
        if fsize <= 0 or pos + fsize > len(tag):
            break
        if fid == b'APIC' and fsize > 12:
            body = tag[pos:pos + fsize]
            if ver == 4:
                if frame_flags & 0x0C:
                    pos += fsize
                    continue
                if frame_flags & 0x01:
                    if len(body) <= 4:
                        pos += fsize
                        continue
                    body = body[4:]
                if (flags & 0x80) or (frame_flags & 0x02):
                    body = body.replace(b'\xff\x00', b'\xff')
            if len(body) < 6:
                pos += fsize
                continue
            enc = body[0]
            nul = body.find(b'\x00', 1)
            if nul >= 1 and nul + 2 <= len(body):
                mime = body[1:nul].decode('ascii', 'ignore').lower() or 'image/jpeg'
                if mime == 'image/jpg':
                    mime = 'image/jpeg'
                p = nul + 2  # skip pic type
                desc_end = -1
                if enc in (1, 2):
                    for q in range(p, len(body) - 1, 2):
                        if body[q:q + 2] == b'\x00\x00':
                            desc_end = q + 2
                            break
                else:
                    d_end = body.find(b'\x00', p)
                    if d_end >= 0:
                        desc_end = d_end + 1
                if desc_end >= 0:
                    img = body[desc_end:]
                    if img and mime in _RASTER_TYPES:
                        return img, mime
        pos += fsize
    return None


def _parse_apic_body(body: bytes, ver: int, tag_flags: int, frame_flags: int) -> tuple[bytes, str] | None:
    if ver == 4:
        if frame_flags & 0x0C:
            return None
        if frame_flags & 0x01:
            if len(body) <= 4:
                return None
            body = body[4:]
        if (tag_flags & 0x80) or (frame_flags & 0x02):
            body = body.replace(b'\xff\x00', b'\xff')
    if len(body) < 6:
        return None
    enc = body[0]
    nul = body.find(b'\x00', 1)
    if nul >= 1 and nul + 2 <= len(body):
        mime = body[1:nul].decode('ascii', 'ignore').lower() or 'image/jpeg'
        if mime == 'image/jpg':
            mime = 'image/jpeg'
        p = nul + 2  # skip pic type
        desc_end = -1
        if enc in (1, 2):
            for q in range(p, len(body) - 1, 2):
                if body[q:q + 2] == b'\x00\x00':
                    desc_end = q + 2
                    break
        else:
            d_end = body.find(b'\x00', p)
            if d_end >= 0:
                desc_end = d_end + 1
        if desc_end >= 0:
            img = body[desc_end:]
            if img and mime in _RASTER_TYPES:
                return img, mime
    return None


def _read_id3_picture_stream(fobj) -> tuple[bytes, str] | None:
    hdr = fobj.read(10)
    if len(hdr) < 10 or hdr[:3] != b'ID3' or hdr[3] not in (3, 4):
        return None
    ver = hdr[3]
    flags = hdr[5]
    tag_size = ((hdr[6] & 0x7F) << 21) | ((hdr[7] & 0x7F) << 14) | ((hdr[8] & 0x7F) << 7) | (hdr[9] & 0x7F)
    if tag_size <= 10:
        return None
    if ver == 3 and (flags & 0x80):
        want = min(tag_size, _MAX_COVER_BYTES + 65536)
        return _extract_id3_picture(hdr + fobj.read(want))
    pos = 0
    if flags & 0x40:
        ext4 = fobj.read(4)
        if len(ext4) < 4:
            return None
        if ver == 4:
            ext_sz = max(4, ((ext4[0] & 0x7F) << 21) | ((ext4[1] & 0x7F) << 14) | ((ext4[2] & 0x7F) << 7) | (ext4[3] & 0x7F))
            skip = ext_sz - 4
        else:
            skip = struct.unpack('>I', ext4)[0]
        if skip > 0:
            fobj.seek(skip, os.SEEK_CUR)
        pos += 4 + max(0, skip)
    for _ in range(256):
        if pos + 10 > tag_size:
            break
        fhdr = fobj.read(10)
        if len(fhdr) < 10:
            break
        fid = fhdr[0:4]
        if fid == b'\x00\x00\x00\x00':
            break
        if ver == 4:
            fsize = ((fhdr[4] & 0x7F) << 21) | ((fhdr[5] & 0x7F) << 14) | ((fhdr[6] & 0x7F) << 7) | (fhdr[7] & 0x7F)
        else:
            fsize = struct.unpack('>I', fhdr[4:8])[0]
        frame_flags = struct.unpack('>H', fhdr[8:10])[0]
        pos += 10
        if fsize <= 0 or pos + fsize > tag_size:
            break
        if fid == b'APIC' and 12 < fsize <= _MAX_COVER_BYTES + 65536:
            body = fobj.read(fsize)
            if len(body) < fsize:
                break
            got = _parse_apic_body(body, ver, flags, frame_flags)
            if got:
                return got
        else:
            fobj.seek(fsize, os.SEEK_CUR)
        pos += fsize
    return None


def _find_mp4_atom(fobj, start_pos: int, end_pos: int | None, want: bytes, skip: int = 0) -> tuple[int, int] | None:
    pos = start_pos
    for _ in range(256):
        if end_pos is not None and pos + 8 > end_pos:
            return None
        fobj.seek(pos)
        hdr = fobj.read(16)
        if len(hdr) < 8:
            return None
        size, kind, head = int.from_bytes(hdr[:4], 'big'), hdr[4:8], 8
        if size == 1:
            if len(hdr) < 16:
                return None
            size, head = int.from_bytes(hdr[8:16], 'big'), 16
        elif size == 0:
            if end_pos is None:
                return None
            size = end_pos - pos
        if size < head:
            return None
        if end_pos is not None and pos + size > end_pos:
            return None
        if kind == want:
            inner_start = pos + head + skip
            inner_end = pos + size
            return (inner_start, inner_end) if inner_start <= inner_end else None
        pos += size
    return None


def _read_mp4_picture(fobj) -> tuple[bytes, str] | None:
    """moov/udta/meta/ilst/covr/data of an .m4a file."""
    fobj.seek(0, os.SEEK_END)
    file_sz = fobj.tell()
    fobj.seek(0, os.SEEK_SET)
    span = _find_mp4_atom(fobj, 0, file_sz, b'moov')
    if span is None:
        return None
    for want, skip in ((b'udta', 0), (b'meta', 4), (b'ilst', 0), (b'covr', 0), (b'data', 8)):
        span = _find_mp4_atom(fobj, span[0], span[1], want, skip)
        if span is None:
            return None
    data_len = span[1] - span[0]
    if data_len <= 4 or data_len > _MAX_COVER_BYTES:
        return None
    fobj.seek(span[0])
    box = fobj.read(data_len)
    mime = 'image/png' if box[:4] == b'\x89PNG' else ('image/jpeg' if box[:2] == b'\xff\xd8' else '')
    return (box, mime) if mime else None


def _fit_picture(raw: bytes, ctype: str, size: int) -> tuple[bytes, str] | None:
    """Pictures beside the songs are often 3000 px wide; a page of them would not fit into this device's memory."""
    try:
        from PIL import Image  # type: ignore
    except ImportError:
        return (raw, ctype) if len(raw) <= _SERVE_COVER_BYTES else None
    try:
        with Image.open(io.BytesIO(raw)) as im:
            if im.width * im.height > 25_000_000:
                return None
            if max(im.size) <= size * 1.3 and len(raw) <= 400 * 1024:
                return raw, ctype
            im.draft('RGB', (size, size))          # JPEG: decodes at 1/2, 1/4 or 1/8 straight away
            rgb = im.convert('RGB')
            try:
                rgb.thumbnail((size, size), Image.LANCZOS)
                out = io.BytesIO()
                rgb.save(out, 'JPEG', quality=88)
                return out.getvalue(), 'image/jpeg'
            finally:
                rgb.close()
    except Exception:
        return None


def _store_cover_cache(ckey: tuple[str, str, int], raw: bytes | None, ctype: str) -> None:
    with _COVER_LOCK:
        _COVER_CACHE.pop(ckey, None)
        room = _COVER_CACHE_BYTES - len(raw or b'')
        held = sum(len(v[1] or b'') for v in _COVER_CACHE.values())
        while _COVER_CACHE and (len(_COVER_CACHE) >= _COVER_CACHE_MAX or held > room):
            held -= len(_COVER_CACHE.pop(next(iter(_COVER_CACHE)))[1] or b'')
        _COVER_CACHE[ckey] = (time.monotonic(), raw, ctype)


def fetch_cover(sub: dict, cover_id: str, timeout: float = 5.0, size: int = 500) -> tuple[bytes, str] | None:
    cid = str(cover_id or '').strip()
    if not cid.startswith(('smbc_', 'smbe_')):
        return None
    size = 240 if int(size or 500) <= 240 else max(64, min(1000, int(size or 500)))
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
    try:
        idx = _library(sub, wait=timeout, refresh='never', timeout=timeout).idx or _Index()
        if cid.startswith('smbc_'):
            rel = idx.covers.get(cid)
            if not rel:
                return None
            raw = _read_file(sub, rel, timeout, lambda f: f.read(_MAX_COVER_BYTES + 1))
            ext_c = os.path.splitext(rel)[1].lower()
            c_mime = _COVER_MIME_MAP.get(ext_c) or (mimetypes.guess_type(rel)[0] or 'image/jpeg').lower()
            got = (raw, c_mime) if len(raw) <= _MAX_COVER_BYTES else None
        else:
            trk = idx.by_id.get('smb_' + cid[5:])
            if trk is None:
                return None
            ext = os.path.splitext(trk.rel)[1].lower()
            if ext not in _TAGGED_COVER_EXTS:
                return None
            reader = {'.flac': _read_flac_picture_stream, '.mp3': _read_id3_picture_stream}.get(ext, _read_mp4_picture)
            got = _read_file(sub, trk.rel, timeout, reader)
        if got:
            ctype = 'image/jpeg' if got[1] == 'image/jpg' else got[1]
            got = _fit_picture(got[0], ctype, size) if got[0] and ctype in _RASTER_TYPES else None
        _store_cover_cache(ckey, *(got or (None, '')))
        return got
    except Exception as exc:
        if _nt_status(exc) and not _is_lost_connection(exc):
            _store_cover_cache(ckey, None, '')      # this file cannot be opened; the server is fine
        return None


class _SmbStreamResponse:
    """File-like HTTP stream adapter compatible with thinksmart-qqmusic `_nas_stream`."""

    def __init__(self, fobj, total_size: int, status: int, start: int, end: int, content_type: str, *, reopen=None, pool: _Pool | None = None):
        self._f = fobj
        self._reopen = reopen
        self._pool = pool
        self._lock = threading.Lock()
        self._close_ev = threading.Event()
        self._closed = False
        self._reading = False
        self._pending_broken = False
        self._stream_counted = True
        _adj_active_streams(1)
        self._pos = max(0, start)
        self.status = status
        if status == 416:
            self._remaining = 0
            self.headers: dict[str, str] = {
                'Accept-Ranges': 'bytes',
                'Content-Range': f'bytes */{max(0, total_size)}',
                'Content-Length': '0',
            }
            self.close()
        else:
            self._remaining = max(0, end - start + 1) if total_size > 0 else 0
            self.headers = {
                'Content-Type': content_type,
                'Accept-Ranges': 'bytes',
                'Content-Length': str(self._remaining),
            }
            if status == 206 and total_size > 0:
                self.headers['Content-Range'] = f'bytes {start}-{end}/{total_size}'

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def _let_go(self, *, broken: bool = False, mark_closed: bool = False) -> None:
        counted = False
        f = pool = None
        with self._lock:
            if mark_closed:
                self._closed = True
                self._reopen = None
                self._remaining = 0
                self._close_ev.set()
                if self._stream_counted:
                    self._stream_counted = False
                    counted = True
            if self._reading:
                if broken:
                    self._pending_broken = True
            else:
                f, pool = self._f, self._pool
                self._f = self._pool = None
        if counted:
            _adj_active_streams(-1)
        if f is not None:
            with contextlib.suppress(Exception):
                f.close()
        if pool is not None:
            _release_pool(pool, broken=broken)

    def abort(self) -> None:
        self._let_go(mark_closed=True)

    def read(self, n: int = 65536) -> bytes:
        for tries in range(3):
            fobj = None
            reopen = None
            pos = 0
            want = 0
            with self._lock:
                if self._closed or self._remaining <= 0:
                    return b''
                want = min(max(1, int(n or 65536)), self._remaining)
                fobj = self._f
                if fobj is not None:
                    self._reading = True
                else:
                    reopen = self._reopen
                    pos = self._pos
            if fobj is None:
                if reopen is None or self._closed:
                    return b''                           # closed by the caller
                try:
                    new_f, new_pool = reopen(pos)
                except Exception as exc:
                    if _is_credit_shortage(exc) and tries < 2:
                        if self._close_ev.wait(0.08 + 0.08 * tries):
                            return b''
                        continue
                    with self._lock:
                        if self._closed:
                            return b''
                        rem_reopen = self._reopen
                    if tries == 2 or rem_reopen is None or not (_is_lost_connection(exc) or 'Failed to connect' in str(exc)):
                        with self._lock:
                            self._remaining = 0
                        raise OSError(f'SMB 流读取失败: {_subsonic_helpers()._redact_err_text(exc)}') from None
                    log.info('SMB connection lost while playing, going on at byte %d', pos)
                    if self._close_ev.wait(0.3 + tries):
                        return b''
                    continue
                drop = False
                with self._lock:
                    if self._closed:
                        drop = True
                    else:
                        self._f, self._pool = new_f, new_pool
                        fobj = new_f
                        self._reading = True
                if drop:
                    with contextlib.suppress(Exception):
                        new_f.close()
                    _release_pool(new_pool)
                    return b''
            try:
                chunk = fobj.read(want)
            except Exception as exc:
                df = dp = None
                db = True
                with self._lock:
                    self._reading = False
                    if self._closed:
                        df, dp = self._f, self._pool
                        self._f = self._pool = None
                        db = self._pending_broken or True
                if df is not None:
                    with contextlib.suppress(Exception):
                        df.close()
                if dp is not None:
                    _release_pool(dp, broken=db)
                if self._closed:
                    return b''
                if _is_credit_shortage(exc) and tries < 2:
                    if self._close_ev.wait(0.08 + 0.08 * tries):
                        return b''
                    seek_fn = getattr(fobj, 'seek', None)
                    if callable(seek_fn):
                        with self._lock:
                            if self._closed or self._f is not fobj:
                                return b''
                            seek_pos = self._pos
                            self._reading = True
                        try:
                            seek_fn(seek_pos, os.SEEK_SET)
                        except io.UnsupportedOperation:
                            pass
                        except Exception as seek_exc:
                            sf = sp = None
                            sb = True
                            with self._lock:
                                self._reading = False
                                if self._closed:
                                    sf, sp = self._f, self._pool
                                    self._f = self._pool = None
                                    sb = self._pending_broken or True
                                rem_reopen = self._reopen
                            if sf is not None:
                                with contextlib.suppress(Exception):
                                    sf.close()
                            if sp is not None:
                                _release_pool(sp, broken=sb)
                            self._let_go(broken=True)
                            with self._lock:
                                closed_now = self._closed
                                rem_reopen = self._reopen
                            if closed_now:
                                return b''
                            if rem_reopen is None:
                                with self._lock:
                                    self._remaining = 0
                                raise OSError(f'SMB 流读取失败: {_subsonic_helpers()._redact_err_text(seek_exc)}') from None
                        else:
                            sf = sp = None
                            sb = False
                            with self._lock:
                                self._reading = False
                                if self._closed:
                                    sf, sp = self._f, self._pool
                                    self._f = self._pool = None
                                    sb = self._pending_broken
                            if sf is not None:
                                with contextlib.suppress(Exception):
                                    sf.close()
                            if sp is not None:
                                _release_pool(sp, broken=sb)
                            if self._closed:
                                return b''
                    continue
                self._let_go(broken=not _is_credit_shortage(exc))
                with self._lock:
                    closed_now = self._closed
                    rem_reopen = self._reopen
                    cur_pos = self._pos
                if closed_now:
                    return b''
                if tries == 2 or rem_reopen is None or not (_is_lost_connection(exc) or 'Failed to connect' in str(exc)):
                    with self._lock:
                        self._remaining = 0
                    raise OSError(f'SMB 流读取失败: {_subsonic_helpers()._redact_err_text(exc)}') from None
                log.info('SMB connection lost while playing, going on at byte %d', cur_pos)
                if self._close_ev.wait(0.3 + tries):
                    return b''
                continue
            df = dp = None
            db = False
            with self._lock:
                self._reading = False
                was_closed = self._closed
                if was_closed:
                    df, dp = self._f, self._pool
                    self._f = self._pool = None
                    db = self._pending_broken
                else:
                    if not chunk:
                        self._remaining = 0
                        return b''
                    self._remaining = max(0, self._remaining - len(chunk))
                    self._pos += len(chunk)
                    return chunk
            if df is not None:
                with contextlib.suppress(Exception):
                    df.close()
            if dp is not None:
                _release_pool(dp, broken=db)
            return b''
        return b''

    def read1(self, n: int = 65536) -> bytes:
        return self.read(n)

    def close(self) -> None:
        self._let_go(mark_closed=True)


def _parse_byte_range(byte_range: str, total: int) -> tuple[int, int, int]:
    if not byte_range or total <= 0:
        return 200, 0, max(0, total - 1)
    m = re.match(r'^\s*bytes=(\d*)-(\d*)\s*$', byte_range)
    if not m:
        return 200, 0, max(0, total - 1)
    s_str, e_str = m.group(1), m.group(2)
    if s_str and e_str:
        start, end = int(s_str), min(int(e_str), total - 1)
    elif s_str:
        start, end = int(s_str), total - 1
    elif e_str:
        suffix = int(e_str)
        if suffix <= 0:
            return 416, 0, -1
        start, end = max(0, total - suffix), total - 1
    else:
        return 200, 0, total - 1
    if start > end or start >= total:
        return 416, 0, -1
    return 206, start, end


def cache_track_duration(sub: dict, song_id: str, duration_sec: int) -> None:
    """The player found out how long a song is: remember it for the lists (debounced off-thread)."""
    if duration_sec <= 0:
        return
    with _LIB_LOCK:
        lib = _LIBS.get(_cfg_sig(sub))
    if not lib or not lib.idx:
        return
    sid = str(song_id or '').strip()
    sub_copy = dict(sub) if isinstance(sub, dict) else {}
    with lib.lock:
        trk = lib.idx.by_id.get(sid) if lib.idx else None
        if trk is None or trk.duration == int(duration_sec):
            return
        trk.duration = int(duration_sec)
        lib.new_durations += 1
        if lib.save_timer is None:
            def _flush_dur_save(cur_lib=lib, cur_sub=sub_copy):
                with cur_lib.lock:
                    cur_lib.save_timer = None
                    do_save = not cur_lib.stop and cur_lib.scan is None and cur_lib.new_durations > 0
                if do_save:
                    _save_disk(cur_lib, cur_sub)
            tmr = threading.Timer(15.0, _flush_dur_save)
            tmr.daemon = True
            lib.save_timer = tmr
            tmr.start()


def open_stream(sub: dict, song_id: str, byte_range: str = '', timeout: float = 8.0) -> _SmbStreamResponse:
    try:
        trk = _find_track(sub, song_id, timeout)

        def open_at(offset: int):
            def go(smb, kw, tgt):
                path = _smb_path(tgt[0], tgt[2], trk.rel)
                try:
                    f = smb.open_file(path, mode='rb', share_access='rwd', buffering=262144, **kw)
                except TypeError:
                    f = smb.open_file(path, mode='rb', share_access='rwd', **kw)
                if offset:
                    try:
                        f.seek(offset, os.SEEK_SET)
                    except Exception:
                        with contextlib.suppress(Exception):
                            f.close()
                        raise
                return f
            return _with_share(sub, timeout, go, hold=True, channel='stream')

        fobj, pool = open_at(0)
    except SmbError:
        raise
    except Exception as e:
        st = _nt_status(e)
        if st in (0xC0000034, 0xC000003A, 0xC0000225) or isinstance(e, FileNotFoundError):
            raise SmbSongError('这首歌已经不在共享文件夹里了，请刷新曲库') from None
        if st == 0xC0000022:
            raise SmbSongError('没有权限打开这首歌的文件') from None
        raise SmbError(_friendly_error(e, sub)) from None
    try:
        fobj.seek(0, os.SEEK_END)
        end_pos = fobj.tell()
        total = int(end_pos) if end_pos is not None else int(trk.size or 0)
        status, start, end = _parse_byte_range(byte_range, total)
        if status != 416:
            fobj.seek(start, os.SEEK_SET)
        ctype = _MIME_MAP.get(os.path.splitext(trk.rel)[1].lower(), 'application/octet-stream')
        return _SmbStreamResponse(fobj, total, status, start, end, ctype, reopen=open_at, pool=pool)
    except Exception as e:
        with contextlib.suppress(Exception):
            fobj.close()
        _release_pool(pool, broken=_is_lost_connection(e))
        if isinstance(e, SmbError):
            raise
        raise SmbError(_friendly_error(e, sub)) from None
