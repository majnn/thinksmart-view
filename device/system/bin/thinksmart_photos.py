"""Shared Digital Photo Frame storage, WebP transcoding, album CRUD, and NAS (WebDAV/SMB) sync engine.

Imported by both thinksmart-home (:8095) and thinksmart-admin (:8097) — zero extra daemon or RAM.
All data lives under `/var/lib/thinksmart-home/photos/` (owned by ubuntu:ubuntu, mode 0700).
"""
from __future__ import annotations

import base64
from collections import OrderedDict
import contextlib
import ctypes
import ctypes.util
import fcntl
import hashlib
import http.client
import io
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import ssl
import stat
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import xml.parsers.expat as expat
from pathlib import Path
from typing import Any, Callable

try:
    from PIL import Image, ImageOps
    Image.MAX_IMAGE_PIXELS = 60_000_000
except Exception:  # pragma: no cover - Pillow is installed in /opt/thinksmart-addons/venv
    Image = None
    ImageOps = None

LOG = logging.getLogger('thinksmart_photos')

DEFAULT_HOME_STATE = Path(os.environ.get('THINKSMART_HOME_STATE', '/var/lib/thinksmart-home'))
MAX_PHOTOS = int(os.environ.get('THINKSMART_PHOTOS_MAX_COUNT', '1000'))
MAX_TOTAL_BYTES = int(os.environ.get('THINKSMART_PHOTOS_MAX_BYTES', str(500 * 1024 * 1024)))
MAX_RAW_UPLOAD_BYTES = int(os.environ.get('THINKSMART_PHOTOS_MAX_UPLOAD_BYTES', str(50 * 1024 * 1024)))
MAX_NON_JPEG_PIXELS = int(os.environ.get('THINKSMART_PHOTOS_MAX_NON_JPEG_PIXELS', '25000000'))
DISPLAY_MAX_LONG = int(os.environ.get('THINKSMART_PHOTOS_MAX_LONG', '1280'))
DISPLAY_MAX_SHORT = int(os.environ.get('THINKSMART_PHOTOS_MAX_SHORT', '800'))
DISPLAY_MAX_EDGE = DISPLAY_MAX_LONG
DISPLAY_TARGET_BYTES = int(os.environ.get('THINKSMART_PHOTOS_TARGET_BYTES', str(160 * 1024)))
THUMB_MAX_EDGE = 320

VALID_FIT_MODES = ('collage', 'blur', 'cover')
VALID_ORDERS = ('shuffle', 'newest', 'oldest')
VALID_NAS_PROTOCOLS = ('webdav', 'smb')
VALID_NAS_MODES = ('stream', 'cache')
MAX_STREAM_PHOTOS = int(os.environ.get('THINKSMART_PHOTOS_MAX_STREAM', '2000'))
RAM_DISPLAY_WINDOW = max(5, min(20, int(os.environ.get('THINKSMART_PHOTOS_RAM_WINDOW', '12'))))
RAM_THUMB_WINDOW = max(16, min(96, int(os.environ.get('THINKSMART_PHOTOS_RAM_THUMB_WINDOW', '48'))))
PREFETCH_BATCH_SIZE = 6
HEADER_PROBE_BYTES = 131072
META_PROBE_MAX_BATCH = 60
NAS_SCAN_MAX_DEPTH = max(1, min(8, int(os.environ.get('THINKSMART_PHOTOS_NAS_MAX_DEPTH', '4'))))
NAS_SCAN_MAX_DIRS = max(30, min(2000, int(os.environ.get('THINKSMART_PHOTOS_NAS_MAX_DIRS', '500'))))
NAS_SCAN_TIMEOUT_SEC = max(10.0, min(180.0, float(os.environ.get('THINKSMART_PHOTOS_NAS_TIMEOUT_SEC', '60'))))
BASE_IMAGE_EXTS = frozenset({'.jpg', '.jpeg', '.png', '.webp', '.bmp', '.gif', '.tif', '.tiff'})
HEIF_IMAGE_EXTS = frozenset({'.heic', '.heif'})
VALID_IMAGE_EXTS = BASE_IMAGE_EXTS | HEIF_IMAGE_EXTS
_HEVC_HEIF_BRANDS = frozenset({
    b'heic', b'heix', b'hevc', b'hevx',
    b'heim', b'heis', b'hevm', b'hevs',
})
_GENERIC_HEIF_BRANDS = frozenset({b'mif1', b'msf1'})
_NON_HEIC_BRANDS = frozenset({b'avif', b'avis', b'jxl ', b'crx '})
_HEIF_BRANDS = _HEVC_HEIF_BRANDS | _GENERIC_HEIF_BRANDS
_NATURAL_SPLIT_RE = re.compile(r'([0-9]+)')
PHOTO_ID_RE = re.compile(r'^[a-f0-9]{12}$')
ALBUM_ID_RE = re.compile(r'^[a-z0-9_-]{1,32}$')

DEFAULT_SETTINGS: dict[str, Any] = {
    'interval': 15,
    'order': 'shuffle',
    'fit_mode': 'collage',
    'active_album': '',
    'show_clock': True,
    'show_weather': True,
    'show_caption': True,
    'ken_burns': True,
    'night_off': False,     # Claude r141: let the full-screen frame go dark at night (23:00-6:30)
}

DEFAULT_NAS: dict[str, Any] = {
    'enabled': False,
    'protocol': 'webdav',
    'mode': 'stream',
    'host': '',
    'share': '',
    'path': '/',
    'username': '',
    'password': '',
    'album': 'nas',
    'auto_sync_hours': 0,
    'prune_missing': False,
    'max_sync': 500,
    'tls_insecure': False,
    'last_sync_at': 0,
    'last_sync_ok': None,
    'last_sync_msg': '',
    'last_sync_added': 0,
    'last_sync_warnings': [],
}

DEFAULT_ALBUMS: list[dict[str, Any]] = [
    {'id': 'default', 'name': '家庭相册', 'builtin': True, 'created_at': 0},
]

_SYNC_LOCK = threading.Lock()
_SYNC_STATE: dict[str, Any] = {
    'running': False,
    'phase': 'idle',
    'scanned': 0,
    'added': 0,
    'skipped': 0,
    'pruned': 0,
    'failed': 0,
    'total': 0,
    'message': '',
    'warnings': [],
    'scan_stats': {},
    'started_at': 0,
    'finished_at': 0,
    'ok': None,
}

# ---- In-Memory Rolling Window Cache (0 eMMC wear, ~1.5 MB RAM for 8 display + 48 thumbs) ----
_RAM_LOCK = threading.Lock()
_TRANSCODE_SEM = threading.Semaphore(1)
_RAM_DISPLAY: OrderedDict[str, dict[str, Any]] = OrderedDict()
_RAM_THUMB: OrderedDict[str, dict[str, Any]] = OrderedDict()
_RAM_META: dict[str, dict[str, Any]] = {}
_META_DISK_MTIME: dict[str, tuple[int, int, int]] = {}
_META_WRITE_GEN: int = 0
_RAM_INDEX_SIG: dict[str, tuple[int, int, int]] = {}
_RAM_NAS_SIG: dict[str, tuple[str, str, str, str, int]] = {}
_SCAN_TRUNCATED = threading.local()
_SCAN_STATS = threading.local()
_WEBDAV_TL = threading.local()
_INFLIGHT: dict[tuple[str, str], threading.Event] = {}
_BAD_MEDIA_ERR: dict[str, tuple[float, int, str]] = {}
_BAD_MEDIA_TTL_SEC = 900.0

_PREFETCH_COND = threading.Condition()
_PREFETCH_BATCH: list[tuple[str, Path | None]] = []
_PREFETCH_THREAD: threading.Thread | None = None

_FG_FETCH_LOCK = threading.Lock()
_FG_FETCH_COUNT = 0

_META_PROBE_COND = threading.Condition()
_META_PROBE_BATCH: list[tuple[str, Path | None]] = []
_META_PROBE_THREAD: threading.Thread | None = None
_META_PROBE_FAILED: dict[str, float] = {}
_BG_NAS_BACKOFF_LOCK = threading.Lock()
_BG_NAS_BACKOFF_UNTIL: float = 0.0

_SMB_POOL_LOCK = threading.Lock()
_SMB_IO_LOCK = threading.Lock()
_SMB_POOL_SIG: tuple[str, int, str, str, str] | None = None
_SMB_POOL_CACHE: dict[str, Any] = {}
_SMB_POOL_LAST_AT: float = 0.0
_SMB_POOL_REAPER: threading.Timer | None = None
_SMB_POOL_IDLE_SEC = 45.0


def _clear_smb_pool_locked_io() -> None:
    """Clear pooled SMB session cache; caller MUST already hold _SMB_IO_LOCK."""
    global _SMB_POOL_SIG, _SMB_POOL_CACHE, _SMB_POOL_REAPER
    old_cache = None
    with _SMB_POOL_LOCK:
        if _SMB_POOL_REAPER is not None:
            _SMB_POOL_REAPER.cancel()
            _SMB_POOL_REAPER = None
        if _SMB_POOL_CACHE:
            old_cache = _SMB_POOL_CACHE
            _SMB_POOL_CACHE = {}
        _SMB_POOL_SIG = None
    if old_cache:
        with contextlib.suppress(Exception):
            smb = sys.modules.get('smbclient')
            if smb is not None and hasattr(smb, 'reset_connection_cache'):
                smb.reset_connection_cache(fail_on_error=False, connection_cache=old_cache)


def _clear_smb_pool() -> None:
    with _SMB_IO_LOCK:
        _clear_smb_pool_locked_io()


def _clear_smb_pool_nonblocking() -> None:
    """Invalidate pooled SMB credentials immediately without blocking HTTP callers behind a stalled read."""
    global _SMB_POOL_SIG
    if _SMB_IO_LOCK.acquire(blocking=False):
        try:
            _clear_smb_pool_locked_io()
        finally:
            _SMB_IO_LOCK.release()
    else:
        with _SMB_POOL_LOCK:
            _SMB_POOL_SIG = None


def _reset_bg_nas_backoff() -> None:
    global _BG_NAS_BACKOFF_UNTIL
    with _BG_NAS_BACKOFF_LOCK:
        _BG_NAS_BACKOFF_UNTIL = 0.0


def _trip_bg_nas_backoff(exc: BaseException) -> float:
    """Pause background NAS workers after host/auth errors to prevent lock starvation and NAS account lockout."""
    global _BG_NAS_BACKOFF_UNTIL
    sec = 0.0
    if isinstance(exc, PhotoError):
        if exc.status == 401:
            sec = 120.0
        elif exc.status in (502, 504):
            sec = 30.0
    elif isinstance(exc, (TimeoutError, socket.timeout, ConnectionRefusedError, OSError)):
        sec = 30.0
    if sec > 0:
        until = time.monotonic() + sec
        with _BG_NAS_BACKOFF_LOCK:
            if until > _BG_NAS_BACKOFF_UNTIL:
                _BG_NAS_BACKOFF_UNTIL = until
    return sec


def _bg_nas_backoff_active() -> bool:
    with _BG_NAS_BACKOFF_LOCK:
        return time.monotonic() < _BG_NAS_BACKOFF_UNTIL


def _schedule_smb_reaper_locked() -> None:
    global _SMB_POOL_REAPER
    if _SMB_POOL_REAPER is not None:
        return
    t = threading.Timer(_SMB_POOL_IDLE_SEC + 3.0, _reap_smb_pool)
    t.daemon = True
    t.start()
    _SMB_POOL_REAPER = t


def _reap_smb_pool() -> None:
    global _SMB_POOL_REAPER, _SMB_POOL_SIG, _SMB_POOL_CACHE
    if not _SMB_IO_LOCK.acquire(blocking=False):
        with _SMB_POOL_LOCK:
            _SMB_POOL_REAPER = None
            if _SMB_POOL_CACHE:
                _schedule_smb_reaper_locked()
        return
    drop_cache = None
    try:
        with _SMB_POOL_LOCK:
            _SMB_POOL_REAPER = None
            if _SMB_POOL_CACHE:
                if (time.monotonic() - _SMB_POOL_LAST_AT) >= _SMB_POOL_IDLE_SEC:
                    drop_cache = _SMB_POOL_CACHE
                    _SMB_POOL_CACHE = {}
                    _SMB_POOL_SIG = None
                else:
                    _schedule_smb_reaper_locked()
        if drop_cache:
            with contextlib.suppress(Exception):
                smb = sys.modules.get('smbclient')
                if smb is not None and hasattr(smb, 'reset_connection_cache'):
                    smb.reset_connection_cache(fail_on_error=False, connection_cache=drop_cache)
    finally:
        _SMB_IO_LOCK.release()


def _evict_ram_ids(ids: set[str] | list[str]) -> None:
    with _RAM_LOCK:
        for pid in ids:
            _RAM_DISPLAY.pop(pid, None)
            _RAM_THUMB.pop(pid, None)
            _RAM_META.pop(pid, None)
            _BAD_MEDIA_ERR.pop(pid, None)


def _sync_meta_cache_from_disk(root: Path) -> None:
    """Lazily load shared remote photo dimensions/orientations (meta_cache.json) across Home & Admin."""
    mp = root / 'meta_cache.json'
    key = str(root)
    try:
        if mp.is_symlink():
            return
        st = mp.stat()
        sig = (st.st_ino, st.st_mtime_ns, st.st_size)
    except OSError:
        return
    with _RAM_LOCK:
        if _META_DISK_MTIME.get(key) == sig:
            return
        gen_before = _META_WRITE_GEN
    try:
        raw = json.loads(mp.read_text(encoding='utf-8'))
    except Exception:
        return
    if not isinstance(raw, dict):
        return
    with _RAM_LOCK:
        if _META_WRITE_GEN != gen_before:
            # Another thread persisted fresher metadata while we were reading disk; skip stale rewind.
            return
        disk_keys: set[str] = set()
        for pid, m in raw.items():
            if PHOTO_ID_RE.fullmatch(str(pid)) and isinstance(m, dict):
                disk_keys.add(pid)
                _RAM_META[pid] = {
                    'w': int(m.get('w') or 0),
                    'h': int(m.get('h') or 0),
                    'orientation': str(m.get('orientation') or 'unknown'),
                    'bg_color': str(m.get('bg_color') or '#12151f'),
                    'taken_at': str(m.get('taken_at') or ''),
                }
        for old_pid in list(_RAM_META.keys()):
            if old_pid not in disk_keys:
                _RAM_META.pop(old_pid, None)
        _META_DISK_MTIME[key] = sig


def _sync_ram_cache_with_index(root: Path) -> None:
    """Evict stale cross-process RAM entries whenever index.json changes (e.g., Admin delete/edit)."""
    idx_p = root / 'index.json'
    key = str(root)
    try:
        if idx_p.is_symlink():
            return
        st = idx_p.stat()
        sig = (st.st_ino, st.st_mtime_ns, st.st_size)
    except OSError:
        return
    with _RAM_LOCK:
        if _RAM_INDEX_SIG.get(key) == sig:
            return
    data = _read_index_unlocked(root)
    remote_by_id = {p['id']: p for p in data['photos'] if p.get('remote_ref')}
    nas = data.get('nas') or {}
    nas_sig = (
        str(nas.get('protocol') or ''),
        str(nas.get('host') or ''),
        str(nas.get('share') or ''),
        str(nas.get('path') or ''),
        int(nas.get('last_sync_at') or 0),
    )
    nas_changed = False
    with _RAM_LOCK:
        prev_nas_sig = _RAM_NAS_SIG.get(key)
        if prev_nas_sig is not None and prev_nas_sig != nas_sig:
            nas_changed = True
            _BAD_MEDIA_ERR.clear()
        _RAM_NAS_SIG[key] = nas_sig
        for cache_map in (_RAM_DISPLAY, _RAM_THUMB):
            for pid in list(cache_map.keys()):
                if pid not in remote_by_id:
                    cache_map.pop(pid, None)
        for pid in list(_BAD_MEDIA_ERR.keys()):
            if pid not in remote_by_id:
                _BAD_MEDIA_ERR.pop(pid, None)
        for pid in list(_RAM_META.keys()):
            rec = remote_by_id.get(pid)
            if rec is None:
                _RAM_META.pop(pid, None)
            elif rec.get('taken_at_cleared'):
                _RAM_META[pid]['taken_at'] = ''
        _RAM_INDEX_SIG[key] = sig
    if nas_changed:
        with _META_PROBE_COND:
            _META_PROBE_FAILED.clear()


def _persist_meta_entry(root: Path, pid: str, meta: dict[str, Any], *, preserve_larger_dims: bool = False) -> None:
    """Persist lightweight learned metadata for NAS stream photos without bumping index.json rev."""
    global _META_WRITE_GEN
    mp = root / 'meta_cache.json'
    lp = root / '.meta.lock'
    try:
        _ensure_dirs(root)
        fd = os.open(lp, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            cur: dict[str, Any] = {}
            if mp.is_file() and not mp.is_symlink():
                with contextlib.suppress(Exception):
                    loaded = json.loads(mp.read_text(encoding='utf-8'))
                    if isinstance(loaded, dict):
                        cur = loaded
            save_meta = dict(meta)
            prev = cur.get(pid)
            if isinstance(prev, dict):
                if preserve_larger_dims and prev.get('orientation') == save_meta.get('orientation'):
                    pw, ph_v = int(prev.get('w') or 0), int(prev.get('h') or 0)
                    if max(pw, ph_v) > max(int(save_meta.get('w') or 0), int(save_meta.get('h') or 0)):
                        save_meta['w'] = pw
                        save_meta['h'] = ph_v
                if save_meta.get('bg_color') in ('', '#12151f') and prev.get('bg_color') not in ('', '#12151f', None):
                    save_meta['bg_color'] = str(prev['bg_color'])
                if not save_meta.get('taken_at') and prev.get('taken_at'):
                    save_meta['taken_at'] = str(prev['taken_at'])
            if prev == save_meta:
                with _RAM_LOCK:
                    _META_WRITE_GEN += 1
                    _RAM_META[pid] = dict(save_meta)
                return
            cur[pid] = save_meta
            if len(cur) > MAX_STREAM_PHOTOS + 200:
                # Trim oldest entries
                for k in list(cur.keys())[:200]:
                    cur.pop(k, None)
            _atomic_write_bytes(mp, json.dumps(cur, ensure_ascii=False, separators=(',', ':')).encode('utf-8'), fsync=False)
            st = mp.stat()
            with _RAM_LOCK:
                _META_WRITE_GEN += 1
                for k, v in cur.items():
                    if PHOTO_ID_RE.fullmatch(str(k)) and isinstance(v, dict):
                        _RAM_META[k] = {
                            'w': int(v.get('w') or 0),
                            'h': int(v.get('h') or 0),
                            'orientation': str(v.get('orientation') or 'unknown'),
                            'bg_color': str(v.get('bg_color') or '#12151f'),
                            'taken_at': str(v.get('taken_at') or ''),
                        }
                _META_DISK_MTIME[str(root)] = (st.st_ino, st.st_mtime_ns, st.st_size)
        finally:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
    except Exception:
        pass


def _prune_meta_cache(root: Path, drop_ids: set[str]) -> None:
    global _META_WRITE_GEN
    if not drop_ids:
        return
    mp = root / 'meta_cache.json'
    lp = root / '.meta.lock'
    if not mp.is_file():
        return
    try:
        fd = os.open(lp, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            loaded = json.loads(mp.read_text(encoding='utf-8'))
            if isinstance(loaded, dict):
                changed = False
                for pid in drop_ids:
                    if pid in loaded:
                        loaded.pop(pid, None)
                        changed = True
                if changed:
                    _atomic_write_bytes(mp, json.dumps(loaded, ensure_ascii=False, separators=(',', ':')).encode('utf-8'), fsync=False)
                    with _RAM_LOCK:
                        _META_WRITE_GEN += 1
                        for pid in drop_ids:
                            _RAM_META.pop(pid, None)
                        _META_DISK_MTIME.pop(str(root), None)
        finally:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
    except Exception:
        pass


def _clear_meta_taken_at(root: Path, pids: set[str]) -> None:
    global _META_WRITE_GEN
    if not pids:
        return
    with _RAM_LOCK:
        for pid in pids:
            if pid in _RAM_META:
                _RAM_META[pid]['taken_at'] = ''
    mp = root / 'meta_cache.json'
    lp = root / '.meta.lock'
    if not mp.is_file() or mp.is_symlink():
        return
    try:
        fd = os.open(lp, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            loaded = json.loads(mp.read_text(encoding='utf-8'))
            if isinstance(loaded, dict):
                changed = False
                for pid in pids:
                    ent = loaded.get(pid)
                    if isinstance(ent, dict) and ent.get('taken_at'):
                        ent['taken_at'] = ''
                        changed = True
                if changed:
                    _atomic_write_bytes(mp, json.dumps(loaded, ensure_ascii=False, separators=(',', ':')).encode('utf-8'), fsync=False)
                    with _RAM_LOCK:
                        _META_WRITE_GEN += 1
                        _META_DISK_MTIME.pop(str(root), None)
        finally:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
    except Exception:
        pass


def clear_ram_cache() -> None:
    global _META_WRITE_GEN
    with _RAM_LOCK:
        _META_WRITE_GEN += 1
        _RAM_DISPLAY.clear()
        _RAM_THUMB.clear()
        _RAM_META.clear()
        _BAD_MEDIA_ERR.clear()
        _META_DISK_MTIME.clear()
        _RAM_INDEX_SIG.clear()
        _RAM_NAS_SIG.clear()
    with _META_PROBE_COND:
        _META_PROBE_BATCH.clear()
        _META_PROBE_FAILED.clear()
    _reset_bg_nas_backoff()


def ram_cache_stats() -> dict[str, int]:
    with _RAM_LOCK:
        disp_bytes = sum(len(v['bytes']) for v in _RAM_DISPLAY.values())
        thumb_bytes = sum(len(v['bytes']) for v in _RAM_THUMB.values())
        return {
            'display_count': len(_RAM_DISPLAY),
            'display_window': RAM_DISPLAY_WINDOW,
            'display_bytes': disp_bytes,
            'thumb_count': len(_RAM_THUMB),
            'thumb_window': RAM_THUMB_WINDOW,
            'thumb_bytes': thumb_bytes,
        }


def _extract_date_from_name(name: str) -> str:
    s = str(name or '')
    m = re.search(r'(?<!\d)((?:19|20)\d{2})[-_.]?([01]\d)[-_.]?([0-3]\d)(?!\d)', s)
    if not m:
        return ''
    y, mo, da = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if 1970 <= y <= 2100 and 1 <= mo <= 12 and 1 <= da <= 31:
        return f'{y:04d}-{mo:02d}-{da:02d}'
    return ''


def _public_photo_dict(p: dict[str, Any], *, slim: bool = False) -> dict[str, Any]:
    pid = p['id']
    is_remote = bool(p.get('remote_ref'))
    with _RAM_LOCK:
        rm = _RAM_META.get(pid) if is_remote else None
        in_ram = pid in _RAM_DISPLAY
    w = int((rm or {}).get('w') or p.get('w') or 0)
    h = int((rm or {}).get('h') or p.get('h') or 0)
    ori = str((rm or {}).get('orientation') or p.get('orientation') or 'unknown')
    bg = str((rm or {}).get('bg_color') or p.get('bg_color') or '#12151f')
    taken = '' if p.get('taken_at_cleared') else str(p.get('taken_at') or (rm or {}).get('taken_at') or '')
    size_bytes = 0 if is_remote else int(p.get('size_bytes') or 0)
    if slim:
        return {
            'id': pid,
            'album': p['album'],
            'caption': p['caption'],
            'taken_at': taken,
            'w': w,
            'h': h,
            'orientation': ori,
            'bg_color': bg,
            'favorite': p['favorite'],
            'name': p['name'],
            'size_bytes': size_bytes,
            'remote': is_remote,
            'cached': (not is_remote) or in_ram,
        }
    return {
        'id': pid,
        'album': p['album'],
        'name': p['name'],
        'caption': p['caption'],
        'taken_at': taken,
        'uploaded_at': p['uploaded_at'],
        'w': w,
        'h': h,
        'orientation': ori,
        'bg_color': bg,
        'favorite': p['favorite'],
        'hidden': p['hidden'],
        'source': p['source'],
        'size_bytes': size_bytes,
        'remote': is_remote,
    }


class PhotoError(ValueError):
    def __init__(self, message: str, status: int = 400, *, cache_negative: bool = True):
        super().__init__(message)
        self.message = message
        self.status = status
        self.cache_negative = bool(cache_negative)


def photos_root(home_state: Path | None = None) -> Path:
    base = Path(home_state) if home_state is not None else Path(os.environ.get('THINKSMART_HOME_STATE', str(DEFAULT_HOME_STATE)))
    return base / 'photos'


def _ensure_dirs(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(root, 0o700)
    for sub in ('display', 'thumb', 'import'):
        p = root / sub
        p.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(p, 0o700)


@contextlib.contextmanager
def _index_lock(root: Path):
    _ensure_dirs(root)
    lp = root / '.index.lock'
    fd = os.open(lp, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _normalize_settings(raw: object) -> dict[str, Any]:
    src = raw if isinstance(raw, dict) else {}
    out = dict(DEFAULT_SETTINGS)
    try:
        iv = int(src.get('interval', out['interval']))
    except (TypeError, ValueError):
        iv = out['interval']
    out['interval'] = max(5, min(300, iv))
    ord_v = str(src.get('order') or out['order']).strip().lower()
    out['order'] = ord_v if ord_v in VALID_ORDERS else DEFAULT_SETTINGS['order']
    fm = str(src.get('fit_mode') or out['fit_mode']).strip().lower()
    out['fit_mode'] = fm if fm in VALID_FIT_MODES else DEFAULT_SETTINGS['fit_mode']
    aa = str(src.get('active_album') or '').strip()[:32]
    out['active_album'] = aa
    for bk in ('show_clock', 'show_weather', 'show_caption', 'ken_burns', 'night_off'):
        if bk in src:
            out[bk] = bool(src[bk])
    return out


def _normalize_nas(raw: object) -> dict[str, Any]:
    src = raw if isinstance(raw, dict) else {}
    out = dict(DEFAULT_NAS)
    out['enabled'] = bool(src.get('enabled', False))
    proto = str(src.get('protocol') or 'webdav').strip().lower()
    out['protocol'] = proto if proto in VALID_NAS_PROTOCOLS else 'webdav'
    mode = str(src.get('mode') or 'stream').strip().lower()
    out['mode'] = mode if mode in VALID_NAS_MODES else 'stream'
    out['host'] = str(src.get('host') or '').strip()[:240]
    out['share'] = str(src.get('share') or '').strip().strip('/\\')[:120]
    raw_p = str(src.get('path') or '/').strip().replace('\\', '/')
    if not raw_p.startswith('/'):
        raw_p = '/' + raw_p
    out['path'] = re.sub(r'/+', '/', raw_p)[:240] or '/'
    out['username'] = str(src.get('username') or '').strip()[:80]
    out['password'] = str(src.get('password') or '')[:160]
    alb = str(src.get('album') or 'nas').strip().lower()[:32]
    out['album'] = alb if ALBUM_ID_RE.fullmatch(alb) else 'nas'
    try:
        hrs = int(src.get('auto_sync_hours', 0))
    except (TypeError, ValueError):
        hrs = 0
    out['auto_sync_hours'] = hrs if hrs in (0, 1, 6, 12, 24) else 0
    out['prune_missing'] = bool(src.get('prune_missing', False))
    try:
        ms = int(src.get('max_sync', 500))
    except (TypeError, ValueError):
        ms = 500
    out['max_sync'] = max(10, min(MAX_STREAM_PHOTOS, ms))
    out['tls_insecure'] = bool(src.get('tls_insecure', False))
    try:
        out['last_sync_at'] = max(0, int(src.get('last_sync_at') or 0))
    except (TypeError, ValueError):
        out['last_sync_at'] = 0
    out['last_sync_ok'] = src.get('last_sync_ok') if isinstance(src.get('last_sync_ok'), bool) else None
    out['last_sync_msg'] = str(src.get('last_sync_msg') or '')[:360]
    try:
        out['last_sync_added'] = max(0, int(src.get('last_sync_added') or 0))
    except (TypeError, ValueError):
        out['last_sync_added'] = 0
    raw_warns = src.get('last_sync_warnings')
    if isinstance(raw_warns, list):
        out['last_sync_warnings'] = [str(w).strip()[:180] for w in raw_warns if str(w or '').strip()][:6]
    else:
        out['last_sync_warnings'] = []
    return out


def _redact_nas(nas: dict[str, Any]) -> dict[str, Any]:
    out = dict(nas)
    out['has_password'] = bool(out.get('password'))
    out['password'] = ''
    return out


def _normalize_index(raw: object) -> dict[str, Any]:
    src = raw if isinstance(raw, dict) else {}
    albums_in = src.get('albums') if isinstance(src.get('albums'), list) else []
    albums: list[dict[str, Any]] = []
    seen_a: set[str] = set()
    for a in albums_in:
        if not isinstance(a, dict):
            continue
        aid = str(a.get('id') or '').strip().lower()
        name = str(a.get('name') or '').strip()[:24]
        if not aid or not ALBUM_ID_RE.fullmatch(aid) or aid in seen_a or not name:
            continue
        seen_a.add(aid)
        albums.append({
            'id': aid,
            'name': name,
            'builtin': bool(a.get('builtin', aid == 'default')),
            'created_at': int(a.get('created_at') or 0),
        })
    if 'default' not in seen_a:
        albums.insert(0, dict(DEFAULT_ALBUMS[0]))
        seen_a.add('default')

    photos_in = src.get('photos') if isinstance(src.get('photos'), list) else []
    photos: list[dict[str, Any]] = []
    seen_p: set[str] = set()
    for p in photos_in:
        if not isinstance(p, dict):
            continue
        pid = str(p.get('id') or '').strip().lower()
        if not PHOTO_ID_RE.fullmatch(pid) or pid in seen_p:
            continue
        seen_p.add(pid)
        alb = str(p.get('album') or 'default').strip().lower()
        if alb not in seen_a:
            alb = 'default'
        remote_ref = str(p.get('remote_ref') or '').strip()[:512]
        remote_proto = str(p.get('remote_proto') or '').strip().lower()
        if remote_proto not in VALID_NAS_PROTOCOLS:
            remote_proto = ''
        w = max(0 if remote_ref else 1, int(p.get('w') or (0 if remote_ref else 1)))
        h = max(0 if remote_ref else 1, int(p.get('h') or (0 if remote_ref else 1)))
        ori = str(p.get('orientation') or '').strip().lower()
        if ori not in ('landscape', 'portrait', 'square', 'unknown'):
            if w > 0 and h > 0:
                ori = 'landscape' if w > h * 1.06 else ('portrait' if h > w * 1.06 else 'square')
            else:
                ori = 'unknown'
        bg = str(p.get('bg_color') or '#12151f').strip()
        if not re.fullmatch(r'#[0-9a-fA-F]{6}', bg):
            bg = '#12151f'
        photos.append({
            'id': pid,
            'album': alb,
            'name': str(p.get('name') or '')[:80],
            'caption': str(p.get('caption') or '').strip()[:80],
            'taken_at': str(p.get('taken_at') or '').strip()[:16],
            'taken_at_cleared': bool(p.get('taken_at_cleared', False)),
            'uploaded_at': int(p.get('uploaded_at') or 0),
            'w': w,
            'h': h,
            'orientation': ori,
            'bg_color': bg.lower(),
            'favorite': bool(p.get('favorite', False)),
            'hidden': bool(p.get('hidden', False)),
            'source': str(p.get('source') or 'upload')[:20],
            'source_key': str(p.get('source_key') or '')[:320],
            'size_bytes': 0 if remote_ref else max(0, int(p.get('size_bytes') or 0)),
            'remote_ref': remote_ref,
            'remote_proto': remote_proto if remote_ref else '',
            'pinned_local': bool(p.get('pinned_local', False)) and not remote_ref,
            'opt_v': int(p.get('opt_v') or 0),
        })

    settings = _normalize_settings(src.get('settings'))
    if settings['active_album'] and settings['active_album'] != '__fav__' and settings['active_album'] not in seen_a:
        settings['active_album'] = ''
    nas = _normalize_nas(src.get('nas'))
    try:
        rev = max(1, int(src.get('rev') or 1))
    except (TypeError, ValueError):
        rev = 1
    return {
        'version': 1,
        'rev': rev,
        'albums': albums,
        'photos': photos,
        'settings': settings,
        'nas': nas,
    }


def _read_index_unlocked(root: Path) -> dict[str, Any]:
    ip = root / 'index.json'
    try:
        if ip.is_symlink():
            raise OSError('symlink index refused')
        raw = json.loads(ip.read_text(encoding='utf-8'))
    except FileNotFoundError:
        raw = {}
    except (ValueError, OSError) as exc:
        LOG.warning('Photo index cannot be read: %s', exc)
        return {**_normalize_index({}), '_unread': 'broken' if isinstance(exc, ValueError) else 'busy'}
    return _normalize_index(raw)


def _write_index_unlocked(root: Path, data: dict[str, Any]) -> None:
    _ensure_dirs(root)
    # The library could not be read a moment ago, so `data` started empty. Saving it would wipe the record of every
    # photo, and the NAS sync saves without anyone asking. A file that only could not be opened is left as it is;
    # a broken one is put aside first and stays there.
    unread = data.pop('_unread', '')
    if unread == 'busy':
        raise PhotoError('照片库现在读不出来，这次先不改动，请稍后再试', 503)
    if unread:
        os.replace(root / 'index.json', root / f'index.broken-{int(time.time())}.json')
    data['rev'] = max(1, int(data.get('rev') or 1)) + 1
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    fd, tmp_name = tempfile.mkstemp(dir=root, prefix='.index.', suffix='.tmp')
    try:
        with contextlib.suppress(OSError):
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, root / 'index.json')
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def _storage_summary(data: dict[str, Any]) -> dict[str, Any]:
    photos = data.get('photos') or ()
    used = sum(int(p.get('size_bytes') or 0) for p in photos if not p.get('remote_ref'))
    total_cnt = len(photos)
    remote_cnt = sum(1 for p in photos if p.get('remote_ref'))
    local_cnt = total_cnt - remote_cnt
    vis_cnt = sum(1 for p in photos if not p.get('hidden'))
    fav_cnt = sum(1 for p in photos if p.get('favorite') and not p.get('hidden'))
    rc = ram_cache_stats()
    return {
        'used_bytes': used,
        'quota_bytes': MAX_TOTAL_BYTES,
        'count': total_cnt,
        'local_count': local_cnt,
        'remote_count': remote_cnt,
        'visible_count': vis_cnt,
        'favorite_count': fav_cnt,
        'max_count': MAX_PHOTOS,
        'ram_cached': rc['display_count'],
        'ram_window': rc['display_window'],
    }


def _sync_status_path(root: Path) -> Path:
    return root / '.sync_status.json'


def get_sync_status(home_state: Path | None = None) -> dict[str, Any]:
    root = photos_root(home_state)
    sp = _sync_status_path(root)
    if sp.is_file() and not sp.is_symlink():
        try:
            st = json.loads(sp.read_text(encoding='utf-8'))
            if isinstance(st, dict):
                # Detect dead-process stale 'running' state via non-blocking flock probe
                if st.get('running'):
                    lp = root / '.sync.lock'
                    try:
                        fd = os.open(lp, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
                        try:
                            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            # Lock was free -> previous sync process exited unexpectedly
                            st['running'] = False
                            if st.get('phase') in ('connecting', 'syncing'):
                                st['phase'] = 'idle'
                                st['message'] = ''
                                st['total'] = 0
                                st['scanned'] = 0
                                st['warnings'] = []
                                st['scan_stats'] = {}
                            fcntl.flock(fd, fcntl.LOCK_UN)
                        except BlockingIOError:
                            pass
                        finally:
                            os.close(fd)
                    except OSError:
                        pass
                return st
        except Exception:
            pass
    with _SYNC_LOCK:
        return dict(_SYNC_STATE)


def _set_sync_state(home_state: Path | None = None, **updates: Any) -> None:
    with _SYNC_LOCK:
        _SYNC_STATE.update(updates)
        snap = dict(_SYNC_STATE)
    try:
        root = photos_root(home_state)
        _ensure_dirs(root)
        _atomic_write_bytes(_sync_status_path(root), json.dumps(snap, ensure_ascii=False).encode('utf-8'), fsync=False)
    except Exception:
        pass


def list_library(home_state: Path | None = None, *, redact_nas: bool = True) -> dict[str, Any]:
    root = photos_root(home_state)
    _sync_meta_cache_from_disk(root)
    _sync_ram_cache_with_index(root)
    data = _read_index_unlocked(root)
    counts: dict[str, int] = {}
    for p in data['photos']:
        a = p['album']
        counts[a] = counts.get(a, 0) + 1
    albums = [{**a, 'count': counts.get(a['id'], 0)} for a in data['albums']]
    pub_photos = [_public_photo_dict(p, slim=False) for p in data['photos']]
    return {
        'ok': True,
        'rev': data['rev'],
        'albums': albums,
        'photos': pub_photos,
        'settings': data['settings'],
        'nas': _redact_nas(data['nas']) if redact_nas else dict(data['nas']),
        'storage': _storage_summary(data),
        'sync_status': get_sync_status(home_state),
        'heic_supported': is_heif_supported(force_reprobe=True),
        'scan_limits': {'max_depth': NAS_SCAN_MAX_DEPTH, 'max_dirs': NAS_SCAN_MAX_DIRS},
    }


def get_nas_poll_state(home_state: Path | None = None) -> dict[str, Any]:
    """Lightweight poll snapshot for Admin NAS sync polling (avoids serializing thousands of photo dicts)."""
    root = photos_root(home_state)
    data = _read_index_unlocked(root)
    return {
        'ok': True,
        'rev': data['rev'],
        'nas': _redact_nas(data['nas']),
        'storage': _storage_summary(data),
        'sync_status': get_sync_status(home_state),
    }


def list_playback(home_state: Path | None = None, *, album_override: str = '') -> dict[str, Any]:
    """Return playback-ready visible photos, albums, settings and rev for the device screen."""
    root = photos_root(home_state)
    _sync_meta_cache_from_disk(root)
    _sync_ram_cache_with_index(root)
    data = _read_index_unlocked(root)
    settings = data['settings']
    target = album_override.strip() if album_override else settings['active_album']
    visible = [p for p in data['photos'] if not p.get('hidden')]
    if target == '__fav__':
        filtered = [p for p in visible if p.get('favorite')]
    elif target:
        filtered = [p for p in visible if p.get('album') == target]
    else:
        filtered = list(visible)

    with _RAM_LOCK:
        ram_taken = {pid: str(m.get('taken_at') or '') for pid, m in _RAM_META.items()}

    def _eff_taken(x: dict[str, Any]) -> str:
        if x.get('taken_at_cleared'):
            return ''
        return str(x.get('taken_at') or (ram_taken.get(x['id'], '') if x.get('remote_ref') else ''))

    ord_mode = settings['order']
    if ord_mode == 'newest':
        filtered.sort(key=lambda x: (_eff_taken(x), x.get('uploaded_at') or 0), reverse=True)
    elif ord_mode == 'oldest':
        filtered.sort(key=lambda x: (_eff_taken(x) or '9999-99-99', x.get('uploaded_at') or 0))
    else:
        filtered.sort(key=lambda x: x.get('uploaded_at') or 0, reverse=True)

    counts: dict[str, int] = {}
    for p in visible:
        counts[p['album']] = counts.get(p['album'], 0) + 1
    albums = [{**a, 'count': counts.get(a['id'], 0)} for a in data['albums']]
    slim_photos = [_public_photo_dict(p, slim=True) for p in filtered]
    return {
        'ok': True,
        'rev': data['rev'],
        'total_visible': len(visible),
        'favorite_count': sum(1 for p in visible if p.get('favorite')),
        'photos': slim_photos,
        'albums': albums,
        'settings': settings,
        'ram': ram_cache_stats(),
    }


def state_summary(home_state: Path | None = None) -> dict[str, Any]:
    root = photos_root(home_state)
    data = _read_index_unlocked(root)
    vis = sum(1 for p in data['photos'] if not p.get('hidden'))
    st = data['settings']
    return {
        'count': vis,
        'rev': data['rev'],
        'fit_mode': st['fit_mode'],
        'interval': st['interval'],
        'active_album': st['active_album'],
    }


def resolve_photo_file(pid: str, *, thumb: bool = False, home_state: Path | None = None) -> Path | None:
    clean_id = str(pid or '').strip().lower()
    if not PHOTO_ID_RE.fullmatch(clean_id):
        return None
    root = photos_root(home_state)
    sub = 'thumb' if thumb else 'display'
    p = root / sub / f'{clean_id}.webp'
    if p.is_symlink() or not p.is_file():
        return None
    return p


def _extract_taken_date(im) -> str:
    try:
        exif = im.getexif()
        if not exif:
            return ''
        sub = {}
        with contextlib.suppress(Exception):
            sub = exif.get_ifd(0x8769) or {}
        # 36867 = DateTimeOriginal, 36868 = DateTimeDigitized (in Exif Sub-IFD 0x8769), 306 = IFD0 DateTime
        candidates = (
            sub.get(36867),
            sub.get(36868),
            exif.get(36867),
            exif.get(36868),
            exif.get(306),
        )
        for val in candidates:
            if isinstance(val, str):
                m = re.match(r'^(\d{4})[:\-](\d{2})[:\-](\d{2})', val.strip())
                if m:
                    y, mo, da = int(m.group(1)), int(m.group(2)), int(m.group(3))
                    if 1970 <= y <= 2100 and 1 <= mo <= 12 and 1 <= da <= 31:
                        return f'{y:04d}-{mo:02d}-{da:02d}'
    except Exception:
        pass
    return ''


def _dominant_bg_hex(im) -> str:
    try:
        tiny = im.resize((16, 16), Image.Resampling.BILINEAR)
        flattened = getattr(tiny, 'get_flattened_data', None)
        px = flattened() if flattened is not None else list(tiny.getdata())
        if not px:
            return '#12151f'
        r = sum(c[0] for c in px) / len(px)
        g = sum(c[1] for c in px) / len(px)
        b = sum(c[2] for c in px) / len(px)
        # Keep rich, dark gallery matte tone (24% brightness)
        r_d = max(10, min(68, int(r * 0.24)))
        g_d = max(10, min(68, int(g * 0.24)))
        b_d = max(12, min(74, int(b * 0.26)))
        return f'#{r_d:02x}{g_d:02x}{b_d:02x}'
    except Exception:
        return '#12151f'


def _to_rgb(im):
    if im.mode == 'RGB':
        return im
    if im.mode in ('RGBA', 'LA') or (im.mode == 'P' and 'transparency' in im.info):
        rgba = im if im.mode == 'RGBA' else im.convert('RGBA')
        bg = Image.new('RGB', rgba.size, (16, 18, 26))
        bg.paste(rgba, mask=rgba.getchannel('A'))
        if rgba is not im:
            with contextlib.suppress(Exception):
                rgba.close()
        return bg
    return im.convert('RGB')


def _atomic_write_bytes(path: Path, data: bytes, *, fsync: bool = True) -> None:
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix='.img.', suffix='.tmp')
    try:
        with contextlib.suppress(OSError):
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
            f.flush()
            if fsync:
                os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def _apply_exif_orientation(im):
    """Apply EXIF orientation (1..8) so pixels are permanently upright, even on edge-case files."""
    try:
        return ImageOps.exif_transpose(im)
    except Exception:
        pass
    try:
        ori = int((im.getexif() or {}).get(274) or 1)
    except Exception:
        ori = 1
    if ori == 2:
        return im.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
    if ori == 3:
        return im.transpose(Image.Transpose.ROTATE_180)
    if ori == 4:
        return im.transpose(Image.Transpose.FLIP_TOP_BOTTOM)
    if ori == 5:
        return im.transpose(Image.Transpose.TRANSPOSE)
    if ori == 6:
        return im.transpose(Image.Transpose.ROTATE_270)
    if ori == 7:
        return im.transpose(Image.Transpose.TRANSVERSE)
    if ori == 8:
        return im.transpose(Image.Transpose.ROTATE_90)
    return im


def _scale_dims_to_display_box(w: int, h: int) -> tuple[int, int]:
    """Scale raw pixel dimensions proportionally into the native screen long×short display box."""
    if w <= 0 or h <= 0:
        return 0, 0
    max_w, max_h = (DISPLAY_MAX_LONG, DISPLAY_MAX_SHORT) if w >= h else (DISPLAY_MAX_SHORT, DISPLAY_MAX_LONG)
    if w <= max_w and h <= max_h:
        return int(w), int(h)
    scale = min(max_w / float(w), max_h / float(h))
    return max(1, int(round(w * scale))), max(1, int(round(h * scale)))


def _probe_webp_header_dims(head_bytes: bytes) -> tuple[int, int] | None:
    """Parse (width, height) from a truncated WebP RIFF header (VP8 / VP8L / VP8X) when libwebp rejects partial streams."""
    if len(head_bytes) < 30 or head_bytes[:4] != b'RIFF' or head_bytes[8:12] != b'WEBP':
        return None
    chunk = head_bytes[12:16]
    if chunk == b'VP8X':
        # RFC 9649: EXIF chunk sits after bitstream (past 128 KB). Defer to full decode if EXIF flag (bit 3) is set.
        if head_bytes[20] & 0x08:
            return None
        w = int.from_bytes(head_bytes[24:27], 'little') + 1
        h = int.from_bytes(head_bytes[27:30], 'little') + 1
        return (w, h) if w > 0 and h > 0 else None
    if chunk == b'VP8L' and head_bytes[20] == 0x2F:
        bits = int.from_bytes(head_bytes[21:25], 'little')
        w = (bits & 0x3FFF) + 1
        h = ((bits >> 14) & 0x3FFF) + 1
        return (w, h) if w > 0 and h > 0 else None
    if chunk == b'VP8 ' and head_bytes[23:26] == b'\x9d\x01\x2a':
        w = int.from_bytes(head_bytes[26:28], 'little') & 0x3FFF
        h = int.from_bytes(head_bytes[28:30], 'little') & 0x3FFF
        return (w, h) if w > 0 and h > 0 else None
    return None


def _extract_date_from_exif_obj(exif: Any) -> str:
    if not exif:
        return ''
    sub = {}
    with contextlib.suppress(Exception):
        sub = exif.get_ifd(0x8769) or {}
    for val in (sub.get(36867), sub.get(36868), exif.get(36867), exif.get(36868), exif.get(306)):
        if isinstance(val, str):
            m = re.match(r'^(\d{4})[:\-](\d{2})[:\-](\d{2})', val.strip())
            if m:
                y, mo, da = int(m.group(1)), int(m.group(2)), int(m.group(3))
                if 1970 <= y <= 2100 and 1 <= mo <= 12 and 1 <= da <= 31:
                    return f'{y:04d}-{mo:02d}-{da:02d}'
    return ''


# ---- Native HEIC / HEIF Decoder (in-memory libheif.so.1 via ctypes, optional pillow-heif fallback) ----

class _HeifError(ctypes.Structure):
    _fields_ = [
        ('code', ctypes.c_int),
        ('subcode', ctypes.c_int),
        ('message', ctypes.c_char_p),
    ]


_HEIF_LOCK = threading.Lock()
_HEIF_BACKEND: Any = None
_HEIF_PROBE_AT: float = 0.0
_HEIF_REPROBE_SEC = 30.0
_HEIF_MAX_DIM = 12000


def _orientation_of(w: int, h: int) -> str:
    if w <= 0 or h <= 0:
        return 'unknown'
    return 'landscape' if w > h * 1.06 else ('portrait' if h > w * 1.06 else 'square')


_LIBC_MALLOC_TRIM: Any = None


def _malloc_trim_c_heap() -> None:
    """Ask Linux glibc to immediately return freed libheif/libde265 arenas back to the OS."""
    global _LIBC_MALLOC_TRIM
    if not sys.platform.startswith('linux'):
        return
    try:
        fn = _LIBC_MALLOC_TRIM
        if fn is None:
            with _HEIF_LOCK:
                if _LIBC_MALLOC_TRIM is None:
                    libc = ctypes.CDLL(None)
                    cand = getattr(libc, 'malloc_trim', None)
                    if cand is not None:
                        cand.argtypes = [ctypes.c_size_t]
                        cand.restype = ctypes.c_int
                        _LIBC_MALLOC_TRIM = cand
                    else:
                        _LIBC_MALLOC_TRIM = False
                fn = _LIBC_MALLOC_TRIM
        if callable(fn):
            fn(0)
    except Exception:
        with _HEIF_LOCK:
            _LIBC_MALLOC_TRIM = False


def _iter_isobmff_boxes(buf: bytes, start: int, end: int, *, allow_truncated_types: frozenset[bytes] = frozenset()):
    """Safely iterate (box_type, payload_start, box_end) inside an ISOBMFF slice."""
    off = start
    while off + 8 <= end:
        sz = int.from_bytes(buf[off:off + 4], 'big')
        btype = buf[off + 4:off + 8]
        if sz == 1:
            if off + 16 > end:
                break
            sz = int.from_bytes(buf[off + 8:off + 16], 'big')
            hdr = 16
        elif sz == 0:
            sz = end - off
            hdr = 8
        else:
            hdr = 8
        if sz < hdr:
            break
        box_end = off + sz
        if box_end > end:
            if btype in allow_truncated_types:
                yield btype, off + hdr, end
            break
        yield btype, off + hdr, box_end
        off = box_end


def _extract_isobmff_exif_from_meta(
    raw: bytes,
    meta_start: int,
    meta_end: int,
    pitm: int,
) -> str:
    """Resolve the exact Exif item via `iinf` + `iref(cdsc)` + `iloc` (+ `idat`) within a <=128 KB HEIC prefix."""
    n = len(raw)
    exif_ids: list[int] = []
    cdsc_for_pitm: set[int] = set()
    idat_range: tuple[int, int] | None = None
    iloc_range: tuple[int, int] | None = None

    for btype, p0, p1 in _iter_isobmff_boxes(raw, meta_start, meta_end, allow_truncated_types=frozenset({b'idat'})):
        if btype == b'iinf' and p0 + 6 <= p1:
            ver = raw[p0]
            cur = p0 + (6 if ver == 0 else 8)
            if cur <= p1:
                for sub_t, s0, s1 in _iter_isobmff_boxes(raw, cur, p1):
                    if sub_t != b'infe' or s0 + 12 > s1:
                        continue
                    iv = raw[s0]
                    if iv == 2 and s0 + 12 <= s1:
                        iid = int.from_bytes(raw[s0 + 4:s0 + 6], 'big')
                        itype = raw[s0 + 8:s0 + 12]
                        if itype == b'Exif':
                            exif_ids.append(iid)
                    elif iv == 3 and s0 + 14 <= s1:
                        iid = int.from_bytes(raw[s0 + 4:s0 + 8], 'big')
                        itype = raw[s0 + 10:s0 + 14]
                        if itype == b'Exif':
                            exif_ids.append(iid)
        elif btype == b'iref' and p0 + 4 <= p1:
            ver = raw[p0]
            id_sz = 2 if ver == 0 else 4
            for sub_t, s0, s1 in _iter_isobmff_boxes(raw, p0 + 4, p1):
                if sub_t != b'cdsc' or s0 + id_sz + 2 > s1:
                    continue
                from_id = int.from_bytes(raw[s0:s0 + id_sz], 'big')
                rcnt = int.from_bytes(raw[s0 + id_sz:s0 + id_sz + 2], 'big')
                rcur = s0 + id_sz + 2
                for _ in range(min(rcnt, 64)):
                    if rcur + id_sz > s1:
                        break
                    to_id = int.from_bytes(raw[rcur:rcur + id_sz], 'big')
                    rcur += id_sz
                    if to_id == pitm:
                        cdsc_for_pitm.add(from_id)
        elif btype == b'idat':
            idat_range = (p0, p1)
        elif btype == b'iloc' and p0 + 8 <= p1:
            iloc_range = (p0, p1)

    if not exif_ids or iloc_range is None:
        return ''
    # Prioritize Exif items explicitly describing the primary image (`cdsc -> pitm`)
    ordered_exif = [i for i in exif_ids if i in cdsc_for_pitm] + [i for i in exif_ids if i not in cdsc_for_pitm]
    wanted = set(ordered_exif)

    p0, p1 = iloc_range
    ver = raw[p0]
    if ver not in (0, 1, 2) or p0 + 8 > p1:
        return ''
    off_sz = (raw[p0 + 4] >> 4) & 0x0F
    len_sz = raw[p0 + 4] & 0x0F
    base_sz = (raw[p0 + 5] >> 4) & 0x0F
    idx_sz = (raw[p0 + 5] & 0x0F) if ver in (1, 2) else 0
    if any(x not in (0, 4, 8) for x in (off_sz, len_sz, base_sz, idx_sz)):
        return ''
    if ver < 2:
        icnt = int.from_bytes(raw[p0 + 6:p0 + 8], 'big')
        cur = p0 + 8
        id_sz = 2
    else:
        if p0 + 10 > p1:
            return ''
        icnt = int.from_bytes(raw[p0 + 6:p0 + 10], 'big')
        cur = p0 + 10
        id_sz = 4

    blobs: dict[int, bytes] = {}
    for _ in range(min(icnt, 4096)):
        if cur + id_sz > p1:
            break
        iid = int.from_bytes(raw[cur:cur + id_sz], 'big')
        cur += id_sz
        cm = 0
        if ver in (1, 2):
            if cur + 2 > p1:
                break
            cm = raw[cur + 1] & 0x0F
            cur += 2
        if cur + 2 + base_sz + 2 > p1:
            break
        dref = int.from_bytes(raw[cur:cur + 2], 'big')
        cur += 2
        base_off = int.from_bytes(raw[cur:cur + base_sz], 'big') if base_sz else 0
        cur += base_sz
        ecnt = int.from_bytes(raw[cur:cur + 2], 'big')
        cur += 2
        ent_sz = idx_sz + off_sz + len_sz
        next_cur = cur + ecnt * ent_sz
        if next_cur > p1:
            break
        if iid in wanted and dref == 0 and cm in (0, 1) and 0 < ecnt <= 64:
            parts = bytearray()
            ok = True
            for _e in range(ecnt):
                cur += idx_sz
                e_off = int.from_bytes(raw[cur:cur + off_sz], 'big') if off_sz else 0
                cur += off_sz
                e_len = int.from_bytes(raw[cur:cur + len_sz], 'big') if len_sz else 0
                cur += len_sz
                if not ok:
                    continue
                if e_len <= 0 or (len(parts) + e_len) > 512 * 1024:
                    ok = False
                    continue
                if cm == 0:
                    s_pos = base_off + e_off
                    if s_pos < 0 or s_pos + e_len > n:
                        ok = False
                        continue
                    parts.extend(raw[s_pos:s_pos + e_len])
                else:
                    if idat_range is None:
                        ok = False
                        continue
                    s_pos = idat_range[0] + base_off + e_off
                    if s_pos < idat_range[0] or s_pos + e_len > idat_range[1]:
                        ok = False
                        continue
                    parts.extend(raw[s_pos:s_pos + e_len])
            if ok and parts:
                blobs[iid] = bytes(parts)
        cur = next_cur

    for iid in ordered_exif:
        blob = blobs.get(iid)
        if blob:
            dt = _extract_heif_exif_date(blob)
            if dt:
                return dt
    return ''


def _probe_heif_isobmff_meta(head_bytes: bytes | bytearray | memoryview) -> tuple[int, int, str] | None:
    """Pure-Python ISO/IEC 23008-12 `meta` parser (`pitm` + `iprp`/`ipco`/`ipma` + `iinf`/`iloc` Exif) for truncated <=128 KB HEIC prefixes."""
    raw = bytes(head_bytes)
    n = len(raw)
    if n < 24 or raw[4:8] != b'ftyp':
        return None
    meta_range: tuple[int, int] | None = None
    for btype, p0, p1 in _iter_isobmff_boxes(raw, 0, n, allow_truncated_types=frozenset({b'meta'})):
        if btype == b'meta' and p0 + 4 <= p1:
            meta_range = (p0 + 4, p1)  # skip 4-byte FullBox version+flags
            break
    if meta_range is None:
        return None

    pitm: int | None = None
    ipco_props: list[tuple[bytes, int, int]] = []
    ipma_ranges: list[tuple[int, int]] = []
    for btype, p0, p1 in _iter_isobmff_boxes(raw, meta_range[0], meta_range[1]):
        if btype == b'pitm' and p0 + 6 <= p1:
            ver = raw[p0]
            if ver == 0 and p0 + 6 <= p1:
                pitm = int.from_bytes(raw[p0 + 4:p0 + 6], 'big')
            elif ver >= 1 and p0 + 8 <= p1:
                pitm = int.from_bytes(raw[p0 + 4:p0 + 8], 'big')
        elif btype == b'iprp':
            for sub_t, s0, s1 in _iter_isobmff_boxes(raw, p0, p1):
                if sub_t == b'ipco':
                    for pt, q0, q1 in _iter_isobmff_boxes(raw, s0, s1):
                        ipco_props.append((pt, q0, q1))
                elif sub_t == b'ipma':
                    ipma_ranges.append((s0, s1))

    if pitm is None or not ipco_props or not ipma_ranges:
        return None

    # Require explicit `ipma` binding for `pitm`; never guess from tile/thumbnail properties!
    prim_indices: list[int] = []
    for s0, s1 in ipma_ranges:
        if s0 + 8 > s1:
            continue
        ver = raw[s0]
        flags = int.from_bytes(raw[s0 + 1:s0 + 4], 'big')
        cnt = int.from_bytes(raw[s0 + 4:s0 + 8], 'big')
        cur = s0 + 8
        for _ in range(min(cnt, 4096)):
            id_sz = 2 if ver < 1 else 4
            if cur + id_sz + 1 > s1:
                break
            item_id = int.from_bytes(raw[cur:cur + id_sz], 'big')
            cur += id_sz
            acnt = raw[cur]
            cur += 1
            step = 2 if (flags & 1) else 1
            if cur + acnt * step > s1:
                break
            if item_id == pitm:
                for _a in range(acnt):
                    val = int.from_bytes(raw[cur:cur + step], 'big')
                    idx = (val & 0x7FFF) if step == 2 else (val & 0x7F)
                    if idx > 0:
                        prim_indices.append(idx)
                    cur += step
            else:
                cur += acnt * step

    if not prim_indices:
        return None

    # Pass 1: descriptive `ispe` (initial reconstructed width x height)
    w = h = 0
    for idx in prim_indices:
        if not (1 <= idx <= len(ipco_props)):
            continue
        pt, q0, q1 = ipco_props[idx - 1]
        if pt == b'ispe' and q0 + 12 <= q1:
            w = int.from_bytes(raw[q0 + 4:q0 + 8], 'big')
            h = int.from_bytes(raw[q0 + 8:q0 + 12], 'big')
    if w <= 0 or h <= 0 or w > _HEIF_MAX_DIM or h > _HEIF_MAX_DIM:
        return None

    # Pass 2: transformative properties (`clap`, `irot`) applied sequentially in `ipma` association order
    for idx in prim_indices:
        if not (1 <= idx <= len(ipco_props)):
            continue
        pt, q0, q1 = ipco_props[idx - 1]
        if pt == b'clap' and q0 + 32 <= q1:
            wn = int.from_bytes(raw[q0:q0 + 4], 'big')
            wd = int.from_bytes(raw[q0 + 4:q0 + 8], 'big')
            hn = int.from_bytes(raw[q0 + 8:q0 + 12], 'big')
            hd = int.from_bytes(raw[q0 + 12:q0 + 16], 'big')
            if wd > 0 and hd > 0 and wn > 0 and hn > 0:
                cw = int(round(wn / float(wd)))
                ch = int(round(hn / float(hd)))
                if 0 < cw <= w and 0 < ch <= h:
                    w, h = cw, ch
        elif pt == b'irot' and q0 + 1 <= q1:
            if (raw[q0] & 0x03) in (1, 3):  # 90° / 270° CCW rotation swaps display width & height
                w, h = h, w

    taken_at = _extract_isobmff_exif_from_meta(raw, meta_range[0], meta_range[1], pitm)
    return w, h, taken_at


def _pin_ctypes_buffer(data: bytes | bytearray | memoryview) -> tuple[Any, int, Any]:
    """Convert bytes/bytearray/memoryview into a ctypes c_void_p-compatible arg while keeping backing memory pinned."""
    if isinstance(data, bytes):
        return data, len(data), data
    if isinstance(data, memoryview):
        if data.format != 'B':
            data = data.cast('B')
        if data.readonly and data.c_contiguous and isinstance(data.obj, bytes) and data.nbytes == len(data.obj):
            return data.obj, len(data.obj), data.obj
        n = data.nbytes
    else:
        n = len(data)
    if isinstance(data, (bytearray, memoryview)):
        try:
            arr = (ctypes.c_ubyte * n).from_buffer(data)
            return ctypes.c_void_p(ctypes.addressof(arr)), n, (arr, data)
        except (TypeError, ValueError, BufferError):
            pass
    b = bytes(data)
    return b, len(b), b


class _LibHeifBackend:
    """Zero-subprocess, zero-copy-resize ctypes wrapper around Ubuntu's system libheif.so.1."""

    kind = 'libheif'

    def __init__(self, lib: ctypes.CDLL):
        self.lib = lib
        inited = False
        try:
            if hasattr(lib, 'heif_deinit'):
                lib.heif_deinit.argtypes = []
                lib.heif_deinit.restype = None
            if hasattr(lib, 'heif_init'):
                lib.heif_init.argtypes = [ctypes.c_void_p]
                lib.heif_init.restype = _HeifError
                err = lib.heif_init(None)
                if err.code != 0:
                    raise RuntimeError(f'heif_init failed: {err.code}')
                inited = True
            lib.heif_have_decoder_for_format.argtypes = [ctypes.c_int]
            lib.heif_have_decoder_for_format.restype = ctypes.c_int
            if not lib.heif_have_decoder_for_format(1):  # 1 = heif_compression_HEVC
                raise RuntimeError('libheif installed without HEVC decoder plugin (libheif-plugin-libde265)')

            lib.heif_context_alloc.restype = ctypes.c_void_p
            lib.heif_context_free.argtypes = [ctypes.c_void_p]
            if hasattr(lib, 'heif_context_set_maximum_image_size_limit'):
                lib.heif_context_set_maximum_image_size_limit.argtypes = [ctypes.c_void_p, ctypes.c_int]
            if hasattr(lib, 'heif_context_set_max_decoding_threads'):
                lib.heif_context_set_max_decoding_threads.argtypes = [ctypes.c_void_p, ctypes.c_int]
            lib.heif_context_read_from_memory_without_copy.argtypes = [
                ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p,
            ]
            lib.heif_context_read_from_memory_without_copy.restype = _HeifError
            lib.heif_context_get_primary_image_handle.argtypes = [
                ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
            ]
            lib.heif_context_get_primary_image_handle.restype = _HeifError
            lib.heif_image_handle_release.argtypes = [ctypes.c_void_p]
            lib.heif_image_handle_get_width.argtypes = [ctypes.c_void_p]
            lib.heif_image_handle_get_width.restype = ctypes.c_int
            lib.heif_image_handle_get_height.argtypes = [ctypes.c_void_p]
            lib.heif_image_handle_get_height.restype = ctypes.c_int
            if hasattr(lib, 'heif_image_handle_get_ispe_width'):
                lib.heif_image_handle_get_ispe_width.argtypes = [ctypes.c_void_p]
                lib.heif_image_handle_get_ispe_width.restype = ctypes.c_int
            if hasattr(lib, 'heif_image_handle_get_ispe_height'):
                lib.heif_image_handle_get_ispe_height.argtypes = [ctypes.c_void_p]
                lib.heif_image_handle_get_ispe_height.restype = ctypes.c_int
            lib.heif_image_handle_has_alpha_channel.argtypes = [ctypes.c_void_p]
            lib.heif_image_handle_has_alpha_channel.restype = ctypes.c_int
            lib.heif_image_handle_get_number_of_thumbnails.argtypes = [ctypes.c_void_p]
            lib.heif_image_handle_get_number_of_thumbnails.restype = ctypes.c_int
            lib.heif_image_handle_get_list_of_thumbnail_IDs.argtypes = [
                ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32), ctypes.c_int,
            ]
            lib.heif_image_handle_get_list_of_thumbnail_IDs.restype = ctypes.c_int
            lib.heif_image_handle_get_thumbnail.argtypes = [
                ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p),
            ]
            lib.heif_image_handle_get_thumbnail.restype = _HeifError
            lib.heif_image_handle_get_list_of_metadata_block_IDs.argtypes = [
                ctypes.c_void_p, ctypes.c_char_p, ctypes.POINTER(ctypes.c_uint32), ctypes.c_int,
            ]
            lib.heif_image_handle_get_list_of_metadata_block_IDs.restype = ctypes.c_int
            lib.heif_image_handle_get_metadata_size.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
            lib.heif_image_handle_get_metadata_size.restype = ctypes.c_size_t
            lib.heif_image_handle_get_metadata.argtypes = [
                ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p,
            ]
            lib.heif_image_handle_get_metadata.restype = _HeifError
            lib.heif_decode_image.argtypes = [
                ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
                ctypes.c_int, ctypes.c_int, ctypes.c_void_p,
            ]
            lib.heif_decode_image.restype = _HeifError
            lib.heif_image_release.argtypes = [ctypes.c_void_p]
            lib.heif_image_get_width.argtypes = [ctypes.c_void_p, ctypes.c_int]
            lib.heif_image_get_width.restype = ctypes.c_int
            lib.heif_image_get_height.argtypes = [ctypes.c_void_p, ctypes.c_int]
            lib.heif_image_get_height.restype = ctypes.c_int
            lib.heif_image_get_plane_readonly.argtypes = [
                ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_int),
            ]
            lib.heif_image_get_plane_readonly.restype = ctypes.c_void_p
        except Exception:
            if inited and hasattr(lib, 'heif_deinit'):
                with contextlib.suppress(Exception):
                    lib.heif_deinit()
            raise

    def _read_exif_date(self, handle: ctypes.c_void_p) -> str:
        lib = self.lib
        mids = (ctypes.c_uint32 * 4)()
        try:
            n_ex = int(lib.heif_image_handle_get_list_of_metadata_block_IDs(handle, b'Exif', mids, 4))
            for idx in range(min(4, max(0, n_ex))):
                sz = int(lib.heif_image_handle_get_metadata_size(handle, mids[idx]))
                if sz <= 8 or sz > 512 * 1024:
                    continue
                buf = (ctypes.c_ubyte * sz)()
                err = lib.heif_image_handle_get_metadata(handle, mids[idx], buf)
                if err.code != 0:
                    continue
                dt = _extract_heif_exif_date(bytes(buf))
                if dt:
                    return dt
            return ''
        except Exception:
            return ''

    def probe_header(self, head_bytes: bytes | bytearray | memoryview) -> tuple[int, int, str] | None:
        lib = self.lib
        ctx = lib.heif_context_alloc()
        if ctx:
            handle = ctypes.c_void_p()
            ptr_arg, ptr_len, _buf_keep = _pin_ctypes_buffer(head_bytes)
            try:
                if hasattr(lib, 'heif_context_set_maximum_image_size_limit'):
                    lib.heif_context_set_maximum_image_size_limit(ctx, _HEIF_MAX_DIM)
                err = lib.heif_context_read_from_memory_without_copy(ctx, ptr_arg, ptr_len, None)
                if err.code == 0:
                    err = lib.heif_context_get_primary_image_handle(ctx, ctypes.byref(handle))
                    if err.code == 0 and handle.value:
                        w = int(lib.heif_image_handle_get_width(handle))
                        h = int(lib.heif_image_handle_get_height(handle))
                        if 0 < w <= _HEIF_MAX_DIM and 0 < h <= _HEIF_MAX_DIM:
                            taken_at = self._read_exif_date(handle)
                            return w, h, taken_at
            finally:
                if handle.value:
                    lib.heif_image_handle_release(handle)
                lib.heif_context_free(ctx)
                del _buf_keep
        # Truncated <=128 KB prefix of a larger HEIC: parse ISO 23008-12 `meta` (`ispe`/`irot`/`clap` + `iloc` Exif) in pure Python!
        return _probe_heif_isobmff_meta(head_bytes)

    def decode(
        self,
        raw_bytes: bytes | bytearray | memoryview,
        *,
        thumb_only: bool = False,
        resamp: Any = None,
        max_threads: int = 2,
    ) -> tuple[Any, str, int, int]:
        """Decode HEIC into an already screen/thumb-sized owned Pillow RGB/RGBA image + (taken_at, prim_w, prim_h)."""
        lib = self.lib
        if resamp is None:
            resamp = Image.Resampling.BILINEAR if thumb_only else Image.Resampling.LANCZOS
        ctx = lib.heif_context_alloc()
        if not ctx:
            raise PhotoError('无法初始化 HEIC 解码上下文', 500)
        handle = ctypes.c_void_p()
        th_handle = ctypes.c_void_p()
        img = ctypes.c_void_p()
        decoded_primary = False
        ptr_arg, ptr_len, _buf_keep = _pin_ctypes_buffer(raw_bytes)
        try:
            if hasattr(lib, 'heif_context_set_maximum_image_size_limit'):
                lib.heif_context_set_maximum_image_size_limit(ctx, _HEIF_MAX_DIM)
            if hasattr(lib, 'heif_context_set_max_decoding_threads'):
                lib.heif_context_set_max_decoding_threads(ctx, max(1, min(4, int(max_threads))))
            err = lib.heif_context_read_from_memory_without_copy(ctx, ptr_arg, ptr_len, None)
            if err.code != 0:
                msg = (err.message or b'').decode('utf-8', errors='replace') or f'code={err.code}'
                raise PhotoError(f'无法解析 HEIC 图片：{msg}', 415)
            err = lib.heif_context_get_primary_image_handle(ctx, ctypes.byref(handle))
            if err.code != 0 or not handle.value:
                msg = (err.message or b'').decode('utf-8', errors='replace') or f'code={err.code}'
                raise PhotoError(f'无法读取 HEIC 主图像：{msg}', 415)

            pw = int(lib.heif_image_handle_get_width(handle))
            ph = int(lib.heif_image_handle_get_height(handle))
            if pw <= 0 or ph <= 0:
                raise PhotoError('HEIC 图片尺寸无效', 415)
            ispe_w = int(lib.heif_image_handle_get_ispe_width(handle)) if hasattr(lib, 'heif_image_handle_get_ispe_width') else pw
            ispe_h = int(lib.heif_image_handle_get_ispe_height(handle)) if hasattr(lib, 'heif_image_handle_get_ispe_height') else ph
            prim_pix_ok = max(pw * ph, max(0, ispe_w) * max(0, ispe_h)) <= MAX_NON_JPEG_PIXELS
            taken_at = self._read_exif_date(handle)
            prim_ori = _orientation_of(pw, ph)
            prim_ratio = pw / float(ph)

            target_handle = handle
            if thumb_only:
                n_th = int(lib.heif_image_handle_get_number_of_thumbnails(handle))
                if n_th > 0:
                    tids = (ctypes.c_uint32 * 4)()
                    got_t = int(lib.heif_image_handle_get_list_of_thumbnail_IDs(handle, tids, 4))
                    best_rank: tuple[int, int] | None = None
                    for idx in range(min(4, max(0, got_t))):
                        cand_h = ctypes.c_void_p()
                        if lib.heif_image_handle_get_thumbnail(handle, tids[idx], ctypes.byref(cand_h)).code != 0 or not cand_h.value:
                            continue
                        adopted = False
                        try:
                            tw = int(lib.heif_image_handle_get_width(cand_h))
                            th = int(lib.heif_image_handle_get_height(cand_h))
                            t_iw = int(lib.heif_image_handle_get_ispe_width(cand_h)) if hasattr(lib, 'heif_image_handle_get_ispe_width') else tw
                            t_ih = int(lib.heif_image_handle_get_ispe_height(cand_h)) if hasattr(lib, 'heif_image_handle_get_ispe_height') else th
                            area = tw * th
                            if (
                                tw >= 120 and th >= 120
                                and area < pw * ph
                                and max(area, max(0, t_iw) * max(0, t_ih)) <= MAX_NON_JPEG_PIXELS
                            ):
                                t_ratio = tw / float(th)
                                ratio_diff = abs(t_ratio - prim_ratio) / max(prim_ratio, 1e-6)
                                if _orientation_of(tw, th) == prim_ori and ratio_diff <= 0.12:
                                    # Prefer smallest thumbnail >= THUMB_MAX_EDGE; else largest >= 120px
                                    cand_rank = (0, area) if max(tw, th) >= THUMB_MAX_EDGE else (1, -area)
                                    if best_rank is None or cand_rank < best_rank:
                                        if th_handle.value:
                                            lib.heif_image_handle_release(th_handle)
                                        th_handle = cand_h
                                        best_rank = cand_rank
                                        target_handle = th_handle
                                        adopted = True
                        finally:
                            if not adopted and cand_h.value:
                                lib.heif_image_handle_release(cand_h)

            if target_handle is handle and not prim_pix_ok:
                raise PhotoError(f'非 JPEG 图片像素过大（>{MAX_NON_JPEG_PIXELS // 1_000_000}MP），已拒绝以防内存溢出', 413)

            decoded_primary = (target_handle is handle)
            has_alpha = bool(lib.heif_image_handle_has_alpha_channel(target_handle))
            # Always decode to 4-bpp interleaved RGBA (chroma 11, auto-converts 10-bit HDR to 8-bit)
            # so Pillow's native 32-bit RGBX/RGBA frombuffer view is 100% zero-copy before resizing!
            err = lib.heif_decode_image(target_handle, ctypes.byref(img), 1, 11, None)
            if (err.code != 0 or not img.value) and target_handle is th_handle and prim_pix_ok:
                # Embedded thumbnail corrupt or non-HEVC codec -> fall back cleanly to primary image
                if img.value:
                    lib.heif_image_release(img)
                    img = ctypes.c_void_p()
                target_handle = handle
                decoded_primary = True
                has_alpha = bool(lib.heif_image_handle_has_alpha_channel(handle))
                err = lib.heif_decode_image(handle, ctypes.byref(img), 1, 11, None)
            if err.code != 0 or not img.value:
                msg = (err.message or b'').decode('utf-8', errors='replace') or f'code={err.code}'
                raise PhotoError(f'HEIC 解码失败：{msg}', 415)

            dw = int(lib.heif_image_get_width(img, 10))
            dh = int(lib.heif_image_get_height(img, 10))
            stride = ctypes.c_int(0)
            ptr = lib.heif_image_get_plane_readonly(img, 10, ctypes.byref(stride))
            if not ptr or dw <= 0 or dh <= 0 or stride.value < dw * 4 or stride.value > dw * 4 + 4096:
                raise PhotoError('HEIC 解码缓冲异常', 415)
            if dw * dh > MAX_NON_JPEG_PIXELS:
                raise PhotoError(f'非 JPEG 图片像素过大（>{MAX_NON_JPEG_PIXELS // 1_000_000}MP），已拒绝以防内存溢出', 413)

            view_mode = 'RGBA' if has_alpha else 'RGBX'
            view_buf = (ctypes.c_ubyte * (stride.value * dh)).from_address(ptr)
            view = Image.frombuffer(view_mode, (dw, dh), view_buf, 'raw', view_mode, stride.value, 1)
            try:
                if thumb_only:
                    max_w = max_h = THUMB_MAX_EDGE
                else:
                    max_w, max_h = (DISPLAY_MAX_LONG, DISPLAY_MAX_SHORT) if dw >= dh else (DISPLAY_MAX_SHORT, DISPLAY_MAX_LONG)
                if dw > max_w or dh > max_h:
                    sc = min(max_w / float(dw), max_h / float(dh))
                    nw = max(1, int(round(dw * sc)))
                    nh = max(1, int(round(dh * sc)))
                    out = view.resize((nw, nh), resamp)
                    if not has_alpha and out.mode != 'RGB':
                        try:
                            rgb_out = out.convert('RGB')
                        finally:
                            out.close()
                        out = rgb_out
                else:
                    out = view.copy() if has_alpha else view.convert('RGB')
            finally:
                with contextlib.suppress(Exception):
                    view.close()
                del view_buf
            return out, taken_at, pw, ph
        finally:
            if img.value:
                lib.heif_image_release(img)
            if th_handle.value:
                lib.heif_image_handle_release(th_handle)
            if handle.value:
                lib.heif_image_handle_release(handle)
            lib.heif_context_free(ctx)
            del _buf_keep
            if (not thumb_only) or decoded_primary:
                _malloc_trim_c_heap()


class _PillowHeifBackend:
    """Optional fallback when pillow-heif is installed (e.g. non-Linux dev hosts)."""

    kind = 'pillow_heif'

    def __init__(self, mod: Any):
        self.mod = mod

    def probe_header(self, head_bytes: bytes | bytearray | memoryview) -> tuple[int, int, str] | None:
        try:
            hf = self.mod.open_heif(io.BytesIO(head_bytes), convert_hdr_to_8bit=True)
            w, h = int(hf.size[0]), int(hf.size[1])
            if 0 < w <= _HEIF_MAX_DIM and 0 < h <= _HEIF_MAX_DIM:
                taken_at = ''
                raw_ex = (hf.info or {}).get('exif') if hasattr(hf, 'info') else None
                if isinstance(raw_ex, (bytes, bytearray)) and raw_ex:
                    taken_at = _extract_heif_exif_date(bytes(raw_ex))
                return w, h, taken_at
        except Exception:
            pass
        return _probe_heif_isobmff_meta(head_bytes)

    def decode(
        self,
        raw_bytes: bytes | bytearray | memoryview,
        *,
        thumb_only: bool = False,
        resamp: Any = None,
        max_threads: int = 2,
    ) -> tuple[Any, str, int, int]:
        try:
            hf = self.mod.open_heif(io.BytesIO(raw_bytes), convert_hdr_to_8bit=True)
            w, h = int(hf.size[0]), int(hf.size[1])
            if w <= 0 or h <= 0:
                raise PhotoError('HEIC 图片尺寸无效', 415)
            if w * h > MAX_NON_JPEG_PIXELS:
                raise PhotoError(f'非 JPEG 图片像素过大（>{MAX_NON_JPEG_PIXELS // 1_000_000}MP），已拒绝以防内存溢出', 413)
            taken_at = ''
            raw_ex = (hf.info or {}).get('exif') if hasattr(hf, 'info') else None
            if isinstance(raw_ex, (bytes, bytearray)) and raw_ex:
                taken_at = _extract_heif_exif_date(bytes(raw_ex))
            pil_im = hf.to_pillow()
            return pil_im, taken_at, w, h
        except PhotoError:
            raise
        except Exception as exc:
            raise PhotoError(f'HEIC 解码失败：{exc}', 415) from None


def _is_heif_bytes(data: bytes | bytearray | memoryview) -> bool:
    """Detect HEIC/HEIF ISOBMFF container magic (`ftyp` box with HEVC/HEIF brand, excluding AVIF/JXL/MP4)."""
    if not data or len(data) < 12:
        return False
    head = bytes(data[:512])
    if head[4:8] != b'ftyp':
        return False
    box_size = int.from_bytes(head[:4], 'big')
    if box_size != 0 and box_size < 12:
        return False
    end = len(head) if box_size == 0 else min(len(head), max(16, box_size))
    brands = [head[8:12].lower()]
    for off in range(16, end - 3, 4):
        brands.append(head[off:off + 4].lower())
    if any(b in _HEVC_HEIF_BRANDS for b in brands):
        return True
    if any(b in _NON_HEIC_BRANDS for b in brands):
        return False
    return any(b in _GENERIC_HEIF_BRANDS for b in brands)


def _extract_heif_exif_date(raw_exif: bytes) -> str:
    """Extract YYYY-MM-DD taken date from a HEIF Exif block (4-byte offset + optional Exif\\0\\0 + TIFF)."""
    if Image is None or not raw_exif or len(raw_exif) < 8:
        return ''
    candidates: list[bytes] = []
    if raw_exif[:4] in (b'II*\x00', b'MM\x00*'):
        candidates.append(raw_exif)
    elif raw_exif[:6] == b'Exif\x00\x00':
        candidates.append(raw_exif[6:])
    else:
        off = int.from_bytes(raw_exif[:4], 'big')
        if 0 <= off <= len(raw_exif) - 12:
            sub = raw_exif[4 + off:]
            if sub[:6] == b'Exif\x00\x00':
                sub = sub[6:]
            if len(sub) >= 8:
                candidates.append(sub)
    if not any(c[:4] in (b'II*\x00', b'MM\x00*') for c in candidates):
        for sig in (b'II*\x00', b'MM\x00*'):
            pos = raw_exif.find(sig, 0, min(len(raw_exif), 96))
            if pos >= 0:
                candidates.append(raw_exif[pos:])
                break
    for tiff in candidates:
        try:
            ex = Image.Exif()
            ex.load(tiff)
            dt = _extract_date_from_exif_obj(ex)
            if dt:
                return dt
        except Exception:
            continue
    return ''


def _get_heif_backend(*, force_reprobe: bool = False) -> Any:
    """Return active HEIC decoder backend (_LibHeifBackend or _PillowHeifBackend), or None."""
    global _HEIF_BACKEND, _HEIF_PROBE_AT
    now_m = time.monotonic()
    with _HEIF_LOCK:
        if _HEIF_BACKEND is not None:
            return _HEIF_BACKEND
        if not force_reprobe and _HEIF_PROBE_AT > 0 and (now_m - _HEIF_PROBE_AT) < _HEIF_REPROBE_SEC:
            return None
        _HEIF_PROBE_AT = now_m
        # 1. Preferred: system libheif.so.1 (Ubuntu libheif1 + libheif-plugin-libde265)
        # Check direct multiarch paths first to avoid spawning /sbin/ldconfig -p on missing-lib hosts.
        cands: list[str] = []
        for direct in ('/usr/lib/aarch64-linux-gnu/libheif.so.1', '/usr/lib/x86_64-linux-gnu/libheif.so.1'):
            if os.path.exists(direct):
                cands.append(direct)
        if not cands:
            if sys.platform.startswith('linux'):
                cands.append('libheif.so.1')
            else:
                found_lib = ctypes.util.find_library('heif')
                if found_lib:
                    cands.append(found_lib)
        for cand in cands:
            try:
                cdll = ctypes.CDLL(cand)
            except OSError:
                continue
            try:
                _HEIF_BACKEND = _LibHeifBackend(cdll)
                return _HEIF_BACKEND
            except Exception:
                # DSO loaded, but HEVC plugin (libheif-plugin-libde265) is missing; no point retrying aliases.
                break
        # 2. Optional fallback: pillow_heif Python wheel
        try:
            import pillow_heif  # type: ignore
            _HEIF_BACKEND = _PillowHeifBackend(pillow_heif)
            return _HEIF_BACKEND
        except Exception:
            return None


def is_heif_supported(*, force_reprobe: bool = False) -> bool:
    return _get_heif_backend(force_reprobe=force_reprobe) is not None


def _probe_heif_header_meta(head_bytes: bytes, fallback_name: str = '') -> dict[str, Any] | None:
    backend = _get_heif_backend()
    if backend is None:
        return None
    res = backend.probe_header(head_bytes)
    if res is None and getattr(backend, 'kind', '') != 'libheif':
        res = _probe_heif_isobmff_meta(head_bytes)
    if res is None:
        return None
    w, h, taken_at = res
    dw, dh = _scale_dims_to_display_box(w, h)
    if dw <= 0 or dh <= 0:
        return None
    ori = 'landscape' if dw > dh * 1.06 else ('portrait' if dh > dw * 1.06 else 'square')
    return {
        'w': dw,
        'h': dh,
        'orientation': ori,
        'bg_color': '#12151f',
        'taken_at': taken_at or _extract_date_from_name(fallback_name),
    }


def _probe_image_header_meta(head_bytes: bytes, fallback_name: str = '') -> dict[str, Any] | None:
    """Parse upright (w, h, orientation, taken_at) from the first <=128 KB of an image without decoding pixels."""
    if not head_bytes or len(head_bytes) < 16:
        return None
    if _is_heif_bytes(head_bytes):
        return _probe_heif_header_meta(head_bytes, fallback_name=fallback_name)
    w = h = 0
    ori_tag = 1
    taken_at = ''
    if Image is not None:
        try:
            with Image.open(io.BytesIO(head_bytes)) as src:
                w, h = int(src.width or 0), int(src.height or 0)
                fmt = (src.format or '').upper()
                if fmt == 'PNG':
                    # PngImageFile.getexif() calls load() on truncated streams, but pre-IDAT eXIf is already in src.info.
                    raw_ex = src.info.get('exif') if isinstance(src.info, dict) else None
                    if isinstance(raw_ex, (bytes, bytearray)) and raw_ex:
                        with contextlib.suppress(Exception):
                            ex = Image.Exif()
                            ex.load(raw_ex)
                            ori_tag = int(ex.get(274) or 1)
                            taken_at = _extract_date_from_exif_obj(ex)
                else:
                    with contextlib.suppress(Exception):
                        exif = src.getexif()
                        if exif:
                            ori_tag = int(exif.get(274) or 1)
                            taken_at = _extract_date_from_exif_obj(exif)
        except Exception:
            w = h = 0
    if w <= 0 or h <= 0:
        dims = _probe_webp_header_dims(head_bytes)
        if dims is not None:
            w, h = dims
    if w <= 0 or h <= 0:
        return None
    if ori_tag in (5, 6, 7, 8):
        w, h = h, w
    dw, dh = _scale_dims_to_display_box(w, h)
    ori = 'landscape' if dw > dh * 1.06 else ('portrait' if dh > dw * 1.06 else 'square')
    return {
        'w': dw,
        'h': dh,
        'orientation': ori,
        'bg_color': '#12151f',
        'taken_at': taken_at or _extract_date_from_name(fallback_name),
    }


def _fit_screen_box(im, resamp, *, in_place: bool = False):
    """Resize upright image to fit the screen's native long×short box (1280×800 or 800×1280)."""
    w, h = im.size
    max_w, max_h = (DISPLAY_MAX_LONG, DISPLAY_MAX_SHORT) if w >= h else (DISPLAY_MAX_SHORT, DISPLAY_MAX_LONG)
    out = im if in_place else im.copy()
    if w > max_w or h > max_h:
        out.thumbnail((max_w, max_h), resamp)
    return out


def _encode_display_webp(im, *, fast_stream: bool = False) -> bytes:
    if fast_stream:
        buf = io.BytesIO()
        im.save(buf, format='WEBP', quality=78, method=0)
        return buf.getvalue()
    best = b''
    for q in (80, 74, 68):
        buf = io.BytesIO()
        im.save(buf, format='WEBP', quality=q, method=4)
        best = buf.getvalue()
        if len(best) <= DISPLAY_TARGET_BYTES:
            return best
    return best


def _transcode_photo_bytes(
    raw_bytes: bytes | bytearray | memoryview,
    *,
    fast_stream: bool = False,
    thumb_only: bool = False,
    foreground: bool = False,
) -> tuple[bytes, bytes, int, int, str, str, str]:
    """Validate and transcode raw uploaded/synced bytes into (display_webp, thumb_webp, w, h, ori, bg, taken_at)."""
    if Image is None or ImageOps is None:
        raise PhotoError('系统缺少 Pillow 图像处理库', 500)
    if not raw_bytes or len(raw_bytes) < 16:
        raise PhotoError('图片文件为空或已损坏', 400)
    if len(raw_bytes) > MAX_RAW_UPLOAD_BYTES:
        raise PhotoError(f'单张图片不能超过 {MAX_RAW_UPLOAD_BYTES // (1024 * 1024)} MB', 413)
    target_edge = THUMB_MAX_EDGE if thumb_only else DISPLAY_MAX_LONG
    resamp = Image.Resampling.BILINEAR if fast_stream else Image.Resampling.LANCZOS
    webp_method = 0 if fast_stream else 4
    with _TRANSCODE_SEM:
        rgb = None
        prim_box_dims: tuple[int, int] | None = None
        try:
            if _is_heif_bytes(raw_bytes):
                backend = _get_heif_backend(force_reprobe=True)
                if backend is None:
                    raise PhotoError(
                        '本机尚未安装 HEIC 解码库（libheif1 / libheif-plugin-libde265），请到「维护与更新 → 环境体检」点击一键修复',
                        415,
                        cache_negative=False,
                    )
                dec_res = backend.decode(
                    raw_bytes,
                    thumb_only=thumb_only,
                    resamp=resamp,
                    max_threads=2 if (foreground or not fast_stream) else 1,
                )
                if len(dec_res) == 4:
                    src_heif, taken_at, prim_w, prim_h = dec_res
                    if prim_w > 0 and prim_h > 0:
                        prim_box_dims = _scale_dims_to_display_box(prim_w, prim_h)
                else:
                    src_heif, taken_at = dec_res[0], dec_res[1]
                try:
                    # libheif / pillow-heif already applied HEIF container irot/imir/clap transforms.
                    if thumb_only:
                        if src_heif.width > THUMB_MAX_EDGE or src_heif.height > THUMB_MAX_EDGE:
                            src_heif.thumbnail((THUMB_MAX_EDGE, THUMB_MAX_EDGE), resamp)
                    else:
                        mw, mh = (DISPLAY_MAX_LONG, DISPLAY_MAX_SHORT) if src_heif.width >= src_heif.height else (DISPLAY_MAX_SHORT, DISPLAY_MAX_LONG)
                        if src_heif.width > mw or src_heif.height > mh:
                            src_heif.thumbnail((mw, mh), resamp)
                    rgb = _to_rgb(src_heif)
                finally:
                    if src_heif is not rgb:
                        with contextlib.suppress(Exception):
                            src_heif.close()
            else:
                with Image.open(io.BytesIO(raw_bytes)) as src:
                    fmt = (src.format or '').upper()
                    pix = int(src.width) * int(src.height)
                    if fmt != 'JPEG' and pix > MAX_NON_JPEG_PIXELS:
                        raise PhotoError(f'非 JPEG 图片像素过大（>{MAX_NON_JPEG_PIXELS // 1_000_000}MP），已拒绝以防内存溢出', 413)
                    taken_at = _extract_taken_date(src)
                    if fmt == 'JPEG':
                        draft_edge = target_edge if fast_stream else (DISPLAY_MAX_LONG * 2)
                        with contextlib.suppress(Exception):
                            src.draft('RGB', (draft_edge, draft_edge))
                    src.load()
                    oriented = _apply_exif_orientation(src)
                    try:
                        # Downscale before alpha compositing / RGB conversion so high-res RGBA PNG/WebP never spikes RAM
                        if thumb_only:
                            if oriented.width > THUMB_MAX_EDGE or oriented.height > THUMB_MAX_EDGE:
                                oriented.thumbnail((THUMB_MAX_EDGE, THUMB_MAX_EDGE), resamp)
                        else:
                            mw, mh = (DISPLAY_MAX_LONG, DISPLAY_MAX_SHORT) if oriented.width >= oriented.height else (DISPLAY_MAX_SHORT, DISPLAY_MAX_LONG)
                            if oriented.width > mw or oriented.height > mh:
                                oriented.thumbnail((mw, mh), resamp)
                        rgb = _to_rgb(oriented)
                        if rgb is src:
                            rgb = rgb.copy()
                    finally:
                        if oriented is not src and oriented is not rgb:
                            with contextlib.suppress(Exception):
                                oriented.close()
        except PhotoError:
            raise
        except Exception as exc:
            raise PhotoError(f'无法解析图片格式（支持 JPG/PNG/WebP/HEIC/BMP/GIF）：{exc}', 415) from None

        try:
            bg_color = _dominant_bg_hex(rgb)
            if thumb_only:
                if rgb.width > THUMB_MAX_EDGE or rgb.height > THUMB_MAX_EDGE:
                    rgb.thumbnail((THUMB_MAX_EDGE, THUMB_MAX_EDGE), resamp)
                w, h = prim_box_dims if prim_box_dims else rgb.size
                ori = _orientation_of(w, h)
                thumb_buf = io.BytesIO()
                rgb.save(thumb_buf, format='WEBP', quality=72, method=webp_method)
                return b'', thumb_buf.getvalue(), w, h, ori, bg_color, taken_at

            disp = _fit_screen_box(rgb, resamp, in_place=True)
            w, h = disp.size
            ori = _orientation_of(w, h)
            disp_bytes = _encode_display_webp(disp, fast_stream=fast_stream)

            disp.thumbnail((THUMB_MAX_EDGE, THUMB_MAX_EDGE), resamp)
            thumb_buf = io.BytesIO()
            disp.save(thumb_buf, format='WEBP', quality=72, method=webp_method)
            thumb_bytes = thumb_buf.getvalue()
            return disp_bytes, thumb_bytes, w, h, ori, bg_color, taken_at
        finally:
            if rgb is not None:
                with contextlib.suppress(Exception):
                    rgb.close()


def _ensure_album_unlocked(data: dict[str, Any], album_id: str, fallback_name: str = '') -> str:
    aid = str(album_id or 'default').strip().lower()[:32]
    if not ALBUM_ID_RE.fullmatch(aid):
        return 'default'
    for a in data['albums']:
        if a['id'] == aid:
            return aid
    if aid == 'nas' or fallback_name:
        want_name = (fallback_name or 'NAS 相册').strip()[:24] or 'NAS 相册'
        for a in data['albums']:
            if a.get('name') == want_name:
                return a['id']
        if len(data['albums']) >= 20:
            return 'default'
        data['albums'].append({
            'id': aid,
            'name': want_name,
            'builtin': False,
            'created_at': int(time.time()),
        })
        return aid
    return 'default'


def ingest_photo_bytes(
    raw_bytes: bytes,
    *,
    filename: str = '',
    album: str = 'default',
    album_name: str = '',
    caption: str = '',
    source: str = 'upload',
    source_key: str = '',
    pinned_local: bool = False,
    require_existing_id: str = '',
    home_state: Path | None = None,
) -> dict[str, Any]:
    """Transcode and add one photo to the gallery index atomically."""
    root = photos_root(home_state)
    clean_name = re.sub(r'[\r\n\x00/\\]+', '_', str(filename or '').strip())[:80] or 'photo.webp'
    clean_cap = str(caption or '').strip()[:80]
    clean_sk = str(source_key or '').strip()[:320]
    req_id = str(require_existing_id or '').strip().lower()
    # Fast quota pre-check before expensive Pillow transcoding for genuinely new local entries
    pre_data = _read_index_unlocked(root)
    if req_id and not any(p['id'] == req_id for p in pre_data['photos']):
        raise PhotoError('目标照片已被删除，已跳过移入本地', 404)
    already_local = bool(clean_sk and any(p.get('source_key') == clean_sk and not p.get('remote_ref') for p in pre_data['photos']))
    if not already_local:
        pre_local_cnt = sum(1 for p in pre_data['photos'] if not p.get('remote_ref'))
        pre_used = sum(int(p.get('size_bytes') or 0) for p in pre_data['photos'] if not p.get('remote_ref'))
        if pre_local_cnt >= MAX_PHOTOS:
            raise PhotoError(f'相册已达上限（最多 {MAX_PHOTOS} 张），请先删除不需要的照片', 507)
        if pre_used >= MAX_TOTAL_BYTES:
            raise PhotoError(f'相框存储空间已达上限（{MAX_TOTAL_BYTES // (1024 * 1024)} MB）', 507)
    disp_bytes, thumb_bytes, w, h, ori, bg_color, taken_at = _transcode_photo_bytes(raw_bytes)
    total_new = len(disp_bytes) + len(thumb_bytes)

    with _index_lock(root):
        data = _read_index_unlocked(root)
        used = sum(int(p.get('size_bytes') or 0) for p in data['photos'] if not p.get('remote_ref'))
        local_cnt = sum(1 for p in data['photos'] if not p.get('remote_ref'))
        if req_id or clean_sk:
            for existing in data['photos']:
                matched = (existing['id'] == req_id) if req_id else (existing.get('source_key') == clean_sk)
                if matched:
                    if not existing.get('remote_ref'):
                        if pinned_local and not existing.get('pinned_local'):
                            existing['pinned_local'] = True
                            _write_index_unlocked(root, data)
                        return existing
                    # Converting a NAS stream entry into a local cached copy in-place
                    if local_cnt >= MAX_PHOTOS:
                        raise PhotoError(f'本地相册已达上限（最多 {MAX_PHOTOS} 张），请先删除不需要的照片', 507)
                    if used + total_new > MAX_TOTAL_BYTES:
                        raise PhotoError(f'相框存储空间已达上限（{MAX_TOTAL_BYTES // (1024 * 1024)} MB）', 507)
                    pid = existing['id']
                    disp_p = root / 'display' / f'{pid}.webp'
                    thumb_p = root / 'thumb' / f'{pid}.webp'
                    try:
                        _atomic_write_bytes(disp_p, disp_bytes)
                        _atomic_write_bytes(thumb_p, thumb_bytes)
                        existing['w'] = w
                        existing['h'] = h
                        existing['orientation'] = ori
                        existing['bg_color'] = bg_color
                        if taken_at and not existing.get('taken_at') and not existing.get('taken_at_cleared'):
                            existing['taken_at'] = taken_at
                        existing['source'] = str(source or 'upload')[:20]
                        existing['size_bytes'] = total_new
                        existing['remote_ref'] = ''
                        existing['remote_proto'] = ''
                        existing['pinned_local'] = bool(pinned_local)
                        existing['opt_v'] = 1
                        _write_index_unlocked(root, data)
                    except Exception:
                        for fp_rm in (disp_p, thumb_p):
                            with contextlib.suppress(OSError):
                                fp_rm.unlink()
                        raise
                    _evict_ram_ids({pid})
                    _prune_meta_cache(root, {pid})
                    return existing
            if req_id:
                raise PhotoError('目标照片已被删除，已跳过移入本地', 404)
        if local_cnt >= MAX_PHOTOS:
            raise PhotoError(f'相册已达上限（最多 {MAX_PHOTOS} 张），请先删除不需要的照片', 507)
        if used + total_new > MAX_TOTAL_BYTES:
            raise PhotoError(f'相框存储空间已达上限（{MAX_TOTAL_BYTES // (1024 * 1024)} MB）', 507)

        eff_album = _ensure_album_unlocked(
            data, album, fallback_name=(album_name.strip()[:24] if album_name else ('NAS 相册' if album == 'nas' else ''))
        )
        existing_ids = {p['id'] for p in data['photos']}
        pid = secrets.token_hex(6)
        while pid in existing_ids:
            pid = secrets.token_hex(6)

        disp_p = root / 'display' / f'{pid}.webp'
        thumb_p = root / 'thumb' / f'{pid}.webp'
        try:
            _atomic_write_bytes(disp_p, disp_bytes)
            _atomic_write_bytes(thumb_p, thumb_bytes)

            entry = {
                'id': pid,
                'album': eff_album,
                'name': clean_name,
                'caption': clean_cap,
                'taken_at': taken_at or _extract_date_from_name(clean_name),
                'uploaded_at': int(time.time()),
                'w': w,
                'h': h,
                'orientation': ori,
                'bg_color': bg_color,
                'favorite': False,
                'hidden': False,
                'source': str(source or 'upload')[:20],
                'source_key': clean_sk,
                'size_bytes': total_new,
                'remote_ref': '',
                'remote_proto': '',
                'pinned_local': bool(pinned_local),
                'opt_v': 1,
            }
            data['photos'].insert(0, entry)
            _write_index_unlocked(root, data)
        except Exception:
            for fp_rm in (disp_p, thumb_p):
                with contextlib.suppress(OSError):
                    fp_rm.unlink()
            raise
        return entry


def update_photos(ids: list[str], patch: dict[str, Any], home_state: Path | None = None) -> dict[str, Any]:
    if not isinstance(ids, list) or not ids:
        raise PhotoError('请选择至少一张照片')
    target_ids = {str(x).strip().lower() for x in ids if PHOTO_ID_RE.fullmatch(str(x or '').strip().lower())}
    if not target_ids:
        raise PhotoError('照片 ID 无效')
    if not isinstance(patch, dict):
        raise PhotoError('修改参数格式不对')

    root = photos_root(home_state)
    cleared_taken_ids: set[str] = set()
    with _index_lock(root):
        data = _read_index_unlocked(root)
        valid_albums = {a['id'] for a in data['albums']}
        changed = 0
        for p in data['photos']:
            if p['id'] not in target_ids:
                continue
            if 'caption' in patch:
                p['caption'] = str(patch.get('caption') or '').strip()[:80]
            if 'favorite' in patch:
                p['favorite'] = bool(patch.get('favorite'))
            if 'hidden' in patch:
                p['hidden'] = bool(patch.get('hidden'))
            if 'album' in patch:
                alb = str(patch.get('album') or '').strip().lower()
                if alb not in valid_albums:
                    raise PhotoError('目标相册不存在')
                p['album'] = alb
            if 'taken_at' in patch:
                raw_t = str(patch.get('taken_at') or '').strip()[:16]
                if not raw_t:
                    with _RAM_LOCK:
                        rm_taken = str((_RAM_META.get(p['id']) or {}).get('taken_at') or '')
                    had_taken = bool(p.get('taken_at') or (p.get('remote_ref') and rm_taken))
                    p['taken_at'] = ''
                    if had_taken or patch.get('clear_taken_at'):
                        p['taken_at_cleared'] = True
                        cleared_taken_ids.add(p['id'])
                else:
                    norm_t = raw_t.replace('/', '-').replace('.', '-')
                    m_d = re.fullmatch(r'(\d{4})-(\d{1,2})(?:-(\d{1,2}))?', norm_t)
                    if not m_d:
                        raise PhotoError('拍摄日期格式应为 YYYY-MM-DD（如 2026-08-15）')
                    yy, mm = int(m_d.group(1)), int(m_d.group(2))
                    dd = int(m_d.group(3)) if m_d.group(3) else None
                    if not (1970 <= yy <= 2100 and 1 <= mm <= 12 and (dd is None or 1 <= dd <= 31)):
                        raise PhotoError('拍摄日期超出有效范围')
                    p['taken_at'] = f'{yy:04d}-{mm:02d}-{dd:02d}' if dd is not None else f'{yy:04d}-{mm:02d}'
                    p['taken_at_cleared'] = False
            changed += 1
        if changed:
            _write_index_unlocked(root, data)
    if cleared_taken_ids:
        _clear_meta_taken_at(root, cleared_taken_ids)
    return {'ok': True, 'updated': changed, **list_library(home_state)}


def delete_photos(ids: list[str], home_state: Path | None = None) -> dict[str, Any]:
    if not isinstance(ids, list) or not ids:
        raise PhotoError('请选择要删除的照片')
    target_ids = {str(x).strip().lower() for x in ids if PHOTO_ID_RE.fullmatch(str(x or '').strip().lower())}
    if not target_ids:
        raise PhotoError('照片 ID 无效')

    root = photos_root(home_state)
    removed_ids: list[str] = []
    with _index_lock(root):
        data = _read_index_unlocked(root)
        kept = []
        for p in data['photos']:
            if p['id'] in target_ids:
                removed_ids.append(p['id'])
            else:
                kept.append(p)
        if removed_ids:
            data['photos'] = kept
            _write_index_unlocked(root, data)
    if removed_ids:
        for pid in removed_ids:
            for sub in ('display', 'thumb'):
                with contextlib.suppress(OSError):
                    (root / sub / f'{pid}.webp').unlink()
        rem_set = set(removed_ids)
        _evict_ram_ids(rem_set)
        _prune_meta_cache(root, rem_set)
    return {'ok': True, 'deleted': len(removed_ids), **list_library(home_state)}


def mutate_album(action: str, *, album_id: str = '', name: str = '', home_state: Path | None = None) -> dict[str, Any]:
    act = str(action or '').strip().lower()
    clean_name = str(name or '').strip()[:24]
    root = photos_root(home_state)
    extra_res: dict[str, Any]
    with _index_lock(root):
        data = _read_index_unlocked(root)
        if act == 'create':
            if not clean_name:
                raise PhotoError('请输入相册名称')
            if len(data['albums']) >= 20:
                raise PhotoError('最多创建 20 个相册')
            if any(a['name'] == clean_name for a in data['albums']):
                raise PhotoError(f'相册「{clean_name}」已存在')
            aid = 'alb_' + secrets.token_hex(4)
            data['albums'].append({
                'id': aid,
                'name': clean_name,
                'builtin': False,
                'created_at': int(time.time()),
            })
            _write_index_unlocked(root, data)
            extra_res = {'album_id': aid}
        elif act == 'rename':
            aid = str(album_id or '').strip().lower()
            if not clean_name:
                raise PhotoError('请输入新的相册名称')
            target = next((a for a in data['albums'] if a['id'] == aid), None)
            if target is None:
                raise PhotoError('未找到该相册', 404)
            if any(a['id'] != aid and a['name'] == clean_name for a in data['albums']):
                raise PhotoError(f'相册「{clean_name}」已存在')
            target['name'] = clean_name
            _write_index_unlocked(root, data)
            extra_res = {'album_id': aid}
        elif act == 'delete':
            aid = str(album_id or '').strip().lower()
            if aid == 'default':
                raise PhotoError('默认「家庭相册」不能删除')
            before = len(data['albums'])
            data['albums'] = [a for a in data['albums'] if a['id'] != aid]
            if len(data['albums']) == before:
                raise PhotoError('未找到该相册', 404)
            for p in data['photos']:
                if p['album'] == aid:
                    p['album'] = 'default'
            if data['settings']['active_album'] == aid:
                data['settings']['active_album'] = ''
            if data['nas'].get('album') == aid:
                data['nas']['album'] = 'nas'
            _write_index_unlocked(root, data)
            extra_res = {'deleted_album': aid}
        else:
            raise PhotoError('不支持的相册操作')
    return {'ok': True, **extra_res, **list_library(home_state)}


def update_settings(patch: dict[str, Any], home_state: Path | None = None) -> dict[str, Any]:
    if not isinstance(patch, dict):
        raise PhotoError('设置格式错误')
    root = photos_root(home_state)
    with _index_lock(root):
        data = _read_index_unlocked(root)
        merged = dict(data['settings'])
        for k in ('interval', 'order', 'fit_mode', 'active_album', 'show_clock', 'show_weather', 'show_caption', 'ken_burns', 'night_off'):
            if k in patch:
                merged[k] = patch[k]
        norm = _normalize_settings(merged)
        valid_albums = {a['id'] for a in data['albums']}
        if norm['active_album'] and norm['active_album'] != '__fav__' and norm['active_album'] not in valid_albums:
            raise PhotoError('选择的相册不存在')
        data['settings'] = norm
        _write_index_unlocked(root, data)
    return {'ok': True, **list_library(home_state)}


# ---- NAS / fnOS (WebDAV & SMB) Security Guard + Sync Engine ----

def _is_disallowed_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(ip.is_loopback or ip.is_unspecified or ip.is_link_local or ip.is_multicast)


def _assert_safe_nas_host(hostname: str) -> None:
    h = str(hostname or '').strip().strip('[]')
    if not h or any(c in h for c in (' ', '\t', '\r', '\n', '\x00', '/', '\\', '@', '?', '#')):
        raise PhotoError('NAS 主机地址格式无效')
    low = h.lower()
    if low in ('localhost', 'localhost.localdomain') or low.endswith('.localhost'):
        raise PhotoError('不允许连接本机回环地址', 400)
    try:
        ip = ipaddress.ip_address(h)
        if _is_disallowed_ip(ip):
            raise PhotoError('不允许连接回环或链路本地地址', 400)
        return
    except ValueError:
        pass
    # Hostname: resolve and verify none of its addresses are loopback / link-local
    try:
        infos = socket.getaddrinfo(h, None, proto=socket.IPPROTO_TCP)
    except OSError:
        return  # let actual connect report unreachable host cleanly
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0].split('%', 1)[0])
        except ValueError:
            continue
        if _is_disallowed_ip(ip):
            raise PhotoError('NAS 主机解析到了不允许的回环/本地地址', 400)


def _build_webdav_base_url(nas: dict[str, Any]) -> str:
    raw_host = str(nas.get('host') or '').strip()
    if not raw_host:
        raise PhotoError('请填写 WebDAV 服务器地址（如 http://192.168.50.10:5005）')
    if '://' not in raw_host:
        raw_host = 'http://' + raw_host
    try:
        sp = urllib.parse.urlsplit(raw_host)
        port = sp.port
    except ValueError:
        raise PhotoError('WebDAV 地址或端口号格式无效') from None
    if sp.scheme not in ('http', 'https') or not sp.hostname:
        raise PhotoError('WebDAV 地址必须以 http:// 或 https:// 开头')
    if sp.username or sp.password:
        raise PhotoError('请把账号和密码填在下方输入框，不要写在网址里')
    _assert_safe_nas_host(sp.hostname)
    base_path = urllib.parse.unquote(sp.path).rstrip('/')
    sub_path = str(nas.get('path') or '/').strip().replace('\\', '/')
    if sub_path and sub_path != '/':
        if not sub_path.startswith('/'):
            sub_path = '/' + sub_path
        full_path = base_path + sub_path
    else:
        full_path = base_path or '/'
    quoted_path = '/'.join(urllib.parse.quote(seg, safe='') for seg in full_path.split('/'))
    if not quoted_path.startswith('/'):
        quoted_path = '/' + quoted_path
    if not quoted_path.endswith('/'):
        quoted_path += '/'
    netloc = sp.hostname if ':' not in sp.hostname else f'[{sp.hostname}]'
    if port:
        netloc = f'{netloc}:{port}'
    return f'{sp.scheme}://{netloc}{quoted_path}'


_SMB_SKIP_DIRS = frozenset({
    '@eadir', '#recycle', '#snapshot', '@recycle', '$recycle.bin',
    'system volume information', '.trash', '.spotlight-v100', 'lost+found',
})
_SMB_INIT_MOD: Any = None


def _import_smbclient():
    """Load bundled pure-Python SMB2/3 client (smbprotocol/smbclient) from thinksmart_smb_vendor.zip."""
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
    os.environ.setdefault('SMB_EXPERIMENTAL_TRANSPORT_RECEIVE_TIMEOUT', '10')
    try:
        import smbclient  # type: ignore
        if hasattr(smbclient, 'ClientConfig'):
            with contextlib.suppress(Exception):
                smbclient.ClientConfig(skip_dfs=True, password='')
        for nm in ('smbprotocol', 'smbclient', 'spnego'):
            logging.getLogger(nm).setLevel(logging.CRITICAL)
        _SMB_INIT_MOD = smbclient
        return smbclient
    except ImportError as exc:
        raise PhotoError('系统缺少 SMB2/3 组件（thinksmart_smb_vendor.zip）', 500) from exc


def _parse_smb_target(nas: dict[str, Any]) -> tuple[str, int, str, list[str]]:
    """Parse and SSRF-validate SMB connection parameters into (host, port, share, sub_parts)."""
    raw_host = str(nas.get('host') or '').strip()
    if raw_host.lower().startswith('smb://'):
        raw_host = raw_host[6:]
    raw_host = raw_host.lstrip('\\/')
    if not raw_host:
        raise PhotoError('请填写 NAS 的局域网 IP 或主机名（如 192.168.1.20）')
    raw_host = raw_host.replace('\\', '/')
    inline_segs: list[str] = []
    if '/' in raw_host:
        host_part, rest = raw_host.split('/', 1)
        inline_segs = [s for s in rest.split('/') if s and s not in ('.', '..')]
    else:
        host_part = raw_host
    try:
        sp = urllib.parse.urlsplit('smb://' + host_part)
        raw_port = sp.port
    except ValueError:
        raise PhotoError('SMB 主机地址或端口无效') from None
    if not sp.hostname:
        raise PhotoError('SMB 主机地址无效')
    if sp.username is not None or sp.password is not None:
        raise PhotoError('请将账号和密码填在下方输入框，不要写在地址里')
    _assert_safe_nas_host(sp.hostname)
    port = int(raw_port or 445)
    if not (1 <= port <= 65535):
        raise PhotoError('SMB 端口号超出范围')

    share = str(nas.get('share') or '').strip().strip('/\\')
    extra_from_share: list[str] = []
    if not share and inline_segs:
        share = inline_segs[0]
        inline_segs = inline_segs[1:]
    if '/' in share or '\\' in share:
        parts = [s for s in share.replace('\\', '/').split('/') if s and s not in ('.', '..')]
        if len(parts) >= 2 and re.fullmatch(r'volume\d+', parts[0], re.I):
            # User pasted NAS local mount path like /volume1/photo -> extract share name
            share = parts[1]
            extra_from_share = parts[2:]
        else:
            raise PhotoError('SMB 共享名称只需填共享文件夹名（如 photo，不要填完整路径）')
    if not share:
        raise PhotoError('请填写 SMB 共享文件夹名（如 photo）')
    if any(c in share for c in ('\r', '\n', '\x00', '/', '\\')):
        raise PhotoError('SMB 共享名称包含非法字符')

    sub_raw = str(nas.get('path') or '/').strip().replace('\\', '/').strip('/')
    sub_parts = [s for s in (inline_segs + extra_from_share) if s and s not in ('.', '..')]
    if sub_raw:
        p_segs = [s for s in sub_raw.split('/') if s and s not in ('.', '..')]
        # If user pasted /volume1/<share>[/sub] into path, strip redundant /volumeN/<share> prefix
        if len(p_segs) >= 2 and re.fullmatch(r'volume\d+', p_segs[0], re.I) and p_segs[1].lower() == share.lower():
            p_segs = p_segs[2:]
        sub_parts.extend(p_segs)
    return sp.hostname, port, share, sub_parts


def _smb_unc(host: str, share: str, parts: list[str] | tuple[str, ...] = ()) -> str:
    segs = [share] + [p for p in parts if p]
    return '\\\\' + host + '\\' + '\\'.join(segs)


def _build_smb_url(nas: dict[str, Any], rel_path: str = '', *, is_dir: bool = True) -> str:
    host, port, share, sub_parts = _parse_smb_target(nas)
    segs = [share] + list(sub_parts)
    if rel_path:
        segs.extend(s for s in rel_path.replace('\\', '/').split('/') if s and s not in ('.', '..'))
    quoted = '/'.join(urllib.parse.quote(s, safe='') for s in segs)
    host_part = f'[{host}]' if ':' in host else host
    if port != 445:
        host_part = f'{host_part}:{port}'
    url = f'smb://{host_part}/{quoted}'
    if is_dir and not url.endswith('/'):
        url += '/'
    return url


def _webdav_headers(nas: dict[str, Any], extra: dict[str, str] | None = None) -> dict[str, str]:
    hdrs = {'User-Agent': 'ThinkSmart-PhotoFrame/1.0'}
    u = str(nas.get('username') or '')
    p = str(nas.get('password') or '')
    if u or p:
        tok = base64.b64encode(f'{u}:{p}'.encode('utf-8')).decode('ascii')
        hdrs['Authorization'] = f'Basic {tok}'
    if extra:
        hdrs.update(extra)
    return hdrs


def _natural_sort_key(text: str) -> tuple[tuple[int, Any], ...]:
    """Natural numeric sort key so '2026/12' > '2026/9' and 'IMG_10' > 'IMG_9'."""
    parts = _NATURAL_SPLIT_RE.split(str(text or '').lower())
    return tuple((0, int(tok)) if (tok.isascii() and tok.isdigit()) else (1, tok) for tok in parts if tok)


def _canonical_dav_path(raw_path: str, *, is_dir: bool = False) -> str:
    """Decode & cleanly re-encode WebDAV path segments (uppercase hex, NFC-safe)."""
    unq = urllib.parse.unquote(str(raw_path or '/'))
    segs = [urllib.parse.quote(seg, safe='') for seg in unq.split('/')]
    quoted = '/'.join(segs)
    if not quoted.startswith('/'):
        quoted = '/' + quoted
    if is_dir and not quoted.endswith('/'):
        quoted += '/'
    return quoted


def _canonical_dav_key(url: str) -> str:
    """Stable deduplication key for WebDAV URLs across percent-encoding/NFC/trailing-slash differences."""
    try:
        sp = urllib.parse.urlsplit(url)
        port = sp.port or (443 if sp.scheme == 'https' else 80)
        norm_p = unicodedata.normalize('NFC', urllib.parse.unquote(sp.path)).rstrip('/').lower()
        return f'{sp.scheme.lower()}://{(sp.hostname or "").lower()}:{port}{norm_p}'
    except ValueError:
        return str(url).rstrip('/').lower()


def _webdav_auth_key(nas: dict[str, Any]) -> tuple[str, str, bool]:
    return (
        str(nas.get('username') or ''),
        str(nas.get('password') or ''),
        bool(nas.get('tls_insecure')),
    )


class _WebDavSession:
    """Persistent HTTP/HTTPS Keep-Alive WebDAV connection pinned to one validated origin."""

    def __init__(self, nas: dict[str, Any]):
        self.nas = nas
        self._auth_key = _webdav_auth_key(nas)
        self._conn: http.client.HTTPConnection | None = None
        self._origin: tuple[str, str, int] | None = None
        self._ssl_ctx: ssl.SSLContext | None = None

    def _get_ssl_ctx(self) -> ssl.SSLContext:
        if self._ssl_ctx is None:
            ctx = ssl.create_default_context()
            if self.nas.get('tls_insecure'):
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
            self._ssl_ctx = ctx
        return self._ssl_ctx

    def close(self) -> None:
        if self._conn is not None:
            with contextlib.suppress(Exception):
                self._conn.close()
            self._conn = None
            self._origin = None

    def _open_conn(self, scheme: str, host: str, port: int, timeout: float) -> http.client.HTTPConnection:
        if scheme == 'https':
            return http.client.HTTPSConnection(host, port, timeout=timeout, context=self._get_ssl_ctx())
        return http.client.HTTPConnection(host, port, timeout=timeout)

    def request(
        self,
        method: str,
        url: str,
        *,
        body: bytes | None = None,
        extra_headers: dict[str, str] | None = None,
        timeout: float = 12.0,
        max_bytes: int = 8 * 1024 * 1024,
        partial_ok: bool = False,
    ) -> tuple[int, bytes, bool]:
        """Execute one direct (no-proxy, no-redirect) WebDAV HTTP call with 1x stale keep-alive retry.

        Returns (status_code, body_bytes, truncated_at_limit).
        """
        try:
            sp = urllib.parse.urlsplit(url)
            scheme = (sp.scheme or '').lower()
            host = sp.hostname or ''
            port = sp.port or (443 if scheme == 'https' else 80)
        except ValueError:
            raise PhotoError('WebDAV 地址格式无效', 400) from None
        if scheme not in ('http', 'https') or not host:
            raise PhotoError('WebDAV 地址格式无效', 400)
        target = sp.path or '/'
        if sp.query:
            target = f'{target}?{sp.query}'
        hdrs = _webdav_headers(self.nas, extra_headers)
        hdrs.setdefault('Connection', 'keep-alive')
        origin = (scheme, host.lower(), port)
        deadline = time.monotonic() + max(2.0, float(timeout))

        for attempt in range(2):
            if self._conn is None or self._origin != origin or self._conn.sock is None:
                self.close()
                self._conn = self._open_conn(scheme, host, port, max(2.0, deadline - time.monotonic()))
                self._origin = origin
                reused = False
            else:
                reused = True
                with contextlib.suppress(OSError):
                    self._conn.sock.settimeout(max(1.0, deadline - time.monotonic()))
            conn = self._conn
            try:
                conn.request(method, target, body=body, headers=hdrs)
                resp = conn.getresponse()
            except (
                http.client.RemoteDisconnected,
                http.client.BadStatusLine,
                http.client.CannotSendRequest,
                http.client.ResponseNotReady,
                BrokenPipeError,
                ConnectionResetError,
                ConnectionAbortedError,
                ssl.SSLEOFError,
                ssl.SSLZeroReturnError,
            ) as exc:
                self.close()
                if reused and attempt == 0 and time.monotonic() < deadline:
                    continue
                raise exc
            except Exception:
                self.close()
                raise

            code = int(resp.status)
            if 300 <= code < 400:
                self.close()
                hint = '（如改用 https://）' if code in (301, 308) else ''
                raise PhotoError(f'WebDAV 服务器返回了不安全的重定向 (HTTP {code})，请填写最终直连地址{hint}', 502)

            buf = bytearray()
            truncated = False
            closed_early = False
            try:
                read_step = 65536 if partial_ok else 128 * 1024
                while True:
                    rem_t = deadline - time.monotonic()
                    if rem_t <= 0:
                        raise TimeoutError('WebDAV 传输超时')
                    if conn.sock is not None:
                        with contextlib.suppress(OSError):
                            conn.sock.settimeout(max(0.5, rem_t))
                    want = min(read_step, max_bytes - len(buf)) if partial_ok else min(read_step, (max_bytes + 1) - len(buf))
                    if want <= 0:
                        if partial_ok:
                            if not resp.isclosed():
                                closed_early = True
                        else:
                            truncated = True
                        break
                    chunk = resp.read(want)
                    if not chunk:
                        break
                    buf.extend(chunk)
                    if not partial_ok and len(buf) > max_bytes:
                        truncated = True
                        closed_early = True
                        break
            except Exception:
                self.close()
                raise

            if resp.will_close or closed_early or truncated:
                self.close()
            return code, bytes(buf[:max_bytes]) if truncated else bytes(buf), truncated

        raise PhotoError('无法连接 WebDAV 服务器', 502)


@contextlib.contextmanager
def _webdav_session_ctx(nas: dict[str, Any]):
    prev = getattr(_WEBDAV_TL, 'session', None)
    if prev is not None and prev._auth_key == _webdav_auth_key(nas):
        yield prev
        return
    sess = _WebDavSession(nas)
    _WEBDAV_TL.session = sess
    try:
        yield sess
    finally:
        _WEBDAV_TL.session = prev
        sess.close()


def _webdav_request(
    method: str,
    url: str,
    nas: dict[str, Any],
    *,
    body: bytes | None = None,
    extra_headers: dict[str, str] | None = None,
    timeout: float = 12.0,
    max_bytes: int = 8 * 1024 * 1024,
    partial_ok: bool = False,
) -> tuple[int, bytes, bool]:
    sess = getattr(_WEBDAV_TL, 'session', None)
    if sess is not None and sess._auth_key == _webdav_auth_key(nas):
        return sess.request(
            method, url, body=body, extra_headers=extra_headers,
            timeout=timeout, max_bytes=max_bytes, partial_ok=partial_ok,
        )
    one_shot = _WebDavSession(nas)
    try:
        return one_shot.request(
            method, url, body=body, extra_headers=extra_headers,
            timeout=timeout, max_bytes=max_bytes, partial_ok=partial_ok,
        )
    finally:
        one_shot.close()


def _assert_safe_xml_bytes(raw: bytes) -> None:
    """Reject DOCTYPE / ENTITY / external refs across all XML encodings (UTF-8, UTF-16, UTF-32)."""
    def _reject(*_a):
        raise PhotoError('WebDAV XML 响应包含不允许的 DOCTYPE/ENTITY 声明', 502)

    parser = expat.ParserCreate()
    parser.StartDoctypeDeclHandler = _reject
    parser.EntityDeclHandler = _reject
    parser.UnparsedEntityDeclHandler = _reject
    parser.ExternalEntityRefHandler = lambda *_a: (_reject(), 0)[1]
    try:
        parser.Parse(raw, True)
    except PhotoError:
        raise
    except expat.ExpatError as exc:
        raise PhotoError(f'WebDAV 响应不是有效的 XML：{exc}', 502) from None


def _webdav_propfind(url: str, nas: dict[str, Any], timeout: float = 12.0) -> list[tuple[str, bool, str, int]]:
    """Return list of (full_url, is_dir, display_name, content_length) for direct children of a WebDAV folder."""
    body = (
        b'<?xml version="1.0" encoding="utf-8"?>'
        b'<d:propfind xmlns:d="DAV:"><d:prop><d:resourcetype/><d:getcontentlength/></d:prop></d:propfind>'
    )
    try:
        code, raw, truncated = _webdav_request(
            'PROPFIND',
            url,
            nas,
            body=body,
            extra_headers={'Depth': '1', 'Content-Type': 'application/xml; charset=utf-8'},
            timeout=timeout,
            max_bytes=8 * 1024 * 1024,
        )
    except PhotoError:
        raise
    except Exception as exc:
        raise PhotoError(f'无法连接 WebDAV 服务器：{exc}', 502) from None

    if code == 401:
        raise PhotoError('WebDAV 认证失败，请检查账号和密码', 401)
    if code == 403:
        raise PhotoError('WebDAV 无权访问该目录 (HTTP 403)', 403)
    if code == 404:
        raise PhotoError('WebDAV 目录不存在，请检查路径', 404)
    if code == 405:
        raise PhotoError('该地址不支持 WebDAV (HTTP 405)，请检查是否填错了 WebDAV 端口或路径', 502)
    if code != 207:
        if code == 200 and raw[:64].lstrip().lower().startswith((b'<!doctype html', b'<html')):
            raise PhotoError('目标地址返回了网页而非 WebDAV 服务，请检查 WebDAV 端口与路径', 502)
        if code >= 400:
            raise PhotoError(f'WebDAV 返回错误 HTTP {code}', 502)
    if truncated:
        raise PhotoError('WebDAV 单目录文件过多（XML 响应超过 8 MB），请将路径指向更细分的相册目录', 502)

    _assert_safe_xml_bytes(raw)

    try:
        root_xml = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise PhotoError(f'WebDAV 响应不是有效的 XML：{exc}', 502) from None

    try:
        base_sp = urllib.parse.urlsplit(url)
        base_scheme = base_sp.scheme.lower()
        base_host = (base_sp.hostname or '').lower()
        base_port = base_sp.port or (443 if base_scheme == 'https' else 80)
    except ValueError:
        raise PhotoError('WebDAV 地址格式无效', 400) from None
    base_segs = [s for s in unicodedata.normalize('NFC', urllib.parse.unquote(base_sp.path)).split('/') if s]
    base_segs_low = [s.lower() for s in base_segs]
    netloc = f'[{base_host}]' if ':' in base_host else base_host
    if (base_scheme == 'http' and base_port != 80) or (base_scheme == 'https' and base_port != 443):
        netloc = f'{netloc}:{base_port}'

    items: list[tuple[str, bool, str, int]] = []
    for resp_el in root_xml.iter():
        if not resp_el.tag.endswith('}response') and resp_el.tag != 'response':
            continue
        href = ''
        is_dir = False
        size_bytes = 0
        for child in resp_el.iter():
            tag = child.tag.rsplit('}', 1)[-1]
            if tag == 'href' and not href and child.text:
                href = child.text.strip()
            elif tag == 'collection':
                is_dir = True
            elif tag == 'getcontentlength' and child.text and not size_bytes:
                with contextlib.suppress(ValueError):
                    size_bytes = max(0, int(child.text.strip()))
        if not href:
            continue
        try:
            full_u = urllib.parse.urljoin(url, href)
            sp_u = urllib.parse.urlsplit(full_u)
            u_scheme = sp_u.scheme.lower()
            u_host = (sp_u.hostname or '').lower()
            u_port = sp_u.port or (443 if u_scheme == 'https' else 80)
        except ValueError:
            continue
        if u_host != base_host or u_scheme != base_scheme or u_port != base_port:
            continue
        cur_segs = [s for s in unicodedata.normalize('NFC', urllib.parse.unquote(sp_u.path)).split('/') if s]
        # Reject self and non-direct descendants (e.g. if a server ignored Depth: 1) safely across Unicode case folding
        if len(cur_segs) != len(base_segs) + 1:
            continue
        if base_segs and cur_segs[:-1] != base_segs and [s.lower() for s in cur_segs[:-1]] != base_segs_low:
            continue
        name = cur_segs[-1]
        if name.startswith('.'):
            continue
        low_nm = name.strip().lower()
        if not low_nm or low_nm in _SMB_SKIP_DIRS or low_nm in ('thumbs.db', '.@__thumb'):
            continue
        canon_path = _canonical_dav_path(sp_u.path, is_dir=is_dir)
        canon_u = f'{base_scheme}://{netloc}{canon_path}'
        items.append((canon_u, is_dir, name, size_bytes))
    return items


def _webdav_download(url: str, nas: dict[str, Any], timeout: float = 20.0) -> bytes:
    try:
        code, raw, truncated = _webdav_request(
            'GET', url, nas, timeout=timeout, max_bytes=MAX_RAW_UPLOAD_BYTES,
        )
    except PhotoError:
        raise
    except TimeoutError:
        raise PhotoError('WebDAV 下载超时，请稍候重试', 504) from None
    except Exception as exc:
        raise PhotoError(f'无法连接 WebDAV 服务器：{exc}', 502) from None
    if code == 401:
        raise PhotoError('WebDAV 认证失败，请检查账号和密码', 401)
    if code == 403:
        raise PhotoError('WebDAV 无权读取该照片 (HTTP 403)', 403)
    if code == 404:
        raise PhotoError('远程照片已不存在', 404)
    if code >= 400:
        raise PhotoError(f'WebDAV 下载失败 (HTTP {code})', 502)
    if truncated:
        raise PhotoError('远程图片过大，已跳过', 413)
    return raw


def _webdav_download_head(url: str, nas: dict[str, Any], max_bytes: int = HEADER_PROBE_BYTES, timeout: float = 8.0) -> bytes:
    """Download only the leading <=128 KB of a WebDAV image for fast orientation/EXIF probing."""
    cap = max(4096, min(262144, int(max_bytes)))
    try:
        code, raw, _trunc = _webdav_request(
            'GET', url, nas,
            extra_headers={'Range': f'bytes=0-{cap - 1}'},
            timeout=timeout,
            max_bytes=cap,
            partial_ok=True,
        )
    except PhotoError:
        raise
    except TimeoutError:
        raise PhotoError('WebDAV 读取超时', 504) from None
    except Exception as exc:
        raise PhotoError(f'无法连接 WebDAV 服务器：{exc}', 502) from None
    if code == 401:
        raise PhotoError('WebDAV 认证失败，请检查账号和密码', 401)
    if code == 403:
        raise PhotoError('WebDAV 无权读取该照片 (HTTP 403)', 403)
    if code == 404:
        raise PhotoError('远程照片已不存在', 404)
    if code == 416:
        return b''
    if code >= 400:
        raise PhotoError(f'WebDAV 读取失败 (HTTP {code})', 502)
    return raw


def _smb_nt_status(exc: BaseException) -> int:
    for name in ('ntstatus', 'status'):
        val = getattr(exc, name, None)
        if isinstance(val, int) and not isinstance(val, bool):
            return val
    return 0


def _smb_friendly_error(exc: BaseException, share: str = '') -> PhotoError:
    if isinstance(exc, PhotoError):
        return exc
    st = _smb_nt_status(exc)
    txt = str(exc)
    low = txt.lower()
    if st in (0xC000006D, 0xC000006E, 0xC0000072, 0xC0000022) or 'logon_failure' in low or 'access_denied' in low:
        return PhotoError('SMB 登录失败，请检查账号、密码或该账号对共享文件夹的读取权限', 401)
    if st == 0xC00000CC or 'bad_network_name' in low:
        return PhotoError(f'SMB 共享名「{share}」不存在，请填写共享文件夹名（如 photo，不要填 /volume1/photo）', 404)
    if st in (0xC0000034, 0xC000003A) or isinstance(exc, FileNotFoundError) or 'object_name_not_found' in low or 'object_path_not_found' in low:
        return PhotoError('SMB 子目录不存在；若照片就在共享根目录，请将子目录路径填为 /', 404)
    if isinstance(exc, (TimeoutError, socket.timeout)) or 'timed out' in low or 'timeout' in low:
        return PhotoError('连接 NAS SMB 超时，请检查局域网 IP、445 端口与 NAS 是否已开启 SMB2/SMB3', 502)
    if isinstance(exc, ConnectionRefusedError) or 'connection refused' in low:
        return PhotoError('NAS 拒绝了 445 端口连接，请在 NAS 设置中开启 SMB 服务', 502)
    return PhotoError(f'无法连接 SMB 共享：{txt[:160]}', 502)


def _smb_connect(smb: Any, nas: dict[str, Any], host: str, port: int, share: str, timeout: float, cache: dict) -> None:
    user = str(nas.get('username') or '').strip()
    pw = str(nas.get('password') or '') if user else ''
    session = smb.register_session(
        host,
        username=user or 'Guest',
        password=pw,
        port=port,
        connection_timeout=max(3.0, min(15.0, float(timeout))),
        connection_cache=cache,
        require_signing=bool(user),
    )
    if getattr(session, 'signing_key', None) is None:
        share_path = _smb_unc(host, share)
        share_low = share_path.lower()
        tct = getattr(session, 'tree_connect_table', None)
        already = False
        if isinstance(tct, dict):
            with contextlib.suppress(RuntimeError):
                already = any(str(getattr(t, 'share_name', '') or '').lower() == share_low for t in list(tct.values()))
        if not already:
            from smbprotocol.tree import TreeConnect  # type: ignore
            TreeConnect(session, share_path).connect(require_secure_negotiate=False)


def _new_scan_stats() -> dict[str, Any]:
    return {
        'dirs_scanned': 0,
        'max_depth_seen': 0,
        'depth_skipped_dirs': 0,
        'dir_cap_hit': False,
        'time_cap_hit': False,
        'item_cap_hit': False,
        'dir_errors': 0,
        'error_abort': False,
        'heic_skipped': 0,
        'oversized_skipped': 0,
        'truncated': False,
    }


def _format_scan_hints(
    stats: dict[str, Any],
    *,
    max_items: int,
    found_count: int,
    max_depth: int = NAS_SCAN_MAX_DEPTH,
    max_dirs: int = NAS_SCAN_MAX_DIRS,
    timeout_sec: float = NAS_SCAN_TIMEOUT_SEC,
) -> list[str]:
    """Turn raw NAS scan counters into clear, actionable Chinese hints when directories/photos were skipped."""
    hints: list[str] = []
    heic_skip = int(stats.get('heic_skipped') or 0)
    if heic_skip > 0:
        hints.append(f'跳过 {heic_skip} 张 HEIC/HEIF 照片：本机缺少 HEIC 解码库，请到「维护与更新 → 环境体检」点击一键修复')
    over_skip = int(stats.get('oversized_skipped') or 0)
    if over_skip > 0:
        hints.append(f'跳过 {over_skip} 张超过 {MAX_RAW_UPLOAD_BYTES // (1024 * 1024)} MB 的超大原图')
    depth_skip = int(stats.get('depth_skipped_dirs') or 0)
    if depth_skip > 0:
        hints.append(f'有 {depth_skip} 个超过 {max_depth} 层的更深子目录未扫描，建议将「照片目录路径」指向更具体的相册目录')
    if stats.get('dir_cap_hit'):
        hints.append(f'已达单次最多扫描 {max_dirs} 个目录上限，部分较旧目录未扫描（已优先扫描最新年份/子目录）')
    if stats.get('time_cap_hit'):
        hints.append(f'目录扫描超过 {int(timeout_sec)} 秒上限，部分目录未扫描，建议缩小「照片目录路径」范围')
    if stats.get('item_cap_hit'):
        hints.append(f'已达「最多纳管张数」（{max_items} 张）上限，仍有更多照片未收录，可按需调大上限')
    dir_err = int(stats.get('dir_errors') or 0)
    if stats.get('error_abort'):
        hints.append(f'因连续遇到多次目录读取失败（共 {dir_err} 个），已提前停止后续扫描，请检查 NAS 网络或目录权限')
    elif dir_err > 0:
        hints.append(f'有 {dir_err} 个子目录读取失败或无访问权限，已跳过')
    if found_count == 0 and not hints:
        dirs_n = int(stats.get('dirs_scanned') or 0)
        if dirs_n > 1:
            hints.append(f'已扫描 {dirs_n} 个目录（最深 {int(stats.get("max_depth_seen") or 0)} 层）但未发现支持的照片，请确认路径或文件格式')
        else:
            hints.append('当前目录未发现支持的照片（支持 JPG/PNG/WebP/HEIC 等），请检查「照片目录路径」是否正确')
    return hints


def _smb_scan_dir(
    smb: Any,
    unc_dir: str,
    rel_prefix: str,
    cache: dict,
    *,
    port: int = 445,
    max_depth: int | None = None,
    max_items: int = 300,
    max_dirs: int | None = None,
    timeout_sec: float | None = None,
    on_scan_progress: Callable[[int, int], None] | None = None,
) -> tuple[list[tuple[str, str, str, int]], int]:
    """Scan SMB folder via SMB2/3 scandir (zero-N+1 smb_info fast path, newest-first natural DFS up to 4 levels / 500 dirs).

    Returns ([(unc_path, rel_key, name, size)], top_dir_count).
    """
    eff_depth = NAS_SCAN_MAX_DEPTH if max_depth is None else max(0, int(max_depth))
    eff_max_dirs = NAS_SCAN_MAX_DIRS if max_dirs is None else max(1, int(max_dirs))
    eff_timeout = NAS_SCAN_TIMEOUT_SEC if timeout_sec is None else max(5.0, float(timeout_sec))
    heif_ok = is_heif_supported(force_reprobe=True)
    deadline = time.monotonic() + eff_timeout
    last_cb_t = 0.0
    consec_errs = 0

    stats = _new_scan_stats()
    _SCAN_STATS.value = stats
    _SCAN_TRUNCATED.value = False

    found: list[tuple[str, str, str, int]] = []
    stack: list[tuple[str, str, int]] = [(unc_dir, rel_prefix, 0)]
    seen_dirs: set[str] = {unc_dir.lower()}
    top_dir_cnt = 0

    while stack:
        if len(found) >= max_items:
            stats['item_cap_hit'] = True
            stats['truncated'] = True
            break
        if stats['dirs_scanned'] >= eff_max_dirs:
            stats['dir_cap_hit'] = True
            stats['truncated'] = True
            break
        if stats['dirs_scanned'] > 0 and time.monotonic() >= deadline:
            stats['time_cap_hit'] = True
            stats['truncated'] = True
            break

        cur_unc, cur_rel, depth = stack.pop()
        stats['dirs_scanned'] += 1
        if depth > stats['max_depth_seen']:
            stats['max_depth_seen'] = depth
        try:
            it_obj = smb.scandir(cur_unc, port=port, connection_cache=cache)
            if hasattr(it_obj, '__enter__'):
                with it_obj as it:
                    entries = list(it)
            else:
                entries = list(it_obj)
            consec_errs = 0
        except Exception:
            if depth == 0:
                raise
            stats['dir_errors'] += 1
            stats['truncated'] = True
            consec_errs += 1
            if consec_errs >= 5:
                stats['error_abort'] = True
                break
            continue

        child_dirs: list[tuple[str, str, str]] = []
        child_files: list[tuple[str, str, str, int]] = []
        for entry in entries:
            raw_name = str(getattr(entry, 'name', '') or '')
            trimmed = raw_name.strip()
            if not trimmed or trimmed in ('.', '..') or raw_name.startswith('.'):
                continue
            low = trimmed.lower()
            if low in _SMB_SKIP_DIRS or low == 'thumbs.db':
                continue
            # Fast path: use SMB FILE_ID_FULL_DIRECTORY_INFORMATION directly (0 extra round-trips & respects custom SMB port!)
            smb_info = getattr(entry, 'smb_info', None)
            if smb_info is not None:
                attrs = int(getattr(smb_info, 'file_attributes', 0) or 0)
                if attrs & 0x0400:  # FILE_ATTRIBUTE_REPARSE_POINT
                    continue
                is_d = bool(attrs & 0x0010)  # FILE_ATTRIBUTE_DIRECTORY
                size = max(0, int(getattr(smb_info, 'end_of_file', 0) or 0))
            else:
                try:
                    st = entry.stat(follow_symlinks=False)
                except Exception:
                    continue
                attrs = getattr(st, 'st_file_attributes', 0) or 0
                if attrs & 0x0400:  # FILE_ATTRIBUTE_REPARSE_POINT
                    continue
                is_d = stat.S_ISDIR(st.st_mode)
                size = max(0, int(getattr(st, 'st_size', 0) or 0))

            child_rel = f'{cur_rel}/{raw_name}' if cur_rel else raw_name
            child_unc = f'{cur_unc}\\{raw_name}'
            if is_d:
                if depth == 0:
                    top_dir_cnt += 1
                child_dirs.append((child_unc, child_rel, raw_name))
            else:
                ext = Path(raw_name).suffix.lower()
                if ext in BASE_IMAGE_EXTS or (ext in HEIF_IMAGE_EXTS and heif_ok):
                    if size > MAX_RAW_UPLOAD_BYTES:
                        stats['oversized_skipped'] += 1
                        continue
                    child_files.append((child_unc, child_rel, raw_name, size))
                elif ext in HEIF_IMAGE_EXTS:
                    stats['heic_skipped'] += 1
                    stats['truncated'] = True

        # Newest filenames first (natural numeric order) inside each directory
        child_files.sort(key=lambda it: _natural_sort_key(it[2]), reverse=True)
        for item in child_files:
            if len(found) >= max_items:
                stats['item_cap_hit'] = True
                stats['truncated'] = True
                break
            found.append(item)

        if stats['item_cap_hit']:
            break

        # Push subdirectories ascending in natural order onto LIFO stack -> pops newest year/month/day (e.g. 2026/12/16 > 2026/9/5) FIRST!
        child_dirs.sort(key=lambda it: _natural_sort_key(it[2]))
        for child_unc, child_rel, _nm in child_dirs:
            ck = child_unc.lower()
            if ck in seen_dirs:
                continue
            if depth < eff_depth:
                seen_dirs.add(ck)
                stack.append((child_unc, child_rel, depth + 1))
            elif eff_depth > 0:
                stats['depth_skipped_dirs'] += 1
                stats['truncated'] = True

        if on_scan_progress is not None:
            now_m = time.monotonic()
            if stats['dirs_scanned'] <= 3 or (now_m - last_cb_t) >= 0.8:
                last_cb_t = now_m
                with contextlib.suppress(Exception):
                    on_scan_progress(stats['dirs_scanned'], len(found))

    _SCAN_STATS.value = stats
    _SCAN_TRUNCATED.value = bool(stats['truncated'])
    return found[:max_items], top_dir_cnt


def _smb_read_file(smb: Any, unc_path: str, cache: dict, *, port: int = 445) -> bytes:
    buf = bytearray()
    with smb.open_file(unc_path, mode='rb', buffering=0, port=port, connection_cache=cache) as fp:
        while True:
            chunk = fp.read(256 * 1024)
            if not chunk:
                break
            buf.extend(chunk)
            if len(buf) > MAX_RAW_UPLOAD_BYTES:
                raise PhotoError(f'远程图片超过 {MAX_RAW_UPLOAD_BYTES // (1024 * 1024)}MB，已跳过', 413)
    return bytes(buf)


def _smb_read_head(smb: Any, unc_path: str, cache: dict, *, port: int = 445, max_bytes: int = HEADER_PROBE_BYTES) -> bytes:
    cap = max(4096, min(262144, int(max_bytes)))
    buf = bytearray()
    with smb.open_file(unc_path, mode='rb', buffering=0, port=port, connection_cache=cache) as fp:
        while len(buf) < cap:
            chunk = fp.read(min(65536, cap - len(buf)))
            if not chunk:
                break
            buf.extend(chunk)
    return bytes(buf)


def _smb_test_folder(nas: dict[str, Any], timeout: float = 10.0) -> tuple[int, int]:
    host, port, share, sub_parts = _parse_smb_target(nas)
    smb = _import_smbclient()
    cache: dict = {}
    try:
        _smb_connect(smb, nas, host, port, share, timeout, cache)
        root_unc = _smb_unc(host, share, sub_parts)
        files, dir_cnt = _smb_scan_dir(smb, root_unc, '', cache, port=port, max_depth=0, max_items=500)
        return len(files), dir_cnt
    except Exception as exc:
        raise _smb_friendly_error(exc, share) from None
    finally:
        with contextlib.suppress(Exception):
            smb.reset_connection_cache(fail_on_error=False, connection_cache=cache)


def _smb_pool_read(unc_path: str, nas: dict[str, Any], timeout: float = 12.0, *, max_bytes: int = 0) -> bytes:
    """Read an SMB2/3 file (or its leading max_bytes header) using a short-lived idle-reaped session pool."""
    global _SMB_POOL_SIG, _SMB_POOL_CACHE, _SMB_POOL_LAST_AT
    host, port, share, _ = _parse_smb_target(nas)
    smb = _import_smbclient()
    user = str(nas.get('username') or '').strip()
    pw = str(nas.get('password') or '') if user else ''
    pw_hash = hashlib.sha256(pw.encode('utf-8')).hexdigest()[:16]
    sig = (host, port, share, user, pw_hash)

    with _SMB_IO_LOCK:
        for attempt in range(2):
            with _SMB_POOL_LOCK:
                if _SMB_POOL_SIG != sig:
                    old = _SMB_POOL_CACHE
                    _SMB_POOL_CACHE = {}
                    _SMB_POOL_SIG = sig
                else:
                    old = None
                cache = _SMB_POOL_CACHE
                _SMB_POOL_LAST_AT = time.monotonic()
                _schedule_smb_reaper_locked()
            if old:
                with contextlib.suppress(Exception):
                    smb.reset_connection_cache(fail_on_error=False, connection_cache=old)
            try:
                if not cache:
                    _smb_connect(smb, nas, host, port, share, timeout, cache)
                if max_bytes > 0:
                    raw = _smb_read_head(smb, unc_path, cache, port=port, max_bytes=max_bytes)
                else:
                    raw = _smb_read_file(smb, unc_path, cache, port=port)
                with _SMB_POOL_LOCK:
                    _SMB_POOL_LAST_AT = time.monotonic()
                    _schedule_smb_reaper_locked()
                return raw
            except Exception as exc:
                _clear_smb_pool_locked_io()
                st_code = _smb_nt_status(exc)
                low_err = str(exc).lower()
                no_retry = (
                    isinstance(exc, (PhotoError, FileNotFoundError, PermissionError, TimeoutError, socket.timeout, ConnectionRefusedError))
                    or st_code in (0xC000006D, 0xC000006E, 0xC0000072, 0xC0000022, 0xC00000CC, 0xC0000034, 0xC000003A)
                    or any(k in low_err for k in ('logon_failure', 'access_denied', 'bad_network_name', 'object_name_not_found', 'timed out', 'timeout', 'connection refused'))
                )
                if attempt == 0 and not no_retry:
                    continue
                raise _smb_friendly_error(exc, share) from None
    raise PhotoError('无法从 SMB 读取照片', 502)


def _validate_remote_ref_for_nas(ref: str, proto: str, nas: dict[str, Any]) -> None:
    """Verify remote_ref belongs to the currently configured & SSRF-validated NAS origin."""
    if not ref:
        raise PhotoError('远程照片路径缺失', 404)
    if proto == 'webdav':
        base_u = _build_webdav_base_url(nas)
        b_sp = urllib.parse.urlsplit(base_u)
        r_sp = urllib.parse.urlsplit(ref)
        b_port = b_sp.port or (443 if b_sp.scheme == 'https' else 80)
        r_port = r_sp.port or (443 if r_sp.scheme == 'https' else 80)
        if not r_sp.hostname or r_sp.scheme != b_sp.scheme or r_sp.hostname != b_sp.hostname or r_port != b_port:
            raise PhotoError('远程照片地址与当前 NAS 配置不匹配，请重新刷新 NAS 列表', 409)
        _assert_safe_nas_host(r_sp.hostname)
    else:
        host, _port, share, _ = _parse_smb_target(nas)
        expected_prefix = f'\\\\{host}\\{share}\\'.lower()
        if not ref.lower().startswith(expected_prefix):
            raise PhotoError('远程照片地址与当前 SMB 共享不匹配，请重新刷新 NAS 列表', 409)


def _fetch_remote_into_ram(
    pid: str,
    photo_rec: dict[str, Any],
    nas: dict[str, Any],
    *,
    want_display: bool,
    root: Path | None = None,
    foreground: bool = False,
) -> tuple[bytes, str, dict[str, Any]]:
    """Fetch & transcode one NAS-streamed photo into RAM rolling LRU cache (0 bytes on disk)."""
    global _FG_FETCH_COUNT
    ik = (pid, 'd' if want_display else 't')
    while True:
        with _RAM_LOCK:
            if want_display and pid in _RAM_DISPLAY:
                _RAM_DISPLAY.move_to_end(pid)
                hit = _RAM_DISPLAY[pid]
                return hit['bytes'], hit['etag'], dict(_RAM_META.get(pid) or {})
            if not want_display and pid in _RAM_THUMB:
                _RAM_THUMB.move_to_end(pid)
                hit = _RAM_THUMB[pid]
                return hit['bytes'], hit['etag'], dict(_RAM_META.get(pid) or {})
            ev = _INFLIGHT.get(ik)
            # If display fetch is already in flight and we want thumb, display populates BOTH!
            if ev is None and not want_display:
                ev = _INFLIGHT.get((pid, 'd'))
            if ev is None:
                ev = threading.Event()
                _INFLIGHT[ik] = ev
                break
        if not ev.wait(timeout=25.0):
            raise PhotoError('NAS 读取繁忙，请稍候重试', 504)
        # Re-loop to check cache (or cleanly claim ownership if previous fetch failed)
        with _RAM_LOCK:
            src_map = _RAM_DISPLAY if want_display else _RAM_THUMB
            if pid in src_map:
                src_map.move_to_end(pid)
                hit = src_map[pid]
                return hit['bytes'], hit['etag'], dict(_RAM_META.get(pid) or {})
            if _INFLIGHT.get(ik) is None:
                ev = threading.Event()
                _INFLIGHT[ik] = ev
                break

    if foreground:
        with _FG_FETCH_LOCK:
            _FG_FETCH_COUNT += 1
    try:
        # Fast-fail negative cache for permanent non-retryable 413/415 media errors (e.g. 48MP ProRAW HEIC)
        if want_display:
            with _RAM_LOCK:
                bad = _BAD_MEDIA_ERR.get(pid)
                if bad is not None:
                    if (time.monotonic() - bad[0]) < _BAD_MEDIA_TTL_SEC:
                        raise PhotoError(bad[2], bad[1])
                    _BAD_MEDIA_ERR.pop(pid, None)

        ref = str(photo_rec.get('remote_ref') or '')
        proto = str(photo_rec.get('remote_proto') or nas.get('protocol') or 'smb')
        try:
            _validate_remote_ref_for_nas(ref, proto, nas)
            if proto == 'webdav':
                raw = _webdav_download(ref, nas, timeout=16.0)
            else:
                raw = _smb_pool_read(ref, nas, timeout=12.0)

            if not foreground:
                _wait_if_fg_active(6.0)
            disp_bytes, thumb_bytes, w, h, ori, bg_color, exif_taken = _transcode_photo_bytes(
                raw, fast_stream=True, thumb_only=(not want_display), foreground=foreground
            )
        except PhotoError as pe:
            if want_display and pe.status in (413, 415) and getattr(pe, 'cache_negative', True):
                with _RAM_LOCK:
                    if len(_BAD_MEDIA_ERR) > 500:
                        _BAD_MEDIA_ERR.clear()
                    _BAD_MEDIA_ERR[pid] = (time.monotonic(), pe.status, pe.message)
            raise
        taken_at = '' if photo_rec.get('taken_at_cleared') else str(photo_rec.get('taken_at') or exif_taken or _extract_date_from_name(photo_rec.get('name', '')))
        meta = {
            'w': w,
            'h': h,
            'orientation': ori,
            'bg_color': bg_color,
            'taken_at': taken_at,
        }
        disp_etag = f'"rd-{pid}-{len(disp_bytes):x}"'
        thumb_etag = f'"rt-{pid}-{len(thumb_bytes):x}"'
        with _RAM_LOCK:
            if len(_RAM_META) > MAX_STREAM_PHOTOS + 200:
                for k in list(_RAM_META.keys())[:200]:
                    _RAM_META.pop(k, None)
            prev_m = _RAM_META.get(pid)
            if not want_display and isinstance(prev_m, dict) and prev_m.get('orientation') == ori:
                pw, ph_v = int(prev_m.get('w') or 0), int(prev_m.get('h') or 0)
                if max(pw, ph_v) > max(w, h):
                    meta['w'] = pw
                    meta['h'] = ph_v
            _RAM_META[pid] = meta
            if want_display and disp_bytes:
                _RAM_DISPLAY[pid] = {'bytes': disp_bytes, 'etag': disp_etag, 'ts': time.monotonic()}
                _RAM_DISPLAY.move_to_end(pid)
                while len(_RAM_DISPLAY) > RAM_DISPLAY_WINDOW:
                    _RAM_DISPLAY.popitem(last=False)
            if thumb_bytes:
                _RAM_THUMB[pid] = {'bytes': thumb_bytes, 'etag': thumb_etag, 'ts': time.monotonic()}
                _RAM_THUMB.move_to_end(pid)
                while len(_RAM_THUMB) > RAM_THUMB_WINDOW:
                    _RAM_THUMB.popitem(last=False)
        if root is not None:
            _persist_meta_entry(root, pid, meta, preserve_larger_dims=(not want_display))
        _reset_bg_nas_backoff()
        if want_display:
            return disp_bytes, disp_etag, meta
        return thumb_bytes, thumb_etag, meta
    finally:
        if foreground:
            with _FG_FETCH_LOCK:
                _FG_FETCH_COUNT = max(0, _FG_FETCH_COUNT - 1)
        with _RAM_LOCK:
            if _INFLIGHT.get(ik) is ev:
                _INFLIGHT.pop(ik, None)
        ev.set()


def load_photo_media(
    pid: str,
    *,
    thumb: bool = False,
    home_state: Path | None = None,
) -> tuple[bytes, str, dict[str, Any], bool] | None:
    """Return (webp_bytes, etag, meta_dict, is_remote) for either a local disk or NAS-streamed photo."""
    clean_id = str(pid or '').strip().lower()
    if not PHOTO_ID_RE.fullmatch(clean_id):
        return None
    # 1. Fast path: local disk WebP
    local_fp = resolve_photo_file(clean_id, thumb=thumb, home_state=home_state)
    if local_fp is not None:
        try:
            st = local_fp.stat()
            etag = f'"{st.st_mtime_ns:x}-{st.st_size:x}"'
            return local_fp.read_bytes(), etag, {}, False
        except FileNotFoundError:
            pass

    # 2. Fast path: RAM rolling cache hit (validated against index.json & meta_cache.json mtime)
    root = photos_root(home_state)
    _sync_meta_cache_from_disk(root)
    _sync_ram_cache_with_index(root)
    with _RAM_LOCK:
        src_map = _RAM_THUMB if thumb else _RAM_DISPLAY
        if clean_id in src_map:
            src_map.move_to_end(clean_id)
            hit = src_map[clean_id]
            return hit['bytes'], hit['etag'], dict(_RAM_META.get(clean_id) or {}), True

    # 3. Lookup remote stream record in index.json
    data = _read_index_unlocked(root)
    rec = next((p for p in data['photos'] if p['id'] == clean_id), None)
    if rec is None or not rec.get('remote_ref'):
        return None
    webp_bytes, etag, meta = _fetch_remote_into_ram(
        clean_id, rec, data['nas'], want_display=(not thumb), root=root, foreground=True
    )
    return webp_bytes, etag, meta, True


def _wait_if_fg_active(max_wait: float = 6.0) -> None:
    deadline = time.monotonic() + max_wait
    while time.monotonic() < deadline:
        with _FG_FETCH_LOCK:
            if _FG_FETCH_COUNT <= 0:
                return
        time.sleep(0.08)


def _probe_remote_meta_once(pid: str, photo_rec: dict[str, Any], nas: dict[str, Any], root: Path) -> dict[str, Any] | None:
    """Quickly fetch only <=128 KB header of a remote photo to discover orientation/dimensions for smart collage."""
    ref = str(photo_rec.get('remote_ref') or '')
    proto = str(photo_rec.get('remote_proto') or nas.get('protocol') or 'smb')
    _validate_remote_ref_for_nas(ref, proto, nas)
    if proto == 'webdav':
        head = _webdav_download_head(ref, nas, max_bytes=HEADER_PROBE_BYTES, timeout=8.0)
    else:
        head = _smb_pool_read(ref, nas, timeout=8.0, max_bytes=HEADER_PROBE_BYTES)
    probed = _probe_image_header_meta(head, fallback_name=str(photo_rec.get('name') or ''))
    if not probed:
        return None
    if photo_rec.get('taken_at_cleared'):
        probed['taken_at'] = ''
    elif photo_rec.get('taken_at'):
        probed['taken_at'] = str(photo_rec['taken_at'])
    with _RAM_LOCK:
        prev = _RAM_META.get(pid)
        if isinstance(prev, dict) and prev.get('orientation') in ('landscape', 'portrait', 'square'):
            return dict(prev)
        if len(_RAM_META) > MAX_STREAM_PHOTOS + 200:
            for k in list(_RAM_META.keys())[:200]:
                _RAM_META.pop(k, None)
        _RAM_META[pid] = dict(probed)
    _persist_meta_entry(root, pid, probed, preserve_larger_dims=True)
    _reset_bg_nas_backoff()
    return probed


def _meta_probe_worker_loop() -> None:
    while True:
        with _META_PROBE_COND:
            while not _META_PROBE_BATCH:
                _META_PROBE_COND.wait(timeout=30.0)
                if not _META_PROBE_BATCH:
                    continue
            if _bg_nas_backoff_active():
                _META_PROBE_BATCH.clear()
                continue
            pid, hs = _META_PROBE_BATCH.pop(0)
        try:
            _wait_if_fg_active(2.0)
            if _bg_nas_backoff_active():
                continue
            root = photos_root(hs)
            _sync_meta_cache_from_disk(root)
            with _RAM_LOCK:
                cur_m = _RAM_META.get(pid)
                known = bool(isinstance(cur_m, dict) and cur_m.get('orientation') in ('landscape', 'portrait', 'square'))
            if known:
                continue
            now_m = time.monotonic()
            with _META_PROBE_COND:
                fail_at = _META_PROBE_FAILED.get(pid, 0.0)
            if fail_at and (now_m - fail_at) < 300.0:
                continue
            data = _read_index_unlocked(root)
            rec = next((p for p in data['photos'] if p['id'] == pid), None)
            if rec is None or not rec.get('remote_ref'):
                continue
            res = _probe_remote_meta_once(pid, rec, data['nas'], root)
            if res is None:
                with _META_PROBE_COND:
                    if len(_META_PROBE_FAILED) > 1000:
                        _META_PROBE_FAILED.clear()
                    _META_PROBE_FAILED[pid] = time.monotonic()
        except Exception as exc:
            tripped = _trip_bg_nas_backoff(exc)
            with _META_PROBE_COND:
                if tripped > 0:
                    _META_PROBE_BATCH.clear()
                else:
                    if len(_META_PROBE_FAILED) > 1000:
                        _META_PROBE_FAILED.clear()
                    _META_PROBE_FAILED[pid] = time.monotonic()
            LOG.debug('Photo meta probe skipped (%s): %s', pid, exc)
        time.sleep(0.02)


def queue_meta_probe(ids: list[str], *, home_state: Path | None = None) -> int:
    """Queue lightweight <=128 KB header probes for remote photos with unknown orientation."""
    global _META_PROBE_THREAD
    if not ids or _bg_nas_backoff_active():
        return 0
    clean: list[str] = []
    seen: set[str] = set()
    now_m = time.monotonic()
    with _RAM_LOCK:
        known_ids = {
            pid for pid, m in _RAM_META.items()
            if isinstance(m, dict) and m.get('orientation') in ('landscape', 'portrait', 'square')
        }
    with _META_PROBE_COND:
        for raw in ids[:META_PROBE_MAX_BATCH]:
            pid = str(raw or '').strip().lower()
            if not PHOTO_ID_RE.fullmatch(pid) or pid in seen or pid in known_ids:
                continue
            fail_at = _META_PROBE_FAILED.get(pid, 0.0)
            if fail_at and (now_m - fail_at) < 300.0:
                continue
            seen.add(pid)
            clean.append(pid)
        if not clean:
            return 0
        existing = {p for p, _ in _META_PROBE_BATCH}
        add_items = [(pid, home_state) for pid in clean if pid not in existing]
        if add_items:
            _META_PROBE_BATCH[:] = (add_items + _META_PROBE_BATCH)[:META_PROBE_MAX_BATCH]
        if _META_PROBE_THREAD is None or not _META_PROBE_THREAD.is_alive():
            _META_PROBE_THREAD = threading.Thread(
                target=_meta_probe_worker_loop, name='photo-meta-probe', daemon=True
            )
            _META_PROBE_THREAD.start()
        _META_PROBE_COND.notify_all()
        return len(add_items)


def _prefetch_worker_loop() -> None:
    while True:
        with _PREFETCH_COND:
            while not _PREFETCH_BATCH:
                _PREFETCH_COND.wait(timeout=30.0)
                if not _PREFETCH_BATCH:
                    continue
            if _bg_nas_backoff_active():
                _PREFETCH_BATCH.clear()
                continue
            pid, hs = _PREFETCH_BATCH.pop(0)
        try:
            _wait_if_fg_active(6.0)
            if _bg_nas_backoff_active():
                continue
            with _RAM_LOCK:
                already = pid in _RAM_DISPLAY
                bad = _BAD_MEDIA_ERR.get(pid)
                bad_active = bool(bad is not None and (time.monotonic() - bad[0]) < _BAD_MEDIA_TTL_SEC)
            if already or bad_active:
                continue
            root = photos_root(hs)
            data = _read_index_unlocked(root)
            rec = next((p for p in data['photos'] if p['id'] == pid), None)
            if rec is None or not rec.get('remote_ref'):
                continue
            _fetch_remote_into_ram(pid, rec, data['nas'], want_display=True, root=root)
        except Exception as exc:
            if _trip_bg_nas_backoff(exc) > 0:
                with _PREFETCH_COND:
                    _PREFETCH_BATCH.clear()
            LOG.debug('Photo prefetch skipped (%s): %s', pid, exc)
        time.sleep(0.03)


def prefetch_photos(
    ids: list[str],
    *,
    home_state: Path | None = None,
    wait_first: bool = False,
    probe_unknown: bool = True,
) -> dict[str, Any]:
    """Queue up to PREFETCH_BATCH_SIZE upcoming NAS photos into RAM, probe unknown orientations, and return known meta."""
    global _PREFETCH_THREAD
    clean_ids: list[str] = []
    seen: set[str] = set()
    for raw in (ids or [])[:META_PROBE_MAX_BATCH]:
        pid = str(raw or '').strip().lower()
        if PHOTO_ID_RE.fullmatch(pid) and pid not in seen:
            seen.add(pid)
            clean_ids.append(pid)

    root = photos_root(home_state)
    _sync_meta_cache_from_disk(root)
    _sync_ram_cache_with_index(root)
    data = _read_index_unlocked(root)
    by_id = {p['id']: p for p in data['photos']}
    remote_ids = [pid for pid in clean_ids if pid in by_id and by_id[pid].get('remote_ref')]

    cached: list[str] = []
    queued: list[str] = []
    # Only the immediate lookahead slice needs full WebP display transcoding in RAM
    ram_targets = remote_ids[:PREFETCH_BATCH_SIZE + 2]
    now_m = time.monotonic()
    with _RAM_LOCK:
        for pid in ram_targets:
            if pid in _RAM_DISPLAY:
                _RAM_DISPLAY.move_to_end(pid)
                cached.append(pid)
            else:
                bad = _BAD_MEDIA_ERR.get(pid)
                if bad is not None:
                    if (now_m - bad[0]) < _BAD_MEDIA_TTL_SEC:
                        continue
                    _BAD_MEDIA_ERR.pop(pid, None)
                queued.append(pid)

    if queued:
        if wait_first and not cached:
            # Synchronously warm only the 1st photo if explicitly requested (fast draft() decode)
            warm_now = queued[:1]
            queued = queued[1:]
            for pid in warm_now:
                try:
                    _fetch_remote_into_ram(pid, by_id[pid], data['nas'], want_display=True, root=root, foreground=True)
                    cached.append(pid)
                except Exception as exc:
                    LOG.debug('Warm prefetch failed (%s): %s', pid, exc)
        if queued and not _bg_nas_backoff_active():
            with _PREFETCH_COND:
                # Replace stale pending window with the latest requested lookahead batch
                _PREFETCH_BATCH[:] = [(pid, home_state) for pid in queued[:PREFETCH_BATCH_SIZE]]
                if _PREFETCH_THREAD is None or not _PREFETCH_THREAD.is_alive():
                    _PREFETCH_THREAD = threading.Thread(
                        target=_prefetch_worker_loop, name='photo-ram-prefetch', daemon=True
                    )
                    _PREFETCH_THREAD.start()
                _PREFETCH_COND.notify_all()

    meta_out: dict[str, dict[str, Any]] = {}
    unknown_remote: list[str] = []
    with _RAM_LOCK:
        for pid in clean_ids:
            m = _RAM_META.get(pid)
            if isinstance(m, dict):
                m_copy = dict(m)
                rec_p = by_id.get(pid)
                if isinstance(rec_p, dict) and rec_p.get('taken_at_cleared'):
                    m_copy['taken_at'] = ''
                meta_out[pid] = m_copy
                if pid in by_id and by_id[pid].get('remote_ref') and m_copy.get('orientation') not in ('landscape', 'portrait', 'square'):
                    unknown_remote.append(pid)
            elif pid in by_id and by_id[pid].get('remote_ref'):
                unknown_remote.append(pid)
    probed_queued = 0
    if probe_unknown and unknown_remote:
        # Probe unknown remote orientations quickly (<=128 KB headers) so smart collage works right away
        probed_queued = queue_meta_probe(unknown_remote, home_state=home_state)
    return {
        'ok': True,
        'cached': cached,
        'queued': queued[:PREFETCH_BATCH_SIZE],
        'probing': probed_queued,
        'unknown_count': len(unknown_remote),
        'meta': meta_out,
        'ram': ram_cache_stats(),
    }


def save_nas_config(patch: dict[str, Any], home_state: Path | None = None) -> dict[str, Any]:
    if not isinstance(patch, dict):
        raise PhotoError('NAS 参数格式无效')
    root = photos_root(home_state)
    with _index_lock(root):
        data = _read_index_unlocked(root)
        old_nas = data['nas']
        merged = dict(old_nas)
        for k in ('enabled', 'protocol', 'mode', 'host', 'share', 'path', 'username', 'album',
                  'auto_sync_hours', 'prune_missing', 'max_sync', 'tls_insecure'):
            if k in patch:
                merged[k] = patch[k]
        # Security: do not carry over old saved password if host, username, or protocol changed!
        host_changed = str(merged.get('host') or '').strip() != str(old_nas.get('host') or '').strip()
        user_changed = str(merged.get('username') or '').strip() != str(old_nas.get('username') or '').strip()
        proto_changed = str(merged.get('protocol') or '').strip().lower() != str(old_nas.get('protocol') or '').strip().lower()
        if patch.get('clear_password'):
            merged['password'] = ''
        elif isinstance(patch.get('password'), str) and patch['password'] != '':
            merged['password'] = patch['password']
        elif host_changed or user_changed or proto_changed:
            merged['password'] = ''
        norm = _normalize_nas(merged)
        if norm['host']:
            if norm['protocol'] == 'webdav':
                _build_webdav_base_url(norm)
            else:
                cleaned_h = norm['host']
                if cleaned_h.lower().startswith('smb://'):
                    cleaned_h = cleaned_h[6:]
                cleaned_h = cleaned_h.lstrip('\\/').replace('\\', '/')
                if norm['share'] or '/' in cleaned_h:
                    _parse_smb_target(norm)
                else:
                    try:
                        sp_h = urllib.parse.urlsplit('smb://' + cleaned_h)
                        _ = sp_h.port
                    except ValueError:
                        raise PhotoError('SMB 主机地址或端口无效') from None
                    if not sp_h.hostname:
                        raise PhotoError('SMB 主机地址无效')
                    _assert_safe_nas_host(sp_h.hostname)
        data['nas'] = norm
        _write_index_unlocked(root, data)
    _clear_smb_pool_nonblocking()
    _reset_bg_nas_backoff()
    with _RAM_LOCK:
        _BAD_MEDIA_ERR.clear()
    with _META_PROBE_COND:
        _META_PROBE_FAILED.clear()
    return {'ok': True, 'nas': _redact_nas(norm)}


def test_nas_connection(patch: dict[str, Any] | None = None, home_state: Path | None = None) -> dict[str, Any]:
    root = photos_root(home_state)
    data = _read_index_unlocked(root)
    old_nas = data['nas']
    nas = dict(old_nas)
    if isinstance(patch, dict):
        for k in ('protocol', 'host', 'share', 'path', 'username', 'tls_insecure'):
            if k in patch:
                nas[k] = patch[k]
        host_changed = str(nas.get('host') or '').strip() != str(old_nas.get('host') or '').strip()
        user_changed = str(nas.get('username') or '').strip() != str(old_nas.get('username') or '').strip()
        proto_changed = str(nas.get('protocol') or '').strip().lower() != str(old_nas.get('protocol') or '').strip().lower()
        if isinstance(patch.get('password'), str) and patch['password'] != '':
            nas['password'] = patch['password']
        elif host_changed or user_changed or proto_changed:
            nas['password'] = ''
        nas = _normalize_nas(nas)
    heif_ok = is_heif_supported(force_reprobe=True)
    if nas['protocol'] == 'webdav':
        url = _build_webdav_base_url(nas)
        entries = _webdav_propfind(url, nas, timeout=10.0)
        allowed_exts = VALID_IMAGE_EXTS if heif_ok else BASE_IMAGE_EXTS
        img_cnt = sum(1 for ent in entries if not ent[1] and Path(ent[2]).suffix.lower() in allowed_exts)
        heic_skip = 0 if heif_ok else sum(1 for ent in entries if not ent[1] and Path(ent[2]).suffix.lower() in HEIF_IMAGE_EXTS)
        dir_cnt = sum(1 for ent in entries if ent[1])
        msg = f'WebDAV 连接成功：当前目录发现 {img_cnt} 张图片、{dir_cnt} 个子文件夹'
        if img_cnt == 0 and dir_cnt > 0:
            msg += f'（同步时将自动递归扫描最多 {NAS_SCAN_MAX_DEPTH} 层子目录）'
        if heic_skip > 0:
            msg += f'；另检测到 {heic_skip} 张 HEIC 需先在「环境体检」安装解码库'
        return {
            'ok': True,
            'protocol': 'webdav',
            'image_count': img_cnt,
            'dir_count': dir_cnt,
            'heic_supported': heif_ok,
            'heic_skipped': heic_skip,
            'max_depth': NAS_SCAN_MAX_DEPTH,
            'message': msg,
        }
    img_cnt, dir_cnt = _smb_test_folder(nas, timeout=10.0)
    st_smb = getattr(_SCAN_STATS, 'value', None) or {}
    heic_skip = int(st_smb.get('heic_skipped') or 0)
    msg = f'SMB (v2/v3) 连接成功：当前目录发现 {img_cnt} 张图片、{dir_cnt} 个子文件夹'
    if img_cnt == 0 and dir_cnt > 0:
        msg += f'（同步时将自动递归扫描最多 {NAS_SCAN_MAX_DEPTH} 层子目录）'
    if heic_skip > 0:
        msg += f'；另检测到 {heic_skip} 张 HEIC 需先在「环境体检」安装解码库'
    return {
        'ok': True,
        'protocol': 'smb',
        'image_count': img_cnt,
        'dir_count': dir_cnt,
        'heic_supported': heif_ok,
        'heic_skipped': heic_skip,
        'max_depth': NAS_SCAN_MAX_DEPTH,
        'message': msg,
    }


def _collect_webdav_images(
    nas: dict[str, Any],
    max_items: int,
    *,
    max_depth: int | None = None,
    max_dirs: int | None = None,
    timeout_sec: float | None = None,
    on_scan_progress: Callable[[int, int], None] | None = None,
) -> list[tuple[str, str]]:
    """Scan WebDAV folder recursively (Keep-Alive pooled, newest-first natural DFS up to 4 levels / 500 dirs)."""
    eff_depth = NAS_SCAN_MAX_DEPTH if max_depth is None else max(0, int(max_depth))
    eff_max_dirs = NAS_SCAN_MAX_DIRS if max_dirs is None else max(1, int(max_dirs))
    eff_timeout = NAS_SCAN_TIMEOUT_SEC if timeout_sec is None else max(5.0, float(timeout_sec))
    heif_ok = is_heif_supported(force_reprobe=True)
    deadline = time.monotonic() + eff_timeout
    last_cb_t = 0.0
    consec_errs = 0

    stats = _new_scan_stats()
    _SCAN_STATS.value = stats
    _SCAN_TRUNCATED.value = False

    root_url = _build_webdav_base_url(nas)
    stack: list[tuple[str, int]] = [(root_url, 0)]
    seen_dirs: set[str] = {_canonical_dav_key(root_url)}
    seen_files: set[str] = set()
    found: list[tuple[str, str]] = []

    with _webdav_session_ctx(nas):
        while stack:
            if len(found) >= max_items:
                stats['item_cap_hit'] = True
                stats['truncated'] = True
                break
            if stats['dirs_scanned'] >= eff_max_dirs:
                stats['dir_cap_hit'] = True
                stats['truncated'] = True
                break
            if stats['dirs_scanned'] > 0 and time.monotonic() >= deadline:
                stats['time_cap_hit'] = True
                stats['truncated'] = True
                break

            cur_url, depth = stack.pop()
            stats['dirs_scanned'] += 1
            if depth > stats['max_depth_seen']:
                stats['max_depth_seen'] = depth
            req_to = min(12.0, max(3.0, deadline - time.monotonic()))
            try:
                entries = _webdav_propfind(cur_url, nas, timeout=req_to)
                consec_errs = 0
            except PhotoError as pe:
                if depth == 0 or pe.status == 401:
                    raise
                stats['dir_errors'] += 1
                stats['truncated'] = True
                consec_errs += 1
                if consec_errs >= 5:
                    break
                continue
            except Exception:
                if depth == 0:
                    raise
                stats['dir_errors'] += 1
                stats['truncated'] = True
                consec_errs += 1
                if consec_errs >= 5:
                    break
                continue

            child_dirs: list[tuple[str, str]] = []
            child_files: list[tuple[str, str, int]] = []
            for ent in entries:
                item_url, is_dir, name = ent[0], ent[1], ent[2]
                sz_hint = int(ent[3]) if len(ent) >= 4 else 0
                if is_dir:
                    child_dirs.append((item_url, name))
                else:
                    ext = Path(name).suffix.lower()
                    if ext in BASE_IMAGE_EXTS or (ext in HEIF_IMAGE_EXTS and heif_ok):
                        if sz_hint > MAX_RAW_UPLOAD_BYTES:
                            stats['oversized_skipped'] += 1
                            continue
                        child_files.append((item_url, name, sz_hint))
                    elif ext in HEIF_IMAGE_EXTS:
                        stats['heic_skipped'] += 1
                        stats['truncated'] = True

            child_files.sort(key=lambda it: _natural_sort_key(it[1]), reverse=True)
            for item_url, name, _sz in child_files:
                fk = _canonical_dav_key(item_url)
                if fk in seen_files:
                    continue
                if len(found) >= max_items:
                    stats['item_cap_hit'] = True
                    stats['truncated'] = True
                    break
                seen_files.add(fk)
                found.append((item_url, name))

            if stats['item_cap_hit']:
                break

            # Push subdirectories ascending in natural order onto LIFO stack -> pops newest year/month/day FIRST!
            child_dirs.sort(key=lambda it: _natural_sort_key(it[1]))
            for item_url, _nm in child_dirs:
                dk = _canonical_dav_key(item_url)
                if dk in seen_dirs:
                    continue
                if depth < eff_depth:
                    seen_dirs.add(dk)
                    stack.append((item_url, depth + 1))
                elif eff_depth > 0:
                    stats['depth_skipped_dirs'] += 1
                    stats['truncated'] = True

            if on_scan_progress is not None:
                now_m = time.monotonic()
                if stats['dirs_scanned'] <= 3 or (now_m - last_cb_t) >= 0.8:
                    last_cb_t = now_m
                    with contextlib.suppress(Exception):
                        on_scan_progress(stats['dirs_scanned'], len(found))

    _SCAN_STATS.value = stats
    _SCAN_TRUNCATED.value = bool(stats['truncated'])
    return found[:max_items]


def _webdav_url_key(url: str) -> tuple[str, str, int, tuple[str, ...]] | None:
    """Normalize a WebDAV URL into (scheme, host, port, NFC path segments tuple)."""
    try:
        sp = urllib.parse.urlsplit(str(url or '').strip())
        # urlsplit defers port validation until .port is accessed.
        port = sp.port
    except ValueError:
        return None
    scheme = sp.scheme.lower()
    host = (sp.hostname or '').lower()
    if scheme not in ('http', 'https') or not host or port == 0:
        return None
    if port is None:
        port = 443 if scheme == 'https' else 80
    segs = tuple(
        unicodedata.normalize('NFC', s)
        for s in urllib.parse.unquote(sp.path).split('/')
        if s
    )
    return scheme, host, port, segs


def _build_nas_target_scope(nas: dict[str, Any], proto: str) -> tuple[str, Any] | None:
    """Return canonical target scope for the configured NAS root, or None if unavailable."""
    try:
        if proto == 'webdav':
            key = _webdav_url_key(_build_webdav_base_url(nas))
            return ('webdav', key) if key is not None else None
        host, _port, share, sub_parts = _parse_smb_target(nas)
        tgt_segs = tuple([
            unicodedata.normalize('NFC', host).lower(),
            unicodedata.normalize('NFC', share).lower(),
        ] + [unicodedata.normalize('NFC', s).lower() for s in sub_parts])
        return ('smb', tgt_segs)
    except Exception:
        return None


def _remote_ref_key(proto: object, ref: object) -> tuple[Any, ...] | None:
    """Canonical key for remote_ref deduplication across SMB and WebDAV."""
    p_low = str(proto or '').strip().lower()
    raw_ref = str(ref or '').strip()
    if not raw_ref or p_low not in ('smb', 'webdav'):
        return None
    if p_low == 'webdav':
        wk = _webdav_url_key(raw_ref)
        return ('webdav', *wk) if wk is not None else None
    ref_norm = unicodedata.normalize('NFC', raw_ref).replace('/', '\\').lstrip('\\')
    segs = tuple(s.lower() for s in ref_norm.split('\\') if s)
    return ('smb', segs) if len(segs) >= 3 else None


def _is_remote_ref_in_scope(photo: dict[str, Any], target_scope: tuple[str, Any] | None) -> bool:
    """Return True if a remote_ref entry belongs under the active NAS target directory."""
    if target_scope is None:
        return True
    ref = str(photo.get('remote_ref') or '').strip()
    if not ref:
        return True
    kind, scope_val = target_scope
    rk = _remote_ref_key(photo.get('remote_proto'), ref)
    if rk is None or rk[0] != kind:
        return False
    if kind == 'webdav':
        _, r_scheme, r_host, r_port, r_segs = rk
        b_scheme, b_host, b_port, b_segs = scope_val
        return (
            (r_scheme, r_host, r_port) == (b_scheme, b_host, b_port)
            and len(r_segs) > len(b_segs)
            and r_segs[:len(b_segs)] == b_segs
        )
    r_segs = rk[1]
    return len(r_segs) > len(scope_val) and r_segs[:len(scope_val)] == scope_val


def sync_nas_blocking(
    home_state: Path | None = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    *,
    prefetch_after: bool = True,
    started_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Synchronize photos from configured NAS (WebDAV or SMB) with cross-process lock."""
    root = photos_root(home_state)
    _ensure_dirs(root)
    lock_path = root / '.sync.lock'
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(lock_fd)
        if started_event is not None:
            started_event.set()
        raise PhotoError('NAS 正在同步中，请稍候', 409) from None

    _set_sync_state(
        home_state,
        running=True, phase='connecting', scanned=0, added=0,
        skipped=0, pruned=0, failed=0, total=0,
        message='正在连接 NAS…', warnings=[], scan_stats={},
        started_at=int(time.time()), finished_at=0, ok=None,
    )
    if started_event is not None:
        started_event.set()

    try:
        data = _read_index_unlocked(root)
        nas = data['nas']
        if not nas.get('host'):
            raise PhotoError('请先配置 NAS 地址再同步')
        proto = nas['protocol']
        mode = nas.get('mode', 'stream')
        max_sync = int(nas.get('max_sync') or 500)
        if mode == 'cache':
            max_sync = min(max_sync, MAX_PHOTOS)
        else:
            max_sync = min(max_sync, MAX_STREAM_PHOTOS)
        album_id = nas.get('album') or 'nas'

        smb_mod: Any = None
        smb_cache: dict | None = None
        smb_port = 445
        _SCAN_TRUNCATED.value = False
        _SCAN_STATS.value = _new_scan_stats()

        def _on_scan_prog(dirs_n: int, found_n: int) -> None:
            _set_sync_state(
                home_state,
                phase='connecting',
                scan_stats={'dirs_scanned': dirs_n, 'found': found_n},
                message=f'正在扫描 NAS 目录（已扫 {dirs_n} 个目录，发现 {found_n} 张照片）…',
            )

        with _RAM_LOCK:
            _BAD_MEDIA_ERR.clear()

        try:
            dav_outer = _webdav_session_ctx(nas) if proto == 'webdav' else contextlib.nullcontext()
            with dav_outer:
                if proto == 'webdav':
                    remote_items: list[tuple[str, str, str, int]] = [
                        (u, u, nm, 0)
                        for u, nm in _collect_webdav_images(nas, max_sync, on_scan_progress=_on_scan_prog)
                    ]
                else:
                    host, port, share, sub_parts = _parse_smb_target(nas)
                    smb_port = port
                    smb_mod = _import_smbclient()
                    smb_cache = {}
                    try:
                        _smb_connect(smb_mod, nas, host, port, share, 12.0, smb_cache)
                        root_unc = _smb_unc(host, share, sub_parts)
                        scanned, _ = _smb_scan_dir(
                            smb_mod, root_unc, '', smb_cache,
                            port=port, max_depth=NAS_SCAN_MAX_DEPTH, max_items=max_sync,
                            on_scan_progress=_on_scan_prog,
                        )
                    except Exception as exc:
                        raise _smb_friendly_error(exc, share) from None
                    base_key = '/'.join([f'smb://{host}:{port}', share, *sub_parts])
                    remote_items = [
                        (unc_p, f'{base_key}/{rel_k}', nm, sz)
                        for unc_p, rel_k, nm, sz in scanned
                    ]
                scan_stats = dict(getattr(_SCAN_STATS, 'value', None) or _new_scan_stats())
                scan_truncated = bool(
                    getattr(_SCAN_TRUNCATED, 'value', False)
                    or scan_stats.get('truncated')
                    or scan_stats.get('error_abort')
                    or int(scan_stats.get('heic_skipped') or 0) > 0
                )
                scan_warnings = _format_scan_hints(scan_stats, max_items=max_sync, found_count=len(remote_items))
                target_scope = _build_nas_target_scope(nas, proto)
                can_prune_out_of_scope = (target_scope is not None) and (not bool(scan_stats.get('error_abort')))

                if mode == 'stream':
                    _set_sync_state(home_state, phase='syncing', total=len(remote_items), message=f'发现 {len(remote_items)} 张 NAS 照片，正在建立直连索引…')
                    now_ts = int(time.time())
                    added = skipped = converted = pruned = 0
                    stream_oversized = 0
                    stream_ids_order: list[str] = []
                    prefix = f'{proto}:'
                    seen_remote_keys: set[str] = set()
                    drop_ram: set[str] = set()
                    unlink_disk_ids: set[str] = set()

                    with _index_lock(root):
                        cur = _read_index_unlocked(root)
                        eff_album = _ensure_album_unlocked(cur, album_id, fallback_name='NAS 相册' if album_id == 'nas' else '')
                        by_sk = {p.get('source_key'): p for p in cur['photos'] if p.get('source_key')}
                        by_ref = {
                            rk: p
                            for p in cur['photos']
                            if p.get('remote_ref')
                            for rk in (_remote_ref_key(p.get('remote_proto'), p.get('remote_ref')),)
                            if rk is not None
                        }
                        existing_ids = {p['id'] for p in cur['photos']}
                        new_entries: list[dict[str, Any]] = []

                        for idx, (remote_ref, key_src, name, sz_hint) in enumerate(remote_items, 1):
                            if sz_hint and sz_hint > MAX_RAW_UPLOAD_BYTES:
                                stream_oversized += 1
                                continue
                            skey = f'{proto}:' + hashlib.sha256(key_src.encode('utf-8')).hexdigest()[:24]
                            if skey in seen_remote_keys:
                                continue
                            seen_remote_keys.add(skey)
                            clean_name = re.sub(r'[\r\n\x00/\\]+', '_', str(name or '').strip())[:80] or 'photo.jpg'
                            rkey = _remote_ref_key(proto, remote_ref)
                            existing = by_sk.get(skey) or (by_ref.get(rkey) if rkey is not None else None)
                            if existing is not None:
                                if not existing.get('remote_ref'):
                                    if existing.get('pinned_local'):
                                        # Keep user's explicitly localized copy on disk; never overwrite album or unlink
                                        skipped += 1
                                        continue
                                    unlink_disk_ids.add(existing['id'])
                                    converted += 1
                                else:
                                    skipped += 1
                                old_skey = existing.get('source_key')
                                if old_skey and old_skey != skey:
                                    by_sk.pop(old_skey, None)
                                existing['source_key'] = skey
                                by_sk[skey] = existing
                                existing['remote_ref'] = remote_ref
                                existing['remote_proto'] = proto
                                existing['source'] = f'{proto}_stream'
                                existing['size_bytes'] = 0
                                if not existing.get('taken_at') and not existing.get('taken_at_cleared'):
                                    existing['taken_at'] = _extract_date_from_name(clean_name)
                                stream_ids_order.append(existing['id'])
                                continue

                            pid = secrets.token_hex(6)
                            while pid in existing_ids:
                                pid = secrets.token_hex(6)
                            existing_ids.add(pid)
                            new_rec = {
                                'id': pid,
                                'album': eff_album,
                                'name': clean_name,
                                'caption': '',
                                'taken_at': _extract_date_from_name(clean_name),
                                'uploaded_at': now_ts,
                                'w': 0,
                                'h': 0,
                                'orientation': 'unknown',
                                'bg_color': '#12151f',
                                'favorite': False,
                                'hidden': False,
                                'source': f'{proto}_stream',
                                'source_key': skey,
                                'size_bytes': 0,
                                'remote_ref': remote_ref,
                                'remote_proto': proto,
                            }
                            by_sk[skey] = new_rec
                            new_entries.append(new_rec)
                            stream_ids_order.append(pid)
                            added += 1

                        if stream_oversized > 0:
                            scan_stats['oversized_skipped'] = int(scan_stats.get('oversized_skipped') or 0) + stream_oversized
                            scan_warnings = _format_scan_hints(scan_stats, max_items=max_sync, found_count=len(stream_ids_order))
                        scan_warnings = scan_warnings[:6]

                        if new_entries:
                            cur['photos'] = new_entries + cur['photos']

                        # Prune vanished remote_ref entries on complete scans, plus entries outside the active target directory
                        kept: list[dict[str, Any]] = []
                        for p in cur['photos']:
                            has_ref = bool(p.get('remote_ref'))
                            is_cross_proto_stream = has_ref and p.get('remote_proto') != proto
                            is_same_proto_stream = has_ref and p.get('remote_proto') == proto
                            out_of_scope_stream = has_ref and can_prune_out_of_scope and (not _is_remote_ref_in_scope(p, target_scope))
                            is_stale_local_nas = (
                                not scan_truncated
                                and bool(nas.get('prune_missing'))
                                and not has_ref
                                and not p.get('pinned_local')
                                and p.get('source') in ('webdav', 'smb')
                                and str(p.get('source_key') or '').startswith(prefix)
                            )
                            if (
                                is_cross_proto_stream
                                or out_of_scope_stream
                                or (not scan_truncated and is_same_proto_stream)
                                or is_stale_local_nas
                            ) and p.get('source_key') not in seen_remote_keys:
                                pruned += 1
                                drop_ram.add(p['id'])
                                unlink_disk_ids.add(p['id'])
                            else:
                                kept.append(p)
                        cur['photos'] = kept

                        msg = f'直连索引已更新：共 {len(stream_ids_order)} 张（新增 {added}'
                        if converted:
                            msg += f'，释放本地缓存 {converted}'
                        if pruned:
                            msg += f'，移除失效 {pruned}'
                        msg += '），0 硬盘占用' + ('，滚动预缓前 5 张' if stream_ids_order else '')
                        if scan_warnings:
                            msg += f'（另有 {len(scan_warnings)} 条扫描提示）'

                        cur['nas']['last_sync_at'] = now_ts
                        cur['nas']['last_sync_ok'] = True
                        cur['nas']['last_sync_msg'] = msg[:360]
                        cur['nas']['last_sync_added'] = added
                        cur['nas']['last_sync_warnings'] = scan_warnings
                        _write_index_unlocked(root, cur)

                    for pid in unlink_disk_ids:
                        for sub in ('display', 'thumb'):
                            with contextlib.suppress(OSError):
                                (root / sub / f'{pid}.webp').unlink()
                    if drop_ram:
                        _evict_ram_ids(drop_ram)
                        _prune_meta_cache(root, drop_ram)
                    if prefetch_after and stream_ids_order:
                        with contextlib.suppress(Exception):
                            prefetch_photos(stream_ids_order[:META_PROBE_MAX_BATCH], home_state=home_state)
                    _set_sync_state(
                        home_state,
                        running=False, phase='done', scanned=len(remote_items), added=added,
                        skipped=skipped, pruned=pruned, failed=0, ok=True, message=msg[:360],
                        warnings=scan_warnings, scan_stats=scan_stats, finished_at=int(time.time()),
                    )
                    return get_sync_status(home_state)

                _set_sync_state(home_state, phase='syncing', total=len(remote_items), message=f'发现 {len(remote_items)} 张照片，开始增量同步到本地…')
                existing_local_keys = {
                    p.get('source_key'): p['id']
                    for p in data['photos']
                    if p.get('source_key') and not p.get('remote_ref')
                }
                legacy_smb_prefix = f'smb://{host}:{port}/{share}//' if proto == 'smb' else ''
                all_remote_keys = set()
                for _r_ref, key_src, _nm, _sz in remote_items:
                    all_remote_keys.add(f'{proto}:' + hashlib.sha256(key_src.encode('utf-8')).hexdigest()[:24])
                    if proto == 'smb':
                        rel_after_share = key_src[len(f'smb://{host}:{port}/{share}/'):]
                        all_remote_keys.add('smb:' + hashlib.sha256(f'{legacy_smb_prefix}{rel_after_share}'.encode('utf-8')).hexdigest()[:24])
                added = skipped = failed = scanned_cnt = 0
                oversized_px_cnt = 0
                oversized_mb_cnt = 0
                fail_reason_sample = ''
                quota_hit = False
                local_cnt_est = sum(1 for p in data['photos'] if not p.get('remote_ref'))
                local_used_est = sum(int(p.get('size_bytes') or 0) for p in data['photos'] if not p.get('remote_ref'))

                for idx, (remote_ref, key_src, name, sz_hint) in enumerate(remote_items, 1):
                    scanned_cnt = idx
                    skey = f'{proto}:' + hashlib.sha256(key_src.encode('utf-8')).hexdigest()[:24]
                    legacy_skey = ''
                    if proto == 'smb':
                        rel_after_share = key_src[len(f'smb://{host}:{port}/{share}/'):]
                        legacy_skey = 'smb:' + hashlib.sha256(f'{legacy_smb_prefix}{rel_after_share}'.encode('utf-8')).hexdigest()[:24]
                    if skey in existing_local_keys or (legacy_skey and legacy_skey in existing_local_keys):
                        skipped += 1
                        if skipped == 1 or skipped % 20 == 0 or idx == len(remote_items):
                            _set_sync_state(home_state, scanned=idx, skipped=skipped, message=f'同步中 {idx}/{len(remote_items)}（新增 {added}，已存在 {skipped}）')
                        continue
                    if local_cnt_est >= MAX_PHOTOS or local_used_est >= MAX_TOTAL_BYTES:
                        quota_hit = True
                        LOG.info('NAS cache sync stopped early (%s): local photo quota full (%d/%d)', name, local_cnt_est, MAX_PHOTOS)
                        break
                    if sz_hint and sz_hint > MAX_RAW_UPLOAD_BYTES:
                        failed += 1
                        oversized_mb_cnt += 1
                        LOG.info('NAS photo skipped (%s): too large (%d bytes)', name, sz_hint)
                        continue
                    _wait_if_fg_active(3.0)
                    try:
                        if proto == 'webdav':
                            raw = _webdav_download(remote_ref, nas)
                        else:
                            assert smb_mod is not None and smb_cache is not None
                            raw = _smb_read_file(smb_mod, remote_ref, smb_cache, port=smb_port)
                        rec_added = ingest_photo_bytes(
                            raw,
                            filename=name,
                            album=album_id,
                            source=proto,
                            source_key=skey,
                            home_state=home_state,
                        )
                        added += 1
                        local_cnt_est += 1
                        local_used_est += int(rec_added.get('size_bytes') or 0)
                    except PhotoError as pe:
                        if pe.status == 507:
                            quota_hit = True
                            LOG.info('NAS cache sync stopped early (%s): %s', name, pe.message)
                            break
                        failed += 1
                        LOG.info('NAS photo skipped (%s): %s', name, pe.message)
                        if pe.status == 413 and '像素过大' in pe.message:
                            oversized_px_cnt += 1
                        elif pe.status == 413:
                            oversized_mb_cnt += 1
                        elif not fail_reason_sample:
                            fail_reason_sample = pe.message
                    except Exception as exc:
                        failed += 1
                        if not fail_reason_sample:
                            fail_reason_sample = str(exc)[:100]
                        LOG.info('NAS photo error (%s): %s', name, exc)
                    _set_sync_state(
                        home_state,
                        scanned=idx, added=added, skipped=skipped, failed=failed,
                        message=f'同步中 {idx}/{len(remote_items)}（新增 {added}，跳过 {skipped}）',
                    )
                    if on_progress:
                        with contextlib.suppress(Exception):
                            on_progress(get_sync_status(home_state))
        finally:
            if smb_mod is not None and smb_cache is not None:
                with contextlib.suppress(Exception):
                    smb_mod.reset_connection_cache(fail_on_error=False, connection_cache=smb_cache)

        if oversized_mb_cnt > 0:
            scan_stats['oversized_skipped'] = int(scan_stats.get('oversized_skipped') or 0) + oversized_mb_cnt
            scan_warnings = _format_scan_hints(scan_stats, max_items=max_sync, found_count=len(remote_items))
        if oversized_px_cnt > 0:
            scan_warnings.append(f'有 {oversized_px_cnt} 张超过 {MAX_NON_JPEG_PIXELS // 1_000_000}00 万像素的大图（如 48MP HEIC/PNG）已跳过以防内存溢出')
        other_failed = max(0, failed - oversized_px_cnt - oversized_mb_cnt)
        if other_failed > 0 and fail_reason_sample:
            scan_warnings.append(f'部分照片处理失败（共 {other_failed} 张）：{fail_reason_sample[:100]}')
        if quota_hit:
            scan_warnings.insert(0, f'本地相册容量或数量（最多 {MAX_PHOTOS} 张 / {MAX_TOTAL_BYTES // (1024 * 1024)} MB）已达上限，剩余照片未同步')
        scan_warnings = scan_warnings[:6]

        prefix = f'{proto}:'
        prune_local = bool(nas.get('prune_missing')) and not quota_hit and not scan_truncated
        drop_ids: list[str] = []
        with _index_lock(root):
            cur = _read_index_unlocked(root)
            kept_photos: list[dict[str, Any]] = []
            for p in cur['photos']:
                should_drop = False
                if p.get('remote_ref'):
                    # In cache mode, drop cross-protocol or out-of-scope remote_ref; drop same-folder only on untruncated non-quota scan
                    out_of_scope_stream = can_prune_out_of_scope and (not _is_remote_ref_in_scope(p, target_scope))
                    if (
                        p.get('remote_proto') != proto
                        or out_of_scope_stream
                        or (not quota_hit and not scan_truncated and p.get('source_key') not in all_remote_keys)
                    ) and p.get('source_key') not in all_remote_keys:
                        should_drop = True
                elif (
                    prune_local
                    and not p.get('pinned_local')
                    and p.get('source') == proto
                    and str(p.get('source_key') or '').startswith(prefix)
                    and p['source_key'] not in all_remote_keys
                ):
                    should_drop = True
                if should_drop:
                    drop_ids.append(p['id'])
                else:
                    kept_photos.append(p)
            pruned = len(drop_ids)
            if pruned:
                cur['photos'] = kept_photos
            if quota_hit:
                msg = f'本地相册空间或数量已达上限（仅同步部分照片）：新增 {added} 张，已存在 {skipped} 张' + (f'，清理 {pruned} 张' if pruned else '') + (f'，跳过异常 {failed} 张' if failed else '')
            else:
                msg = f'同步完成：新增 {added} 张，已存在 {skipped} 张' + (f'，清理 {pruned} 张' if pruned else '') + (f'，跳过异常 {failed} 张' if failed else '')
            if scan_warnings:
                msg += f'（另有 {len(scan_warnings)} 条提示）'
            sync_ok = (not quota_hit) and not (failed > 0 and added == 0 and skipped == 0)
            cur['nas']['last_sync_at'] = int(time.time())
            cur['nas']['last_sync_ok'] = sync_ok
            cur['nas']['last_sync_msg'] = msg[:360]
            cur['nas']['last_sync_added'] = added
            cur['nas']['last_sync_warnings'] = scan_warnings
            _write_index_unlocked(root, cur)
        if drop_ids:
            for pid in drop_ids:
                for sub in ('display', 'thumb'):
                    with contextlib.suppress(OSError):
                        (root / sub / f'{pid}.webp').unlink()
            drop_set = set(drop_ids)
            _evict_ram_ids(drop_set)
            _prune_meta_cache(root, drop_set)
        _set_sync_state(
            home_state,
            running=False, phase='done' if sync_ok else 'error',
            scanned=scanned_cnt, added=added, skipped=skipped, failed=failed,
            pruned=pruned, ok=sync_ok, message=msg[:360],
            warnings=scan_warnings, scan_stats=scan_stats, finished_at=int(time.time()),
        )
        return get_sync_status(home_state)
    except Exception as exc:
        err_msg = exc.message if isinstance(exc, PhotoError) else str(exc)
        with contextlib.suppress(Exception):
            with _index_lock(root):
                cur = _read_index_unlocked(root)
                cur['nas']['last_sync_at'] = int(time.time())
                cur['nas']['last_sync_ok'] = False
                cur['nas']['last_sync_msg'] = err_msg[:360]
                cur['nas']['last_sync_warnings'] = []
                _write_index_unlocked(root, cur)
        _set_sync_state(home_state, running=False, phase='error', ok=False, message=err_msg[:360], warnings=[], finished_at=int(time.time()))
        if isinstance(exc, PhotoError):
            raise
        raise PhotoError(f'NAS 同步失败：{err_msg}', 502) from None
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(lock_fd)


def localize_photos(ids: list[str], home_state: Path | None = None) -> dict[str, Any]:
    """Download selected NAS-streamed photos into local screen-fitted upright WebP storage."""
    if not isinstance(ids, list) or not ids:
        raise PhotoError('请选择至少一张照片')
    target_ids = [str(x).strip().lower() for x in ids if PHOTO_ID_RE.fullmatch(str(x or '').strip().lower())]
    if not target_ids:
        raise PhotoError('照片 ID 无效')
    # Deduplicate while preserving order, cap per request so Admin stays responsive
    dedup_ids: list[str] = []
    seen: set[str] = set()
    for pid in target_ids:
        if pid not in seen:
            seen.add(pid)
            dedup_ids.append(pid)
    dedup_ids = dedup_ids[:60]

    root = photos_root(home_state)
    data = _read_index_unlocked(root)
    nas = data['nas']
    by_id = {p['id']: p for p in data['photos']}
    localized = 0
    skipped = 0
    failed = 0
    failed_ids: list[str] = []
    quota_full = False
    last_err = ''
    has_webdav = any(
        (by_id.get(pid) or {}).get('remote_ref')
        and str((by_id.get(pid) or {}).get('remote_proto') or nas.get('protocol') or 'smb') == 'webdav'
        for pid in dedup_ids
    )
    with (_webdav_session_ctx(nas) if has_webdav else contextlib.nullcontext()):
        for pid in dedup_ids:
            rec = by_id.get(pid)
            if not rec:
                skipped += 1
                continue
            ref = str(rec.get('remote_ref') or '')
            if not ref:
                skipped += 1
                continue
            proto = str(rec.get('remote_proto') or nas.get('protocol') or 'smb')
            try:
                _validate_remote_ref_for_nas(ref, proto, nas)
                raw = _webdav_download(ref, nas, timeout=20.0) if proto == 'webdav' else _smb_pool_read(ref, nas, timeout=16.0)
            except PhotoError as exc:
                failed += 1
                failed_ids.append(pid)
                last_err = exc.message
                continue
            except Exception as exc:
                failed += 1
                failed_ids.append(pid)
                last_err = str(exc)
                continue
            try:
                sk = str(rec.get('source_key') or f'{proto}:{ref}')[:320]
                ingest_photo_bytes(
                    raw,
                    filename=rec.get('name') or f'{pid}.jpg',
                    album=rec.get('album') or 'default',
                    caption=rec.get('caption') or '',
                    source=proto,
                    source_key=sk,
                    pinned_local=True,
                    require_existing_id=pid,
                    home_state=home_state,
                )
                localized += 1
            except PhotoError as exc:
                if exc.status == 507:
                    if localized == 0:
                        raise
                    quota_full = True
                    last_err = exc.message
                    break
                if exc.status == 404:
                    skipped += 1
                    continue
                failed += 1
                failed_ids.append(pid)
                last_err = exc.message
            except Exception as exc:
                failed += 1
                failed_ids.append(pid)
                last_err = str(exc)

    if localized == 0 and failed > 0:
        raise PhotoError(f'移入本地失败：{last_err or "无法从 NAS 读取照片"}', 502)
    return {
        'ok': True,
        'localized': localized,
        'skipped': skipped,
        'failed': failed,
        'failed_ids': failed_ids,
        'quota_full': quota_full,
        'last_error': last_err,
        **list_library(home_state),
    }


def _iter_local_inbox_candidates(root: Path) -> list[tuple[Path, str, str]]:
    """Return list of (raw_image_path, album_id_hint, album_name_hint) found in `photos/import/` or dropped in `photos/`."""
    out: list[tuple[Path, str, str]] = []
    allowed_exts = VALID_IMAGE_EXTS if is_heif_supported() else BASE_IMAGE_EXTS
    # 1. Dedicated drop-box `photos/import/` (direct files + 1-level subfolders)
    imp = root / 'import'
    if imp.is_dir() and not imp.is_symlink():
        try:
            with os.scandir(imp) as it:
                for ent in it:
                    if ent.name.startswith('.') or ent.is_symlink():
                        continue
                    p = Path(ent.path)
                    if ent.is_file(follow_symlinks=False):
                        if p.suffix.lower() in allowed_exts:
                            out.append((p, 'default', ''))
                    elif ent.is_dir(follow_symlinks=False):
                        sub_name = str(ent.name).strip()[:24]
                        sub_alb = 'imp_' + hashlib.sha256(sub_name.encode('utf-8')).hexdigest()[:10] if sub_name else 'default'
                        try:
                            with os.scandir(p) as sub_it:
                                for sub_ent in sub_it:
                                    if sub_ent.name.startswith('.') or sub_ent.is_symlink():
                                        continue
                                    sp = Path(sub_ent.path)
                                    if sub_ent.is_file(follow_symlinks=False) and sp.suffix.lower() in allowed_exts:
                                        out.append((sp, sub_alb, sub_name))
                        except OSError:
                            pass
        except OSError:
            pass
    # 2. Stray raw images copied directly into `photos/` root (never touches `display/`, `thumb/`, or JSON)
    if root.is_dir() and not root.is_symlink():
        try:
            with os.scandir(root) as it:
                for ent in it:
                    if ent.name.startswith('.') or ent.is_symlink() or not ent.is_file(follow_symlinks=False):
                        continue
                    p = Path(ent.path)
                    if p.suffix.lower() in allowed_exts:
                        out.append((p, 'default', ''))
        except OSError:
            pass
    return out


def has_local_inbox_files(home_state: Path | None = None) -> bool:
    return bool(_iter_local_inbox_candidates(photos_root(home_state)))


def _quarantine_inbox_file(root: Path, fp: Path) -> None:
    """Move unreadable/oversized inbox files into hidden `import/.failed/` so they never cause infinite retries."""
    qdir = root / 'import' / '.failed'
    with contextlib.suppress(OSError):
        qdir.mkdir(mode=0o700, parents=True, exist_ok=True)
        dest = qdir / f'{int(time.time())}_{fp.name[:60]}'
        os.replace(fp, dest)


def ingest_local_inbox(home_state: Path | None = None, *, min_age_sec: float = 1.5, max_items: int = 40) -> dict[str, Any]:
    """Auto-transcode any raw images copied into `photos/import/` (or `photos/`) into screen-fitted upright WebP and remove originals."""
    root = photos_root(home_state)
    _ensure_dirs(root)
    cands = _iter_local_inbox_candidates(root)
    if not cands:
        return {'ok': True, 'imported': 0, 'failed': 0}

    lp = root / '.inbox.lock'
    fd = os.open(lp, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return {'ok': True, 'imported': 0, 'failed': 0, 'busy': True}

    imported = 0
    failed = 0
    quota_full = False
    now = time.time()
    try:
        idx_snap = _read_index_unlocked(root)
        local_cnt = sum(1 for p in idx_snap['photos'] if not p.get('remote_ref'))
        used_bytes = sum(int(p.get('size_bytes') or 0) for p in idx_snap['photos'] if not p.get('remote_ref'))
        if local_cnt >= MAX_PHOTOS or used_bytes >= MAX_TOTAL_BYTES:
            return {'ok': True, 'imported': 0, 'failed': 0, 'quota_full': True}

        for fp, alb_hint, alb_name in _iter_local_inbox_candidates(root)[:max(1, int(max_items))]:
            try:
                if fp.is_symlink() or not fp.is_file():
                    continue
                st = fp.stat()
                now_f = time.time()
                eff_ts = st.st_ctime if st.st_mtime > now_f + 1.0 else st.st_mtime
                if min_age_sec > 0 and (now_f - eff_ts) < min_age_sec:
                    continue
                if st.st_size < 16 or st.st_size > MAX_RAW_UPLOAD_BYTES:
                    failed += 1
                    _quarantine_inbox_file(root, fp)
                    continue
                if not is_heif_supported():
                    with open(fp, 'rb') as f_head:
                        head512 = f_head.read(512)
                    if _is_heif_bytes(head512):
                        # Preserve HEIC-in-.jpg files untouched until libheif1 is installed via deps-repair
                        continue
                raw = fp.read_bytes()
                _wait_if_fg_active(3.0)
                digest = hashlib.sha256(raw).hexdigest()[:24]
                ingest_photo_bytes(
                    raw,
                    filename=fp.name,
                    album=alb_hint if ALBUM_ID_RE.fullmatch(alb_hint) else 'default',
                    album_name=alb_name,
                    source='import',
                    source_key=f'local:{digest}',
                    pinned_local=True,
                    home_state=home_state,
                )
                with contextlib.suppress(OSError):
                    fp.unlink()
                imported += 1
            except PhotoError as exc:
                if exc.status == 507:
                    quota_full = True
                    break
                failed += 1
                LOG.warning('Local photo inbox skipped %s: %s', fp.name, exc.message)
                _quarantine_inbox_file(root, fp)
            except Exception as exc:
                failed += 1
                LOG.warning('Local photo inbox skipped %s: %s', fp.name, exc)
                _quarantine_inbox_file(root, fp)

        # Clean up now-empty subfolders under import/
        imp = root / 'import'
        if imp.is_dir():
            with contextlib.suppress(OSError):
                with os.scandir(imp) as it:
                    for ent in it:
                        if ent.is_dir(follow_symlinks=False) and not ent.name.startswith('.'):
                            with contextlib.suppress(OSError):
                                Path(ent.path).rmdir()
        return {'ok': True, 'imported': imported, 'failed': failed, 'quota_full': quota_full}
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(fd)


def optimize_existing_local_photos(home_state: Path | None = None) -> dict[str, Any]:
    """Re-optimize any existing oversized local WebP photos once in-place to match the native screen box & size target."""
    root = photos_root(home_state)
    if not (root / 'index.json').is_file():
        return {'ok': True, 'optimized': 0, 'saved_bytes': 0}

    data = _read_index_unlocked(root)
    size_trigger = int(DISPLAY_TARGET_BYTES * 1.5)
    targets = [
        p['id'] for p in data['photos']
        if not p.get('remote_ref') and int(p.get('opt_v') or 0) < 1 and (
            max(int(p.get('w') or 0), int(p.get('h') or 0)) > DISPLAY_MAX_LONG
            or min(int(p.get('w') or 0), int(p.get('h') or 0)) > DISPLAY_MAX_SHORT
            or int(p.get('size_bytes') or 0) > size_trigger
        )
    ]
    if not targets:
        return {'ok': True, 'optimized': 0, 'saved_bytes': 0}

    optimized = 0
    saved_bytes = 0
    for pid in targets:
        disp_p = resolve_photo_file(pid, thumb=False, home_state=home_state)
        if disp_p is None:
            continue
        try:
            old_disp = disp_p.read_bytes()
            old_th_p = resolve_photo_file(pid, thumb=True, home_state=home_state)
            old_total = len(old_disp) + (old_th_p.stat().st_size if old_th_p else 0)
            disp_b, thumb_b, w, h, ori, bg_color, _taken = _transcode_photo_bytes(old_disp)
            new_total = len(disp_b) + len(thumb_b)
            with _index_lock(root):
                cur = _read_index_unlocked(root)
                rec = next((x for x in cur['photos'] if x['id'] == pid and not x.get('remote_ref')), None)
                if rec is None:
                    continue
                dim_shrunk = (w < int(rec.get('w') or 0)) or (h < int(rec.get('h') or 0))
                if dim_shrunk or new_total < old_total:
                    _atomic_write_bytes(root / 'display' / f'{pid}.webp', disp_b)
                    _atomic_write_bytes(root / 'thumb' / f'{pid}.webp', thumb_b)
                    rec['w'] = w
                    rec['h'] = h
                    rec['orientation'] = ori
                    rec['bg_color'] = bg_color
                    rec['size_bytes'] = new_total
                    optimized += 1
                    saved_bytes += max(0, old_total - new_total)
                rec['opt_v'] = 1
                _write_index_unlocked(root, cur)
        except Exception as exc:
            LOG.debug('Optimize local photo %s skipped: %s', pid, exc)
    return {'ok': True, 'optimized': optimized, 'saved_bytes': saved_bytes}
