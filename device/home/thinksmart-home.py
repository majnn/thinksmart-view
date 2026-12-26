#!/opt/thinksmart-addons/venv/bin/python
"""ThinkSmart View home page service (round 109, 2026-11-09).

Serves our own home page (clock / weather / lunar calendar / music card / app tiles) on
http://127.0.0.1:8095/. The kiosk keeps showing XiaoZhi's page (127.0.0.1:8090, untouched,
it owns Wi-Fi setup and the alarm screen); /usr/local/share/thinksmart-monitor/home_overlay.js
lays this page over it as a full-screen frame and hides it again for 「小智」.

Also the phone -> screen message board: the intercom phone page (VPN only) posts messages here,
the kiosk overlay shows unread ones until 「收到」 is tapped, then the text is read out once
through the voice client's shared channel.

API (loopback only, Host must be 127.0.0.1:8095 / localhost:8095, foreign Origins refused):
  GET  /                      home page              GET /apps.json   app tiles (config driven)
  GET  /api/home/state        music / study / focus / messages summary (one poll for the page)
  GET  /api/home/weather      cached QWeather (key read from the hub's private config)
  GET  /api/home/calendar?ym=YYYY-MM   month grid + today (lunar, solar terms, festivals, holidays)
  POST /api/home/music {action}  /sleep {minutes|tracks|cancel}  /study {enabled}  /focus {...}
  GET|POST /api/home/sleepmode   sleep sessions (sound + timer + own volume; screen off), see thinksmart-qqmusic.py
  GET  /api/home/inbox        unread messages (kiosk overlay)   POST /api/home/inbox/ack {id}
  GET  /api/home/messages     recent messages; POST /api/home/messages {text} needs X-TS-Internal: 1
                              and no Origin (only the intercom relay can add messages)
  2026-11-12: messages carry who (FAMILY), voice transcripts, tag 'home' (到家了) / 'remind' (due time);
  POST /api/home/messages/quick {quick} (internal) sets the screen's quick replies, /messages/cancel {id} drops a
  pending reminder, /messages/tool (internal) is 小麦's: send / read / remind / reminders / cancel
"""
import array
import asyncio
import atexit
import base64
import collections
import concurrent.futures
import contextlib
import datetime as dt
import fcntl
import functools
import hashlib
import json
import logging
import math
import os
import re
import secrets
import select
import stat
import struct
import subprocess
import sys
import threading
try:
    threading.stack_size(1048576)
except (RuntimeError, ValueError):
    pass
import time
from pathlib import Path
from zoneinfo import ZoneInfo

import aiohttp
from aiohttp import web

sys.path.insert(0, '/opt/thinksmart-addons/vendor')
import calendar as _pycal
try:
    from lunar_python import Solar, Lunar, LunarYear, LunarMonth
    from lunar_python.util import HolidayUtil
except Exception:  # pragma: no cover - the page then shows the solar calendar only
    Solar = Lunar = LunarYear = LunarMonth = None
    HolidayUtil = None
try:
    from thinksmart_display import send_preview  # /usr/local/bin, next to this script
except Exception:  # pragma: no cover
    send_preview = None

for _plg_dir in ('/usr/local/bin', str(Path(__file__).resolve().parents[1] / 'system' / 'bin')):
    if os.path.isdir(_plg_dir) and _plg_dir not in sys.path:
        sys.path.append(_plg_dir)
try:
    import thinksmart_plugins as _ts_plugins
except Exception:
    _ts_plugins = None
try:
    import thinksmart_themes as _ts_themes
except Exception:
    _ts_themes = None
try:
    import thinksmart_photos as _ts_photos
except Exception:
    _ts_photos = None

_IO_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix='home-io')
atexit.register(_IO_POOL.shutdown, False)
_PHOTO_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=3, thread_name_prefix='home-photo')
atexit.register(_PHOTO_POOL.shutdown, False)
_PHOTO_BG_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix='home-photo-bg')
atexit.register(_PHOTO_BG_POOL.shutdown, False)

LOG = logging.getLogger('home')
PORT = 8095
SHARE = Path(os.environ.get('HOME_SHARE', '/usr/local/share/thinksmart-home'))
STATE = Path(os.environ.get('STATE_DIRECTORY', '/var/lib/thinksmart-home'))
CONFIG_PATH = STATE / 'config.json'
MSG_PATH = STATE / 'messages.json'
COUNTDOWN_PATH = STATE / 'countdowns.json'
HUB_CONFIG = Path('/home/ubuntu/xiaozhi-hub-server/main/xiaozhi-server/data/.config.yaml')
MUSIC = 'http://127.0.0.1:8091/api/music'
STUDY = 'http://127.0.0.1:8093'
CLIENT_API = os.environ.get('HOME_CLIENT_URL', 'http://127.0.0.1:8090').rstrip('/')
LOCAL_TZ = ZoneInfo('Asia/Shanghai')
DEFAULT_CITY = os.environ.get('WEATHER_DEFAULT_CITY', '北京')
EXTRA_WEATHER_CITIES = tuple(c.strip() for c in os.environ.get('WEATHER_EXTRA_CITIES', '上海,广州,深圳').split(',') if c.strip())
ALLOWED_HOSTS = {'127.0.0.1:8095', 'localhost:8095'}
ALLOWED_ORIGINS = {f'http://{h}:{p}' for h in ('127.0.0.1', 'localhost') for p in (8090, 8091, 8092, 8095)}
MAX_MSG_CHARS = 200
# 2026-11-20 Claude: 机身重力感应（BMA253，走 iio），外层页面每 0.45 秒问一次，判断该横版还是竖版。
# 按文件找加速度计，不写死 iio:device0；找不到时 30 秒内不再重找。HOME_IIO_DIR 给测试用。
_ACCEL_CACHE = {'dir': None, 'checked': 0.0, 'seen': False, 'sample': None, 'sample_dir': None, 'sample_at': 0.0}


def _accel_dir():
    d = _ACCEL_CACHE.get('dir')
    if d is not None:
        return d
    now = time.monotonic()
    cooldown = 2.0 if _ACCEL_CACHE.get('seen') else 30.0
    if _ACCEL_CACHE.get('checked') and now - _ACCEL_CACHE['checked'] < cooldown:
        return None
    _ACCEL_CACHE['checked'] = now
    base = Path(os.environ.get('HOME_IIO_DIR', '/sys/bus/iio/devices'))
    try:
        for cand in sorted(base.iterdir()):
            if (cand / 'in_accel_x_raw').exists() and (cand / 'in_accel_y_raw').exists():
                _ACCEL_CACHE['dir'] = cand
                _ACCEL_CACHE['seen'] = True
                return cand
    except OSError:
        pass
    return None


MAX_MSGS = 20                    # 付总 11-12: the latest 20 (reminders still to come are kept apart, see _trim_items)
MAX_PENDING = 20
MIN_VOICE_SEC = 1.0              # 付总 11-12: shorter recordings are not sent
RECALL_SEC = 120                 # a message can be taken back within 2 minutes
WEEKDAY_CN = '一二三四五六日'
MSG_RATE = (20, 3600)            # at most 20 new messages per hour
MAX_VOICE_WAV = 2 * 1024 * 1024  # 2026-11-12: voice up to 60 s (16 kHz mono WAV is about 1.9 MB)
MAX_VOICE_MP3 = 384 * 1024
MAX_VOICE_SEC = 60.0
# 2026-11-12 (Claude): who a message is from (or, for a reminder, who it is for), the screen's quick replies,
# voice transcripts, timed reminders
FAMILY = ('爸爸', '妈妈', '萌萌', '朵朵')
QUICK_DEFAULT = ('👌 收到啦', '📚 正在学习', '🍚 马上来', '📞 有空打给我', '🍽️ 吃过饭了', '✍️ 作业写完了', '😴 准备睡觉了')
MAX_QUICK, MAX_QUICK_CHARS = 8, 14
MAX_TRANSCRIPT = 400
REMIND_AHEAD_MAX = 366 * 86400   # 2026-12-23: was 8 days; 「下个月 3 号提醒我」 was refused
CALL_FLAG = Path('/run/user/1000/intercom-call-active')
MIRROR_FLAG = Path('/run/user/1000/uxplay-mirroring-active')
AUDIO_MIRROR_FLAG = Path('/run/user/1000/uxplay-audio-active')
SUNRISE_RUNTIME_PATH = Path('/run/user/1000/thinksmart-sunrise.json')


def _media_busy() -> bool:
    return CALL_FLAG.exists() or MIRROR_FLAG.exists() or AUDIO_MIRROR_FLAG.exists()


def _read_boot_id() -> str:
    with contextlib.suppress(OSError):
        return Path('/proc/sys/kernel/random/boot_id').read_text(encoding='ascii').strip()[:64]
    return ''
WEATHER_TTL = 900
WEATHER_RETRY = 30             # a failed refresh (e.g. network still settling after boot) retries soon
WEATHER_H24_RETRY = 300        # 2026-12-03 Claude: a detail saved without the 24h list is refreshed after 5 min, not 15
QW_HOST_RE = re.compile(r'^(?:[a-z0-9-]+\.)*(?:qweatherapi\.com|qweather\.com)$')
SOLAR_FEST_SKIP = {'万圣节', '万圣节前夜', '愚人节', '感恩节', '消费者权益日', '平安夜'}
FEST_SHORT = {'元旦节': '元旦', '国庆节': '国庆', '劳动节': '劳动节'}
WEEK_CN = '一二三四五六日'
SESSION = web.AppKey('session', aiohttp.ClientSession)
_ORIG_CLIENT_SESSION = aiohttp.ClientSession
_SHARED_SSL_CTX = None
_LAST_TRIM_MONO = 0.0


def _get_ssl_ctx():
    global _SHARED_SSL_CTX
    if _SHARED_SSL_CTX is None:
        import ssl
        _SHARED_SSL_CTX = ssl.create_default_context()
    return _SHARED_SSL_CTX


def _trim_idle_heap() -> bool:
    global _LAST_TRIM_MONO
    now_m = time.monotonic()
    if now_m - _LAST_TRIM_MONO < 30.0:
        return False
    _LAST_TRIM_MONO = now_m
    try:
        import ctypes
        import gc
        gc.collect()
        ctypes.CDLL('libc.so.6').malloc_trim(0)
        return True
    except Exception:
        return False


# ---- small file helpers ---------------------------------------------------------------
def _read_regular_bytes(path, max_bytes, private=False):
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
            raise OSError('not a bounded regular file')
        if private and (st.st_mode & 0o077) != 0 and st.st_uid == os.getuid():
            with contextlib.suppress(OSError):
                os.fchmod(fd, 0o600)
        chunks, rem = [], max_bytes + 1
        while rem > 0:
            b = os.read(fd, min(65536, rem))
            if not b:
                break
            chunks.append(b)
            rem -= len(b)
        raw = b''.join(chunks)
        if len(raw) > max_bytes:
            raise OSError('file too large')
        return raw
    finally:
        os.close(fd)


def _harden_private_dir(d):
    with contextlib.suppress(OSError):
        st = os.lstat(d)
        # 带粘滞位的是公用目录（/tmp）：以 root 跑测试时也不能把它收成 0700（2026-11-25 真发生过）
        if stat.S_ISDIR(st.st_mode) and not st.st_mode & stat.S_ISVTX and (st.st_mode & 0o077) != 0 and st.st_uid == os.getuid():
            os.chmod(d, 0o700)


def _state_file_lock(path: Path):
    @contextlib.contextmanager
    def _cm():
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        lp = path.with_name(f'.{path.name}.lock')
        fd = os.open(lp, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
    return _cm()


def _set_aside_bad(path):
    """读不懂的数据文件改名成 .bad 留着：不然下一次保存就把家里的留言、提醒换成空的了。"""
    path = Path(path)
    with contextlib.suppress(OSError):
        if path.is_file() and not path.is_symlink():
            os.replace(path, path.with_name(path.name + '.bad'))
            LOG.error('%s is unreadable, starting empty (kept as %s.bad)', path.name, path.name)


def _stored_json(path, max_bytes, kind):
    """One of our own data files, its JSON being a `kind` (dict or list); None when there is none (yet),
    or when it is damaged: then it is kept as .bad. A read error is tried again first."""
    for attempt in range(3):
        try:
            raw = json.loads(_read_regular_bytes(path, max_bytes, private=True).decode('utf-8'))
            if isinstance(raw, kind):
                return raw
            break
        except FileNotFoundError:
            return None
        except OSError:
            if attempt < 2:
                time.sleep(0.05)
        except (ValueError, RecursionError):
            break
    _set_aside_bad(path)
    return None


def _write_private_json(path, obj):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _harden_private_dir(path.parent)
    tmp = path.parent / f'.{path.name}.{os.getpid()}.{threading.get_ident()}.tmp'
    created = False
    try:
        if path.is_symlink():
            raise OSError('refusing symlink')
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        created = True
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(json.dumps(obj, ensure_ascii=False))
            f.flush()
            os.fsync(f.fileno())
        if path.is_symlink():
            raise OSError('refusing symlink')
        os.replace(tmp, path)
        created = False
    finally:
        if created:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)


_HOME_CFG_MEMO = {'key': None, 'val': None}


def _default_home_theme_payload() -> dict:
    if _ts_themes is not None:
        return _ts_themes.active_home_theme_payload({})
    return {'active': 'classic', 'dock_order': []}


def _home_theme_copy(ht: dict) -> dict:
    """Fresh copy of the screen's theme payload (including backdrop and non-empty dock_hidden)."""
    out = {'active': ht['active'], 'dock_order': list(ht['dock_order'])}
    if isinstance(ht.get('backdrop'), str):
        out['backdrop'] = ht['backdrop']
    if isinstance(ht.get('dock_hidden'), list) and ht['dock_hidden']:
        out['dock_hidden'] = list(ht['dock_hidden'])
    return out


def load_config():
    p_str = str(CONFIG_PATH)
    try:
        st = os.lstat(CONFIG_PATH)
        sig = (p_str, st.st_ino, st.st_mtime_ns, st.st_size) if stat.S_ISREG(st.st_mode) else (p_str, 'bad')
    except OSError:
        sig = (p_str, None)
    if _HOME_CFG_MEMO['key'] == sig and _HOME_CFG_MEMO['val'] is not None:
        v = _HOME_CFG_MEMO['val']
        ht = v.get('home_theme') or _default_home_theme_payload()
        return {
            'city': v['city'],
            'extra_cities': list(v['extra_cities']),
            'home_theme': _home_theme_copy(ht),
        }
    cfg = {
        'city': DEFAULT_CITY,
        'extra_cities': list(EXTRA_WEATHER_CITIES),
        'home_theme': _default_home_theme_payload(),
    }
    if sig[1] not in (None, 'bad'):
        with contextlib.suppress(OSError, ValueError, UnicodeDecodeError):
            raw = json.loads(_read_regular_bytes(CONFIG_PATH, 65536, private=True).decode('utf-8'))
            if isinstance(raw, dict):
                if isinstance(raw.get('city'), str) and 0 < len(raw['city'].strip()) <= 20:
                    cfg['city'] = raw['city'].strip()
                if isinstance(raw.get('extra_cities'), list):
                    extras = []
                    for item in raw['extra_cities'][:8]:
                        if isinstance(item, str):
                            s = item.strip()
                            if 0 < len(s) <= 20 and s != cfg['city'] and s not in extras:
                                extras.append(s)
                    cfg['extra_cities'] = extras
                if _ts_themes is not None:
                    cfg['home_theme'] = _ts_themes.active_home_theme_payload(raw)
    _HOME_CFG_MEMO['key'] = sig
    ht_c = cfg['home_theme']
    _HOME_CFG_MEMO['val'] = {
        'city': cfg['city'],
        'extra_cities': list(cfg['extra_cities']),
        'home_theme': _home_theme_copy(ht_c),
    }
    return cfg


def get_config_home_theme() -> dict:
    return load_config()['home_theme']


# ---- weather (QWeather, same key as the hub's get_weather plugin) -----------------------
def asr_endpoint(path=HUB_CONFIG):
    """2026-11-12: the hub's MacASR entry (the Mac recognizer XiaoZhi uses): {url, model, language, prompt, key}."""
    try:
        text = _read_regular_bytes(path, 1024 * 1024).decode('utf-8')
    except (OSError, UnicodeDecodeError):
        return None
    out, base = {}, None
    if text.lstrip().startswith('{'):
        with contextlib.suppress(ValueError, TypeError):
            d = json.loads(text)
            if isinstance(d, dict):
                mac = (d.get('ASR') if isinstance(d.get('ASR'), dict) else {}).get('MacASR') or d.get('MacASR')
                if isinstance(mac, dict):
                    for k in ('base_url', 'model_name', 'language', 'prompt', 'api_key'):
                        if mac.get(k) is not None:
                            out[k] = str(mac[k]).strip()
    if not out:
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith('#'):
                continue
            indent = len(line) - len(line.lstrip(' '))
            if base is None:
                if re.match(r'^MacASR\s*:\s*(#.*)?$', stripped):
                    base = indent
                continue
            if indent <= base:
                break
            m = re.match(r'^(base_url|model_name|language|prompt|api_key)\s*:\s*(?:"([^"]*)"|\'([^\']*)\'|([^#\r\n]+?))\s*(?:#.*)?$', stripped)
            if m:
                out[m.group(1)] = next((g for g in m.groups()[1:] if g is not None), '').strip()
    url = out.get('base_url') or ''
    if not re.match(r'^https?://[^\s]+/audio/transcriptions$', url):
        return None
    return {'url': url, 'model': out.get('model_name') or '', 'language': out.get('language') or '',
            'prompt': out.get('prompt') or '', 'key': out.get('api_key') or ''}


def _mp3_to_wav16k(mp3_path) -> bytes:
    proc = subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-threads', '1', '-i', str(mp3_path),
                           '-ar', '16000', '-ac', '1', '-f', 'wav', 'pipe:1'],
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=20)
    if proc.returncode != 0 or len(proc.stdout) < 1000:
        raise OSError('decode failed')
    return proc.stdout


def _wav_pieces(wav16k: bytes, max_sec=20.0):
    """A 16 kHz mono WAV in pieces of at most max_sec, each cut at the quietest 0.1 s of the 2 s before the limit
    (smaller uploads through the home gateway, and words are not cut in half)."""
    import io as _io
    import wave as _wave
    with _wave.open(_io.BytesIO(wav16k)) as w:
        if w.getframerate() != 16000 or w.getnchannels() != 1 or w.getsampwidth() != 2:
            return [wav16k]
        pcm = array.array('h')
        pcm.frombytes(w.readframes(w.getnframes()))
    step, out, start = int(16000 * max_sec), [], 0
    while len(pcm) - start > step:
        best, cut = None, start + step
        for p in range(start + step - 32000, start + step - 1600, 800):
            e = sum(abs(x) for x in pcm[p:p + 1600:4])
            if best is None or e < best:
                best, cut = e, p + 800
        out.append(pcm[start:cut])
        start = cut
    out.append(pcm[start:])
    pieces = []
    for part in out:
        if len(part) < 4800:   # under 0.3 s: nothing to recognise
            continue
        buf = _io.BytesIO()
        with _wave.open(buf, 'wb') as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(part.tobytes())
        pieces.append(buf.getvalue())
    return pieces


def _series(m):
    """What makes two reminders the same one: words, who for, and how it repeats."""
    return (m.get('text'), m.get('who') or '', m.get('repeat') or '', tuple(m.get('days') or ()))


def _trim_items(items):
    """The latest MAX_MSGS messages, plus the reminders still to come (up to MAX_PENDING), in their order."""
    pend = [m for m in items if m.get('due') and not m.get('fired')]
    rest = [m for m in items if not (m.get('due') and not m.get('fired'))]
    keep = {m['id'] for m in rest[-MAX_MSGS:]} | {m['id'] for m in pend[-MAX_PENDING:]}
    return [m for m in items if m['id'] in keep]


def parse_days(v):
    """Weekdays 1 (Monday) .. 7 (Sunday) from [1, 3, 5] / '1,3,5' / '一三五' / '周一到周五' style text."""
    out = set()
    if isinstance(v, (list, tuple)):
        for x in v:
            if type(x) is int and 1 <= x <= 7:
                out.add(x)
            elif isinstance(x, str):
                out |= set(parse_days(x))
    elif isinstance(v, str):
        t = v.replace('星期', '周').replace('礼拜', '周')
        m = re.search(r'周?([一二三四五六日天])\s*[到至~-]\s*周?([一二三四五六日天])', t)
        if m:
            a, b = ('一二三四五六日'.index(c) + 1 if c != '天' else 7 for c in m.groups())
            out |= set(range(a, b + 1)) if a <= b else set()
        for c in t:
            if c in '1234567':
                out.add(int(c))
            elif c in '一二三四五六':
                out.add('一二三四五六'.index(c) + 1)
            elif c in '日天':
                out.add(7)
    return sorted(out)


def _month_day(v):
    """[15] from 15 / [15] / '15' / '15号' / '每月15号': the day of a monthly reminder ([] if there is none)."""
    if isinstance(v, (list, tuple)):
        v = v[0] if len(v) == 1 else None
    if isinstance(v, str):
        m = re.fullmatch(r'(?:每个?月)?\s*(\d{1,2}|[一二三四五六七八九十廿卅初]{1,3})\s*[号日]?', v.strip())
        v = _parse_cn_num(m.group(1)) if m else None
    return [v] if type(v) is int and 1 <= v <= 31 else []


def parse_repeat(repeat, days=None):
    """('daily' | 'workdays' | 'weekly', [weekdays] | 'monthly', [day of the month]) or (None, None) for a one-off reminder."""
    r = str(repeat or '').strip().lower().replace('至', '到')
    norm = r[2:].strip() if r.startswith('每个') else (r[1:].strip() if r.startswith('每') else r)
    if r in ('daily', 'everyday', 'every_day', '每天', '天天', '每日'):
        return 'daily', None
    if r in ('workdays', 'workday', 'weekdays', '工作日', '法定工作日', '每个工作日', '每工作日', '周一到周五', '每周一到周五') or norm in ('workdays', 'workday', 'weekdays', '工作日', '法定工作日', '周一到周五', '周一到五'):
        return 'workdays', None
    if r in ('weekly', 'every_week', '每周', '每星期', '每礼拜'):
        return 'weekly', parse_days(days)
    if r in ('monthly', 'every_month', '每月', '每个月'):
        return 'monthly', _month_day(days)
    return None, None


def _is_workday(d):
    """2026-11-24 Claude：「工作日」按国家放假安排（lunar_python 节假日表）：法定假日不算，调休上班的周末算；
    表里没有的日子按周一到周五。和温柔叫醒的「工作日」一个口径。"""
    extra = _holidays_extra() if '_holidays_extra' in globals() else {}
    if extra:
        day_d = d.date() if isinstance(d, dt.datetime) else d
        if day_d in extra:
            return bool(extra[day_d])
    if HolidayUtil is not None:
        try:
            h = HolidayUtil.getHoliday(d.year, d.month, d.day)
        except Exception:   # noqa: BLE001
            h = None
        if h is not None:
            return bool(h.isWork())
    return d.isoweekday() <= 5


def _repeat_hits(d, repeat, days):
    wd = d.isoweekday()
    if repeat == 'monthly':   # a month without that day (the 31st, 29 February): its last day
        return bool(days) and d.day == min(days[0], _pycal.monthrange(d.year, d.month)[1])
    return repeat == 'daily' or (repeat == 'workdays' and _is_workday(d)) or (repeat == 'weekly' and wd in (days or ()))


def remind_next(due, repeat, days=None):
    """The next time a repeating reminder comes up after `due`, at the same clock time (None if it never does).
    Looks 34 days ahead so monthly/holiday reminders never miss."""
    d = dt.datetime.fromtimestamp(due, LOCAL_TZ)
    for i in range(1, 35):
        n = d + dt.timedelta(days=i)
        if _repeat_hits(n, repeat, days):
            return n.timestamp()
    return None


def repeat_label(m):
    r = m.get('repeat') if isinstance(m, dict) else None
    if r == 'daily':
        return '每天'
    if r == 'workdays':
        return '工作日'
    if r == 'weekly':
        return '每周' + ''.join(WEEKDAY_CN[d - 1] for d in (m.get('days') or []) if type(d) is int and 1 <= d <= 7)
    if r == 'monthly' and m.get('days'):
        return f"每月{m['days'][0]}号"
    return ''


def remind_due(at=None, day=None, time_s=None, in_minutes=None, now=None, repeat=False):
    """When a reminder is due (epoch seconds) from 'YYYY-MM-DD HH:MM' / day ('today'|'tomorrow'|'后天'|YYYY-MM-DD)
    + 'HH:MM' / minutes from now. A bare HH:MM that has passed today means tomorrow. None if invalid."""
    now = time.time() if now is None else now
    if in_minutes is not None and not isinstance(in_minutes, bool):
        try:
            mins = float(in_minutes)
        except (TypeError, ValueError, OverflowError):
            return None
        return now + mins * 60 if math.isfinite(mins) and 1 <= mins <= REMIND_AHEAD_MAX / 60 else None
    if isinstance(at, str) and at.strip():
        m = re.match(r'^\s*(\d{4}-\d{1,2}-\d{1,2})[ T](\d{1,2})[:：](\d{2})', at)
        if not m:
            m2 = re.match(r'^\s*(\d{1,2})[:：](\d{2})\s*$', at)
            if not m2:
                return None
            time_s, day = f'{m2.group(1)}:{m2.group(2)}', day
        else:
            day, time_s = m.group(1), f'{m.group(2)}:{m.group(3)}'
    m = re.match(r'^\s*(\d{1,2})[:：点](\d{1,2})?\s*$', str(time_s or ''))
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2) or 0)
    if h > 23 or mi > 59:
        return None
    base = dt.datetime.fromtimestamp(now, LOCAL_TZ)
    d = str(day or '').strip().lower()
    if d in ('', 'today', '今天'):
        target = base.replace(hour=h, minute=mi, second=0, microsecond=0)
        if (not d or repeat) and target.timestamp() <= now + 30:
            target += dt.timedelta(days=1)
    elif d in ('tomorrow', '明天', '明早', '明晚'):
        target = (base + dt.timedelta(days=1)).replace(hour=h, minute=mi, second=0, microsecond=0)
    elif d in ('后天', '大后天'):
        target = (base + dt.timedelta(days=2 if d == '后天' else 3)).replace(hour=h, minute=mi, second=0, microsecond=0)
    else:
        try:
            y, mo, dd = (int(x) for x in d.split('-'))
            target = dt.datetime(y, mo, dd, h, mi, tzinfo=LOCAL_TZ)
        except (TypeError, ValueError):
            return None
    t = target.timestamp()
    return t if now + 30 <= t <= now + REMIND_AHEAD_MAX else None


# ---- 2026-11-30 Claude：和风天气 JWT（和风从 2027 年起限制 API KEY 方式的每日请求量，推荐 JWT）----
# 设备上的 Ed25519 私钥 + 和风控制台给的「凭据ID」(kid)、「项目ID」(sub) 和「开发者ID」(iss，控制台-设置里 Q 开头的
# 10 位；11-30 晚核对官方文档补上，没有它和风一律 401) 写在 jwt.json 里。配好就用 JWT；
# 没配、签名失败或者和风拒绝（401/403）时照旧用 API KEY。签名用系统 openssl（这个 venv 没有 cryptography）。
QW_JWT_DIR = Path(os.environ.get('HOME_QW_JWT_DIR', '/home/ubuntu/.config/thinksmart-qweather'))
QW_JWT_TTL = 900
_QW_ID_RE = re.compile(r'[A-Za-z0-9_-]{4,64}')
_QW_JWT = {'sig': None, 'cfg': None, 'token': None, 'exp_mono': 0.0, 'bad_until_mono': 0.0, 'wall_offset': None}
_QW_JWT_LOCK = threading.Lock()


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b'=').decode('ascii')


def _qw_key_sig():
    if QW_JWT_DIR.is_symlink():
        return None
    kp = QW_JWT_DIR / 'ed25519-private.pem'
    try:
        st = os.lstat(kp)
        if stat.S_ISREG(st.st_mode) and 0 < st.st_size <= 4096:
            return (st.st_ino, st.st_mtime_ns, st.st_size)
    except OSError:
        pass
    return None


def _qw_jwt_cfg():
    if QW_JWT_DIR.is_symlink():
        _QW_JWT.update(sig=None, cfg=None, token=None)
        return None
    p = QW_JWT_DIR / 'jwt.json'
    try:
        st = os.lstat(p)
        if not stat.S_ISREG(st.st_mode):
            raise OSError('not regular')
    except OSError:
        _QW_JWT.update(sig=None, cfg=None, token=None)
        return None
    ksig = _qw_key_sig()
    if ksig is None:
        _QW_JWT.update(sig=None, cfg=None, token=None)
        return None
    sig = (st.st_ino, st.st_mtime_ns, st.st_size, ksig)
    if _QW_JWT['sig'] != sig:
        cfg = None
        with contextlib.suppress(OSError, ValueError, TypeError, AttributeError, UnicodeDecodeError):
            d = json.loads(_read_regular_bytes(p, 4096).decode('utf-8'))
            kid, sub = str(d.get('kid') or '').strip(), str(d.get('sub') or '').strip()
            iss = str(d.get('iss') or '').strip()
            if _QW_ID_RE.fullmatch(kid) and _QW_ID_RE.fullmatch(sub) and _QW_ID_RE.fullmatch(iss):
                cfg = {'kid': kid, 'sub': sub, 'iss': iss}
        _QW_JWT.update(sig=sig, cfg=cfg, token=None, exp_mono=0.0, bad_until_mono=0.0, wall_offset=None)
    return _QW_JWT['cfg']


def qweather_jwt():
    """A cached JWT for QWeather, or None (not configured / pre-NTP / signing failed / rejected in the last 10 min)."""
    with _QW_JWT_LOCK:
        cfg = _qw_jwt_cfg()
        now = time.time()
        mono = time.monotonic()
        if not cfg:
            return None
        # Cold boot before NTP sync: avoid minting expired 1970 tokens that trigger 401 lockout
        if now < 1700000000:
            return None
        cur_offset = now - mono
        prev_offset = _QW_JWT.get('wall_offset')
        if prev_offset is not None and abs(cur_offset - prev_offset) > 60.0:
            # NTP stepped the wall clock significantly; invalidate cached token & stale lockout
            _QW_JWT.update(token=None, exp_mono=0.0, bad_until_mono=0.0, wall_offset=cur_offset)
        if mono < _QW_JWT['bad_until_mono']:
            return None
        if _QW_JWT['token'] and mono < _QW_JWT['exp_mono'] - 120:
            return _QW_JWT['token']
        head = _b64url(json.dumps({'alg': 'EdDSA', 'kid': cfg['kid']}, separators=(',', ':')).encode())
        body = _b64url(json.dumps({'iss': cfg['iss'], 'sub': cfg['sub'], 'iat': int(now) - 30, 'exp': int(now) + QW_JWT_TTL},
                                  separators=(',', ':')).encode())
        signing = f'{head}.{body}'
        sig = b''
        try:
            import tempfile
            shm_dir = '/dev/shm' if os.path.isdir('/dev/shm') and not os.path.islink('/dev/shm') else None
            with tempfile.NamedTemporaryFile(prefix='qwjwt-', dir=shm_dir) as tf:
                tf.write(signing.encode('ascii'))
                tf.flush()
                r = subprocess.run(['openssl', 'pkeyutl', '-sign', '-rawin', '-inkey',
                                    str(QW_JWT_DIR / 'ed25519-private.pem'), '-in', tf.name],
                                   capture_output=True, timeout=5, check=False)
                sig = r.stdout if r.returncode == 0 else b''
        except (OSError, subprocess.SubprocessError):
            sig = b''
        if len(sig) != 64:
            _QW_JWT.update(bad_until_mono=mono + 600.0, wall_offset=cur_offset)
            LOG.warning('和风天气 JWT 签名失败，10 分钟内先用 API KEY')
            return None
        _QW_JWT.update(token=f'{signing}.{_b64url(sig)}', exp_mono=mono + QW_JWT_TTL, wall_offset=cur_offset)
        return _QW_JWT['token']


def qweather_jwt_rejected():
    now = time.time()
    mono = time.monotonic()
    with _QW_JWT_LOCK:
        _QW_JWT.update(token=None, exp_mono=0.0, bad_until_mono=mono + 600.0, wall_offset=now - mono)
    LOG.warning('和风天气拒绝了 JWT（401/403），10 分钟内先用 API KEY')


def qweather_headers(key):
    """(headers, used_jwt): JWT when configured, otherwise the API KEY header."""
    tok = qweather_jwt()
    if tok:
        return {'Authorization': f'Bearer {tok}'}, True
    return ({'X-QW-Api-Key': key} if key else {}), False


_WEATHER_CREDS_CACHE = {}


def weather_credentials(path=HUB_CONFIG):
    """api_host / api_key of plugins.get_weather in the hub's private YAML (no YAML lib needed)."""
    p = Path(path)
    sig = None
    try:
        st = os.lstat(p)
        if not stat.S_ISREG(st.st_mode) or st.st_size > 1024 * 1024:
            return None, None
        sig = (st.st_ino, st.st_mtime_ns, st.st_size)
        hit = _WEATHER_CREDS_CACHE.get(str(p))
        if hit and hit[0] == sig:
            return hit[1]
    except OSError:
        return None, None
    try:
        text = _read_regular_bytes(p, 1024 * 1024).decode('utf-8')
    except (OSError, UnicodeDecodeError):
        return None, None
    host = key = None
    if text.lstrip().startswith('{'):
        with contextlib.suppress(ValueError, TypeError):
            d = json.loads(text)
            if isinstance(d, dict):
                gw = (d.get('plugins') if isinstance(d.get('plugins'), dict) else {}).get('get_weather') or d.get('get_weather')
                if isinstance(gw, dict):
                    if gw.get('api_host') is not None:
                        host = str(gw['api_host']).strip()
                    if gw.get('api_key') is not None:
                        key = str(gw['api_key']).strip()
    if host is None and key is None:
        base = None
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith('#'):
                continue
            indent = len(line) - len(line.lstrip(' '))
            if base is None:
                if re.match(r'^get_weather\s*:\s*(#.*)?$', stripped):
                    base = indent
                continue
            if indent <= base:
                break
            m = re.match(r'^(api_host|api_key)\s*:\s*["\']?([^"\'#\s]+)', stripped)
            if m:
                if m.group(1) == 'api_host':
                    host = m.group(2)
                else:
                    key = m.group(2)
    if host:
        host = host.lower().removeprefix('https://').removeprefix('http://').strip('/')
        if not QW_HOST_RE.fullmatch(host):
            host = None
    if key and not re.fullmatch(r'[A-Za-z0-9_-]{8,128}', key):
        key = None
    res = (host, key)
    if sig is not None:
        if len(_WEATHER_CREDS_CACHE) > 8:
            _WEATHER_CREDS_CACHE.clear()
        _WEATHER_CREDS_CACHE[str(p)] = (sig, res)
    return res


_WEATHER_UNAVAILABLE = {'ok': False, 'error': '天气暂时不可用'}


def _carry_hourly(old, now_ts):
    """2026-12-03 Claude：这次没取到逐小时预报时，沿用同一城市上次取到的那份（原始数据不超过 3 小时），
    去掉已经过去的整点。返回 (列表, 那份数据最初取到的时间)；用不上时返回 ([], 0)。"""
    if not isinstance(old, dict) or not old.get('ok'):
        return [], 0
    hourly = old.get('hourly')
    try:
        old_ts = int(old.get('updated') or 0)
        src_ts = int(old.get('hourly_at') or old_ts)
        now_i = int(now_ts)
    except (TypeError, ValueError):
        return [], 0
    if not isinstance(hourly, list) or not hourly or not old_ts or not 0 <= now_i - src_ts <= 3 * 3600:
        return [], 0
    drop = now_i // 3600 - old_ts // 3600   # 中国时区整点和 UTC 整点对齐
    if drop < 0:
        return [], 0
    rest = hourly[drop:]
    return (rest, src_ts) if len(rest) >= 12 else ([], 0)


# 2026-12-23 Claude r108：气象预警。原来预警接口只要有一次没通，屏幕上的预警就消失 15 分钟。
_ALERT_RANK = {'red': 4, 'orange': 3, 'yellow': 2, 'blue': 1}
_ALERT_CN = {'red': '红色', 'orange': '橙色', 'yellow': '黄色', 'blue': '蓝色'}
ALERT_KEEP = 6 * 3600
ALERT_MAX = 6


def _clean_alerts(raw) -> list[dict]:
    s = lambda v, lim: str(v).strip()[:lim] if v is not None else ''
    out = []
    for al in raw if isinstance(raw, list) else []:
        if not isinstance(al, dict):
            continue
        ev, col, mt = al.get('eventType'), al.get('color'), al.get('messageType')
        name = s(ev.get('name') if isinstance(ev, dict) else ev, 20)
        code = s(col.get('code') if isinstance(col, dict) else al.get('severity'), 12).lower()
        title = s(al.get('headline') or al.get('title') or name, 60)
        if not title:
            continue
        lifted = s(mt.get('code') if isinstance(mt, dict) else mt, 12).lower() == 'cancel' or '解除' in title
        ends = 0
        with contextlib.suppress(ValueError, TypeError, OverflowError, OSError):
            exp_raw = s(al.get('expireTime'), 40)
            if exp_raw:
                ends = int(dt.datetime.fromisoformat(exp_raw.replace('Z', '+00:00')).timestamp())
        out.append({
            'title': title, 'type': name, 'color': code, 'text': s(al.get('description') or al.get('text'), 500),
            'short': f'{name}{_ALERT_CN[code]}预警' if name and code in _ALERT_CN else (f'{name}预警' if name else title[:16]),
            'lifted': lifted, 'ends': ends,
        })
    out.sort(key=lambda a: (a['lifted'], -_ALERT_RANK.get(a['color'], 0)))
    return out[:ALERT_MAX]


def _live_alerts(det, now_ts) -> list[dict]:
    if not isinstance(det, dict) or not det.get('ok'):
        return []
    try:
        age = int(now_ts) - int(det.get('alerts_at') or 0)
    except (TypeError, ValueError):
        return []
    if not 0 <= age <= ALERT_KEEP:
        return []
    return [a for a in det.get('alerts') or [] if isinstance(a, dict) and not a.get('lifted') and not (a.get('ends') and a['ends'] <= now_ts)]


def _weather_now_view(w, now_ts) -> tuple[tuple, dict]:
    zone = None
    with contextlib.suppress(Exception):
        zone = ZoneInfo(str(w['tz'])) if w.get('tz') else None
    try:
        today = dt.datetime.fromtimestamp(now_ts, zone or LOCAL_TZ).date().isoformat()
    except (OverflowError, OSError, ValueError):
        return ('',), {}
    daily = w.get('daily') if isinstance(w.get('daily'), list) else []
    rest = [d for d in daily if not isinstance(d, dict) or not d.get('date') or str(d['date']) >= today]
    out = {'daily': rest} if rest and len(rest) != len(daily) else {}
    al = w.get('alerts') if isinstance(w.get('alerts'), list) else []
    good = [a for a in al if not (isinstance(a, dict) and a.get('ends') and a['ends'] <= now_ts)]
    if len(good) != len(al):
        out['alerts'] = good
    return (len(out.get('daily', daily)), len(good)), out


def _city_ready(slot, now_m, hour) -> bool:
    s = slot or {}
    return bool(s.get('data')) and s.get('fetched') is not None and (now_m - s['fetched'] < 1800 or hour < 6)


def _alert_brief(det, now_ts):
    live = _live_alerts(det, now_ts)
    if not live:
        return None
    a = live[0]
    return {'type': a.get('type') or '', 'color': a.get('color') or '', 'short': a.get('short') or a.get('title') or '气象预警', 'n': len(live)}


_POLLUTANT_LABELS = {
    'pm2p5': 'PM2.5', 'pm25': 'PM2.5', 'pm10': 'PM10',
    'no2': 'NO₂', 'o3': 'O₃', 'so2': 'SO₂', 'co': 'CO',
}


def weather_cities():
    cfg = load_config()
    home = cfg['city']
    out = [home]
    for c in cfg.get('extra_cities', EXTRA_WEATHER_CITIES):
        if c and c not in out:
            out.append(c)
    return out


_BUILTIN_CITY_CATALOG = (
    ('呼和浩特', '呼和浩特', '内蒙古自治区', 'huhehaote hhht neimenggu'),
    ('包头', '包头', '内蒙古自治区', 'baotou bt'),
    ('鄂尔多斯', '鄂尔多斯', '内蒙古自治区', 'eerduosi eeds ordos'),
    ('临河', '巴彦淖尔', '内蒙古自治区', 'linhe lh bayannaoer byne'),
    ('巴彦淖尔', '巴彦淖尔', '内蒙古自治区', 'bayannaoer byne'),
    ('乌兰察布', '乌兰察布', '内蒙古自治区', 'wulanchabu wlcb jining'),
    ('赤峰', '赤峰', '内蒙古自治区', 'chifeng cf'),
    ('通辽', '通辽', '内蒙古自治区', 'tongliao tl'),
    ('呼伦贝尔', '呼伦贝尔', '内蒙古自治区', 'hulunbeier hlbe hailaer'),
    ('乌海', '乌海', '内蒙古自治区', 'wuhai wh'),
    ('北京', '北京', '北京市', 'beijing bj'),
    ('上海', '上海', '上海市', 'shanghai sh'),
    ('广州', '广州', '广东省', 'guangzhou gz'),
    ('深圳', '深圳', '广东省', 'shenzhen sz'),
    ('天津', '天津', '天津市', 'tianjin tj'),
    ('重庆', '重庆', '重庆市', 'chongqing cq'),
    ('杭州', '杭州', '浙江省', 'hangzhou hz'),
    ('南京', '南京', '江苏省', 'nanjing nj'),
    ('苏州', '苏州', '江苏省', 'suzhou sz'),
    ('成都', '成都', '四川省', 'chengdu cd'),
    ('武汉', '武汉', '湖北省', 'wuhan wh'),
    ('西安', '西安', '陕西省', 'xian xa'),
    ('郑州', '郑州', '河南省', 'zhengzhou zz'),
    ('长沙', '长沙', '湖南省', 'changsha cs'),
    ('青岛', '青岛', '山东省', 'qingdao qd'),
    ('济南', '济南', '山东省', 'jinan jn'),
    ('沈阳', '沈阳', '辽宁省', 'shenyang sy'),
    ('大连', '大连', '辽宁省', 'dalian dl'),
    ('长春', '长春', '吉林省', 'changchun cc'),
    ('哈尔滨', '哈尔滨', '黑龙江省', 'haerbin heb harbin'),
    ('石家庄', '石家庄', '河北省', 'shijiazhuang sjz'),
    ('太原', '太原', '山西省', 'taiyuan ty'),
    ('兰州', '兰州', '甘肃省', 'lanzhou lz'),
    ('银川', '银川', '宁夏回族自治区', 'yinchuan yc'),
    ('西宁', '西宁', '青海省', 'xining xn'),
    ('乌鲁木齐', '乌鲁木齐', '新疆维吾尔自治区', 'wulumuqi wlmq urumqi'),
    ('厦门', '厦门', '福建省', 'xiamen xm'),
    ('福州', '福州', '福建省', 'fuzhou fz'),
    ('合肥', '合肥', '安徽省', 'hefei hf'),
    ('南昌', '南昌', '江西省', 'nanchang nc'),
    ('昆明', '昆明', '云南省', 'kunming km'),
    ('贵阳', '贵阳', '贵州省', 'guiyang gy'),
    ('南宁', '南宁', '广西壮族自治区', 'nanning nn'),
    ('海口', '海口', '海南省', 'haikou hk'),
    ('三亚', '三亚', '海南省', 'sanya sy'),
    ('拉萨', '拉萨', '西藏自治区', 'lasa ls lhasa'),
    ('香港', '香港', '香港特别行政区', 'xianggang xg hongkong hk'),
    ('澳门', '澳门', '澳门特别行政区', 'aomen am macau'),
    ('台北', '台北', '台湾省', 'taibei tb taipei'),
)


def _format_city_sub(name: str, adm2: str, adm1: str, country: str = '') -> str:
    parts = []
    for p in (adm2, adm1):
        if p and p != name and p not in parts:
            parts.append(p)
    if not parts and adm1:
        parts.append(adm1)
    if country and country not in ('中国', '') and country not in parts:
        parts.append(country)
    return ' · '.join(parts)


def _builtin_city_search(query: str, limit: int = 10) -> list[dict]:
    q = (query or '').strip().lower()
    if not q:
        return []
    out = []
    for name, adm2, adm1, py in _BUILTIN_CITY_CATALOG:
        hay = f'{name} {adm2} {adm1} {py}'.lower()
        if q in hay:
            out.append({
                'name': name,
                'adm2': adm2,
                'adm1': adm1,
                'sub': _format_city_sub(name, adm2, adm1, '中国'),
            })
            if len(out) >= limit:
                break
    return out


class Weather:
    def __init__(self):
        self.data = None
        self.fetched = None
        self.failed = None
        self.failed_city = None
        self.detail = None
        self.detail_fetched = None
        self.detail_failed = None
        self.loc = None
        self.locs = {}
        self.detail_map = {}
        self.detail_locks = {}
        self.seq = 0
        self.detail_seq = 0
        self.last_force = 0.0
        self.cred_sig = None
        self.cfg_sig = None
        self.lock = asyncio.Lock()

    def _sync_creds(self):
        with _QW_JWT_LOCK:
            jwt_ready = _qw_jwt_cfg() is not None
            jwt_sig = _QW_JWT.get('sig')
        cur = (*weather_credentials(), jwt_sig if jwt_ready else None)
        if self.cred_sig is not None and cur != self.cred_sig:
            if cur[0] != self.cred_sig[0]:
                self.loc = None
                self.locs.clear()
            self.fetched = None
            self.failed = None
            self.failed_city = None
            self.detail_fetched = None
            self.detail_failed = None
            for slot in self.detail_map.values():
                slot['fetched'] = None
                slot['failed'] = None
                slot['last_force'] = 0.0
            self.last_force = 0.0
        self.cred_sig = cur
        cities_now = tuple(weather_cities())
        if self.cfg_sig is not None and cities_now != self.cfg_sig:
            self.last_force = 0.0
            for slot in self.detail_map.values():
                slot['last_force'] = 0.0
            if not cities_now or not self.cfg_sig or cities_now[0] != self.cfg_sig[0]:
                self.fetched = None
                self.failed = None
                self.failed_city = None
        self.cfg_sig = cities_now

    async def _get(self, session, host, key, path, params=None):
        await asyncio.get_running_loop().run_in_executor(_IO_POOL, qweather_jwt)
        hdrs, used_jwt = qweather_headers(key)  # 2026-11-30 Claude：配了 JWT 就用 JWT
        if not hdrs:
            raise ConnectionError('weather credentials missing')
        core_path = path in ('/geo/v2/city/lookup', '/v7/weather/now', '/v7/weather/3d')
        for attempt in (0, 1):
            async with session.get(f'https://{host}{path}', params=params or {}, headers=hdrs,
                                   timeout=aiohttp.ClientTimeout(total=12, sock_connect=6), allow_redirects=False) as r:
                if used_jwt and attempt == 0 and r.status in (401, 403):
                    if r.status == 401 or (core_path and bool(key)):
                        qweather_jwt_rejected()
                    if not key:
                        raise ConnectionError(f'weather HTTP {r.status}')
                    hdrs, used_jwt = {'X-QW-Api-Key': key}, False
                    continue
                raw = await _read_bounded(r.content, 512 * 1024)
                if len(raw) > 512 * 1024 or r.status != 200:
                    raise ConnectionError(f'weather HTTP {r.status}')
                data = json.loads(raw.decode('utf-8'))
                code_s = str(data.get('code')) if isinstance(data, dict) and 'code' in data else ''
                if used_jwt and attempt == 0 and code_s in ('401', '403'):
                    if code_s == '401' or (core_path and bool(key)):
                        qweather_jwt_rejected()
                    if key:
                        hdrs, used_jwt = {'X-QW-Api-Key': key}, False
                        continue
                if not isinstance(data, dict) or (code_s and code_s != '200'):
                    raise ConnectionError(f"weather code {data.get('code') if isinstance(data, dict) else '?'}")
                return data
        raise ConnectionError('weather HTTP auth')

    async def _ensure_loc(self, session, host, key, city):
        cached = self.locs.get(city)
        if not cached and self.loc and self.loc.get('query') == city:
            cached = self.loc
            if len(self.locs) >= 12:
                self.locs.clear()
            self.locs[city] = cached
        if not cached:
            geo = await self._get(session, host, key, '/geo/v2/city/lookup', {'location': city, 'number': 1, 'lang': 'zh'})
            first = (geo.get('location') or [None])[0]
            if not isinstance(first, dict) or not first.get('id'):
                raise RuntimeError('city not found')
            cached = {
                'query': city,
                'id': str(first['id']),
                'name': str(first.get('name') or city)[:20],
                'adm1': str(first.get('adm1') or '')[:20],
                'adm2': str(first.get('adm2') or '')[:20],
                'lat': first.get('lat'),
                'lon': first.get('lon'),
            }
            if len(self.locs) >= 12:
                self.locs.clear()
            self.locs[city] = cached
        return cached

    async def search_cities(self, session, query: str) -> list[dict]:
        q = (query or '').strip()[:30]
        if not q:
            return []
        host, key = weather_credentials()
        await asyncio.get_running_loop().run_in_executor(_IO_POOL, qweather_jwt)
        hdrs, used_jwt = qweather_headers(key)  # 2026-11-30 Claude
        if host and hdrs:
            try:
                for attempt in (0, 1):
                    async with session.get(
                        f'https://{host}/geo/v2/city/lookup',
                        params={'location': q, 'number': 12, 'lang': 'zh'},
                        headers=hdrs,
                        timeout=aiohttp.ClientTimeout(total=6, sock_connect=4),
                        allow_redirects=False,
                    ) as r:
                        if used_jwt and attempt == 0 and r.status in (401, 403):
                            if r.status == 401 or bool(key):
                                qweather_jwt_rejected()
                            if key:
                                hdrs, used_jwt = {'X-QW-Api-Key': key}, False
                                continue
                            break
                        raw = await _read_bounded(r.content, 256 * 1024)
                        if r.status == 200 and len(raw) <= 256 * 1024:
                            data = json.loads(raw.decode('utf-8'))
                            code = str((data or {}).get('code') or '')
                            if used_jwt and attempt == 0 and code in ('401', '403'):
                                if code == '401' or bool(key):
                                    qweather_jwt_rejected()
                                if key:
                                    hdrs, used_jwt = {'X-QW-Api-Key': key}, False
                                    continue
                                break
                            if code == '200':
                                seen = set()
                                items = []
                                for loc in (data.get('location') or []):
                                    if not isinstance(loc, dict) or not loc.get('id'):
                                        continue
                                    name = str(loc.get('name') or '').strip()[:20]
                                    if not name or name in seen:
                                        continue
                                    seen.add(name)
                                    adm2 = str(loc.get('adm2') or '').strip()[:20]
                                    adm1 = str(loc.get('adm1') or '').strip()[:20]
                                    country = str(loc.get('country') or '').strip()[:20]
                                    if name not in self.locs:
                                        if len(self.locs) >= 24:
                                            self.locs.clear()
                                        self.locs[name] = {
                                            'query': name,
                                            'id': str(loc['id']),
                                            'name': name,
                                            'adm1': adm1,
                                            'adm2': adm2,
                                            'lat': loc.get('lat'),
                                            'lon': loc.get('lon'),
                                        }
                                    items.append({
                                        'name': name,
                                        'adm2': adm2,
                                        'adm1': adm1,
                                        'sub': _format_city_sub(name, adm2, adm1, country),
                                    })
                                    if len(items) >= 10:
                                        break
                                return items
                            if code in ('404', '204'):
                                return _builtin_city_search(q)
                        break
            except Exception:
                pass
        return _builtin_city_search(q)

    async def get_with_seq(self, session, force=False):
        self._sync_creds()
        now = time.monotonic()
        city = load_config()['city']
        same_city = bool(self.loc and self.loc.get('query') == city)
        failed_same = self.failed_city == city
        allow_force = bool(force and (self.last_force == 0.0 or now - self.last_force >= 20.0))
        d, s = self.data, self.seq
        if not allow_force:
            if same_city and d and self.fetched is not None and now - self.fetched < WEATHER_TTL:
                return d, s
            if failed_same and self.failed is not None and now - self.failed < WEATHER_RETRY:
                return (d, s) if (d and same_city) else (_WEATHER_UNAVAILABLE, 0)
        async with self.lock:
            now = time.monotonic()
            city = load_config()['city']
            same_city = bool(self.loc and self.loc.get('query') == city)
            failed_same = self.failed_city == city
            allow_force = bool(force and (self.last_force == 0.0 or now - self.last_force >= 20.0))
            if not allow_force:
                if same_city and self.data and self.fetched is not None and now - self.fetched < WEATHER_TTL:
                    return self.data, self.seq
                if failed_same and self.failed is not None and now - self.failed < WEATHER_RETRY:
                    return (self.data, self.seq) if (self.data and same_city) else (_WEATHER_UNAVAILABLE, 0)
            else:
                self.last_force = now
            try:
                self.data = await self._fetch(session)
                self.fetched = time.monotonic()
                self.failed = None
                self.failed_city = None
                self.seq += 1
                base_u = (self.data or {}).get('updated') or 0
                home_slot = (self.detail_map or {}).get(city)
                if isinstance(home_slot, dict) and home_slot.get('data') and ((home_slot['data'].get('updated') or 0) < base_u):
                    home_slot['fetched'] = None
            except Exception as exc:
                self.failed = time.monotonic()
                self.failed_city = city
                LOG.warning('weather refresh failed: %s', type(exc).__name__)
            return (self.data, self.seq) if (self.data and self.loc and self.loc.get('query') == city) else (_WEATHER_UNAVAILABLE, 0)

    async def get(self, session):
        d, _ = await self.get_with_seq(session)
        return d

    def _slot(self, city):
        slot = self.detail_map.get(city)
        if slot is None:
            if len(self.detail_map) >= 12:
                for k in list(self.detail_map.keys()):
                    lk = self.detail_locks.get(k)
                    if lk is None or not lk.locked():
                        self.detail_map.pop(k, None)
                        self.detail_locks.pop(k, None)
                        if len(self.detail_map) < 12:
                            break
            slot = {'data': None, 'fetched': None, 'failed': None, 'seq': 0, 'last_force': 0.0}
            self.detail_map[city] = slot
        return slot

    async def get_detail_with_seq(self, session, force=False, city=None):
        self._sync_creds()
        home_city = load_config()['city']
        target = (city or home_city).strip() or home_city
        is_home = (target == home_city)
        now = time.monotonic()
        slot = self._slot(target)
        lf = self.last_force if is_home else slot['last_force']
        allow_force = bool(force and (lf == 0.0 or now - lf >= 20.0))
        if not allow_force:
            if slot['data'] and slot['fetched'] is not None and now - slot['fetched'] < slot.get('ttl', WEATHER_TTL):
                return slot['data'], slot['seq']
            if slot['failed'] is not None and now - slot['failed'] < WEATHER_RETRY:
                return (slot['data'], slot['seq']) if slot['data'] else (_WEATHER_UNAVAILABLE, 0)
        lk = self.lock if is_home else self.detail_locks.setdefault(target, asyncio.Lock())
        async with lk:
            now = time.monotonic()
            slot = self._slot(target)
            lf = self.last_force if is_home else slot['last_force']
            allow_force = bool(force and (lf == 0.0 or now - lf >= 20.0))
            if not allow_force:
                if slot['data'] and slot['fetched'] is not None and now - slot['fetched'] < slot.get('ttl', WEATHER_TTL):
                    return slot['data'], slot['seq']
                if slot['failed'] is not None and now - slot['failed'] < WEATHER_RETRY:
                    return (slot['data'], slot['seq']) if slot['data'] else (_WEATHER_UNAVAILABLE, 0)
            else:
                slot['last_force'] = now
                if is_home:
                    self.last_force = now
            try:
                base, det = await self._fetch_detail(session, city=target)
                h24_missing = not det.get('hourly')
                if h24_missing:
                    # 2026-12-03 Claude：逐小时预报这次没取到：先沿用上次的，5 分钟后再取（原来空着缓存 15 分钟）
                    det['hourly'], det['hourly_at'] = _carry_hourly(slot['data'], det.get('updated') or time.time())
                missed = det.pop('_missed', None) or ()
                if missed:
                    old_det, ts_now = slot['data'] or {}, time.time()
                    if 'alerts' in missed:
                        det['alerts'] = _live_alerts(old_det, ts_now)
                        det['alerts_at'] = int(old_det.get('alerts_at') or 0) if det['alerts'] else 0
                    if 'indices' in missed and [d.get('date') for d in (old_det.get('daily') or [])[:1]] == [d.get('date') for d in (det.get('daily') or [])[:1]]:
                        det['indices'] = old_det.get('indices') or []
                t_mono = time.monotonic()
                slot['data'] = det
                slot['fetched'] = t_mono
                slot['ttl'] = WEATHER_H24_RETRY if (h24_missing or missed) else WEATHER_TTL
                slot['failed'] = None
                slot['seq'] += 1
                if is_home and load_config()['city'] == target:
                    self.loc = self.locs.get(target)
                    self.data = base
                    self.fetched = t_mono
                    self.failed = None
                    self.failed_city = None
                    self.seq += 1
                    self.detail = det
                    self.detail_fetched = t_mono
                    self.detail_failed = None
                    self.detail_seq = slot['seq']
            except Exception as exc:
                slot['failed'] = time.monotonic()
                if is_home and load_config()['city'] == target:
                    self.detail_failed = slot['failed']
                LOG.warning('weather detail refresh failed (%s): %s', target, type(exc).__name__)
            return (slot['data'], slot['seq']) if slot['data'] else (_WEATHER_UNAVAILABLE, 0)

    @staticmethod
    def _wmo_to_qw(code, is_day=1):
        c = int(code) if code is not None else -1
        night = (is_day == 0)
        if c == 0:
            return ('150' if night else '100', '晴')
        if c in (1, 2):
            return ('151' if night else '101', '多云')
        if c == 3:
            return ('104', '阴')
        if c in (45, 48):
            return ('501', '雾')
        if c in (51, 53, 55, 56, 57):
            return ('309', '毛毛雨')
        if c in (61, 80):
            return ('305', '小雨')
        if c in (63, 81):
            return ('306', '中雨')
        if c in (65, 82):
            return ('307', '大雨')
        if c in (66, 67):
            return ('313', '冻雨')
        if c in (71, 77, 85):
            return ('400', '小雪')
        if c == 73:
            return ('401', '中雪')
        if c in (75, 86):
            return ('402', '大雪')
        if c in (95, 96, 99):
            return ('302', '雷阵雨')
        return ('101', '多云')

    @staticmethod
    def _wind_dir_zh(deg):
        if deg is None:
            return ''
        dirs = ('北风', '东北风', '东风', '东南风', '南风', '西南风', '西风', '西北风')
        return dirs[int((float(deg) + 22.5) // 45) % 8]

    @staticmethod
    def _wind_scale_kmh(kmh):
        if kmh is None:
            return ''
        v = float(kmh)
        thresholds = (1, 5, 11, 19, 28, 38, 49, 61, 74, 88, 102, 117)
        for idx, th in enumerate(thresholds):
            if v <= th:
                return str(idx)
        return '12'

    @staticmethod
    def _aqi_cat(aqi_val):
        v = int(round(float(aqi_val)))
        if v <= 50:
            return '优'
        if v <= 100:
            return '良'
        if v <= 150:
            return '轻度污染'
        if v <= 200:
            return '中度污染'
        if v <= 300:
            return '重度污染'
        return '严重污染'

    async def _ensure_open_meteo_loc(self, session, city: str) -> dict:
        cached = self.locs.get(city)
        if cached and cached.get('lat') is not None and cached.get('lon') is not None:
            return cached
        fallback_coords = {
            '无锡': ('无锡', '江苏省', '无锡市', 31.57, 120.30),
            '北京': ('北京', '北京市', '北京市', 39.90, 116.41),
            '上海': ('上海', '上海市', '上海市', 31.23, 121.47),
            '广州': ('广州', '广东省', '广州市', 23.13, 113.26),
            '深圳': ('深圳', '广东省', '深圳市', 22.54, 114.06),
            '南京': ('南京', '江苏省', '南京市', 32.06, 118.80),
            '苏州': ('苏州', '江苏省', '苏州市', 31.30, 120.59),
            '杭州': ('杭州', '浙江省', '杭州市', 30.27, 120.15),
        }
        loc = None
        try:
            async with session.get(
                'https://geocoding-api.open-meteo.com/v1/search',
                params={'name': city, 'count': 3, 'language': 'zh', 'format': 'json'},
                timeout=aiohttp.ClientTimeout(total=8, sock_connect=5),
            ) as r:
                if r.status == 200:
                    raw = await _read_bounded(r.content, 131072)
                    data = json.loads(raw.decode('utf-8'))
                    results = data.get('results') or []
                    pick = next((x for x in results if x.get('country_code') == 'CN'), results[0] if results else None)
                    if isinstance(pick, dict) and pick.get('latitude') is not None:
                        loc = {
                            'query': city,
                            'id': f"om:{pick['latitude']:.2f},{pick['longitude']:.2f}",
                            'name': str(pick.get('name') or city)[:20],
                            'adm1': str(pick.get('admin1') or '')[:20],
                            'adm2': str(pick.get('admin2') or '')[:20],
                            'lat': float(pick['latitude']),
                            'lon': float(pick['longitude']),
                        }
        except Exception:
            pass
        if loc is None and city in fallback_coords:
            nm, a1, a2, la, lo = fallback_coords[city]
            loc = {'query': city, 'id': f'om:{la:.2f},{lo:.2f}', 'name': nm, 'adm1': a1, 'adm2': a2, 'lat': la, 'lon': lo}
        if loc is None:
            raise RuntimeError(f'open-meteo city not found: {city}')
        if len(self.locs) >= 12:
            self.locs.clear()
        self.locs[city] = loc
        return loc

    async def _fetch_open_meteo(self, session, city=None):
        city = (city or load_config()['city']).strip()
        loc = await self._ensure_open_meteo_loc(session, city)
        lat, lon = float(loc['lat']), float(loc['lon'])
        fc_params = {
            'latitude': f'{lat:.4f}',
            'longitude': f'{lon:.4f}',
            'current': 'temperature_2m,relative_humidity_2m,apparent_temperature,is_day,precipitation,weather_code,cloud_cover,surface_pressure,wind_speed_10m,wind_direction_10m',
            'hourly': 'temperature_2m,precipitation_probability,weather_code,wind_speed_10m,wind_direction_10m,is_day',
            'daily': 'weather_code,temperature_2m_max,temperature_2m_min,sunrise,sunset,uv_index_max,precipitation_sum,wind_speed_10m_max,wind_direction_10m_dominant',
            'timezone': 'Asia/Shanghai',
            'forecast_days': '7',
        }
        aq_params = {
            'latitude': f'{lat:.4f}',
            'longitude': f'{lon:.4f}',
            'current': 'us_aqi,pm2_5,pm10,nitrogen_dioxide,ozone,sulphur_dioxide,carbon_monoxide',
            'timezone': 'Asia/Shanghai',
        }

        async def _get_om(url, params):
            async with session.get(url, params=params, timeout=aiohttp.ClientTimeout(total=10, sock_connect=5)) as r:
                if r.status != 200:
                    raise ConnectionError(f'open-meteo HTTP {r.status}')
                raw = await _read_bounded(r.content, 524288)
                return json.loads(raw.decode('utf-8'))

        fc_r, aq_r = await asyncio.gather(
            _get_om('https://api.open-meteo.com/v1/forecast', fc_params),
            _get_om('https://air-quality-api.open-meteo.com/v1/air-quality', aq_params),
            return_exceptions=True,
        )
        if isinstance(fc_r, Exception) or not isinstance(fc_r, dict):
            raise fc_r if isinstance(fc_r, Exception) else RuntimeError('open-meteo forecast failed')
        cur = fc_r.get('current') or {}
        dly = fc_r.get('daily') or {}
        hrl = fc_r.get('hourly') or {}
        is_day = cur.get('is_day', 1)
        now_icon, now_text = self._wmo_to_qw(cur.get('weather_code'), is_day=is_day)
        fmt_i = lambda v: str(int(round(float(v)))) if v is not None else ''
        fmt_f = lambda v: f'{float(v):.1f}' if v is not None else ''

        d_times = dly.get('time') or []
        daily7 = []
        for i in range(min(7, len(d_times))):
            d_code = (dly.get('weather_code') or [None] * 7)[i]
            d_ico, d_txt = self._wmo_to_qw(d_code, is_day=1)
            n_ico, n_txt = self._wmo_to_qw(d_code, is_day=0)
            sr_raw = str((dly.get('sunrise') or [''] * 7)[i] or '')
            ss_raw = str((dly.get('sunset') or [''] * 7)[i] or '')
            sr_m = re.search(r'T(\d{2}:\d{2})', sr_raw)
            ss_m = re.search(r'T(\d{2}:\d{2})', ss_raw)
            ws_max = (dly.get('wind_speed_10m_max') or [None] * 7)[i]
            wd_dom = (dly.get('wind_direction_10m_dominant') or [None] * 7)[i]
            uv_v = (dly.get('uv_index_max') or [None] * 7)[i]
            pr_v = (dly.get('precipitation_sum') or [None] * 7)[i]
            daily7.append({
                'date': str(d_times[i])[:12],
                'max': fmt_i((dly.get('temperature_2m_max') or [None] * 7)[i]),
                'min': fmt_i((dly.get('temperature_2m_min') or [None] * 7)[i]),
                'text': d_txt,
                'icon': d_ico,
                'text_night': n_txt,
                'icon_night': n_ico,
                'sunrise': sr_m.group(1) if sr_m else '',
                'sunset': ss_m.group(1) if ss_m else '',
                'moonrise': '',
                'moonset': '',
                'moon_phase': '',
                'uv': fmt_i(uv_v),
                'humidity': '',
                'vis': '',
                'precip': fmt_f(pr_v),
                'wind_dir': self._wind_dir_zh(wd_dom),
                'wind_scale': self._wind_scale_kmh(ws_max),
                'wind_dir_night': self._wind_dir_zh(wd_dom),
                'wind_scale_night': self._wind_scale_kmh(ws_max),
            })

        h_times = hrl.get('time') or []
        cur_time_str = str(cur.get('time') or '')
        start_idx = 0
        for i, ht in enumerate(h_times):
            if str(ht) >= cur_time_str[:13]:
                start_idx = i
                break
        hourly = []
        for i in range(start_idx, min(start_idx + 24, len(h_times))):
            ht = str(h_times[i])
            hm_m = re.search(r'T(\d{2}:\d{2})', ht)
            h_day = (hrl.get('is_day') or [1] * len(h_times))[i]
            h_ico, h_txt = self._wmo_to_qw((hrl.get('weather_code') or [None] * len(h_times))[i], is_day=h_day)
            hourly.append({
                'time': hm_m.group(1) if hm_m else ht[:5],
                'temp': fmt_i((hrl.get('temperature_2m') or [None] * len(h_times))[i]),
                'icon': h_ico,
                'text': h_txt,
                'pop': fmt_i((hrl.get('precipitation_probability') or [0] * len(h_times))[i]),
                'wind_dir': self._wind_dir_zh((hrl.get('wind_direction_10m') or [None] * len(h_times))[i]),
                'wind_scale': self._wind_scale_kmh((hrl.get('wind_speed_10m') or [None] * len(h_times))[i]),
            })

        air_short = None
        air_detail = None
        if not isinstance(aq_r, Exception) and isinstance(aq_r, dict):
            aq_c = aq_r.get('current') or {}
            if aq_c.get('us_aqi') is not None:
                aqi_s = fmt_i(aq_c.get('us_aqi'))
                cat_s = self._aqi_cat(aq_c.get('us_aqi'))
                air_short = {'aqi': aqi_s, 'category': cat_s}
                pols = []
                for k_om, k_code, lbl, unit, div in (
                    ('pm2_5', 'pm2p5', 'PM2.5', 'μg/m³', 1.0),
                    ('pm10', 'pm10', 'PM10', 'μg/m³', 1.0),
                    ('nitrogen_dioxide', 'no2', 'NO₂', 'μg/m³', 1.0),
                    ('ozone', 'o3', 'O₃', 'μg/m³', 1.0),
                    ('sulphur_dioxide', 'so2', 'SO₂', 'μg/m³', 1.0),
                    ('carbon_monoxide', 'co', 'CO', 'mg/m³', 1000.0),
                ):
                    v = aq_c.get(k_om)
                    if v is not None:
                        pols.append({'code': k_code, 'name': lbl, 'value': f'{float(v)/div:.1f}', 'unit': unit})
                air_detail = {
                    'aqi': aqi_s, 'category': cat_s, 'primary': 'PM2.5' if aq_c.get('pm2_5') else '',
                    'effect': '', 'advice': '', 'pollutants': pols,
                }

        ts = int(time.time())
        obs_m = re.search(r'T(\d{2}:\d{2})', cur_time_str)
        now_obj = {
            'temp': fmt_i(cur.get('temperature_2m')),
            'feels': fmt_i(cur.get('apparent_temperature')),
            'text': now_text,
            'icon': now_icon,
            'humidity': fmt_i(cur.get('relative_humidity_2m')),
            'wind_dir': self._wind_dir_zh(cur.get('wind_direction_10m')),
            'wind_scale': self._wind_scale_kmh(cur.get('wind_speed_10m')),
        }
        base = {
            'ok': True,
            'city': loc['name'],
            'cities': weather_cities(),
            'updated': ts,
            'now': now_obj,
            'daily': [
                {
                    'date': d['date'], 'max': d['max'][:4], 'min': d['min'][:4],
                    'text': d['text'][:12], 'icon': d['icon'],
                    'text_night': d['text_night'][:12], 'icon_night': d['icon_night'],
                    'sunrise': d['sunrise'], 'sunset': d['sunset'],
                } for d in daily7[:3]
            ],
            'air': air_short,
        }
        det = {
            'ok': True,
            'city': loc['name'],
            'cities': weather_cities(),
            'adm1': loc.get('adm1', ''),
            'adm2': loc.get('adm2', ''),
            'lat': f'{lat:.2f}',
            'lon': f'{lon:.2f}',
            'updated': ts,
            'obs_hm': obs_m.group(1) if obs_m else '',
            'now': dict(
                now_obj,
                wind_speed=fmt_i(cur.get('wind_speed_10m')),
                pressure=fmt_i(cur.get('surface_pressure')),
                vis='',
                precip=fmt_f(cur.get('precipitation')),
                cloud=fmt_i(cur.get('cloud_cover')),
                dew='',
            ),
            'hourly': hourly,
            'hourly_at': ts if hourly else 0,
            'daily': daily7,
            'air': air_short,
            'air_detail': air_detail,
            'indices': [],
            'alerts': [],
        }
        self.loc = loc
        return base, det

    async def _fetch(self, session):
        host, key = weather_credentials()
        has_jwt = await asyncio.get_running_loop().run_in_executor(_IO_POOL, qweather_jwt)
        if not host or (not key and not has_jwt):
            base, _ = await self._fetch_open_meteo(session)
            return base
        try:
            return await self._fetch_qweather(session, host, key)
        except Exception:
            base, _ = await self._fetch_open_meteo(session)
            return base

    async def _fetch_qweather(self, session, host, key):
        city = load_config()['city']
        loc = await self._ensure_loc(session, host, key, city)
        async def _safe_air_v1():
            with contextlib.suppress(Exception):
                lat, lon = float(loc['lat']), float(loc['lon'])
                return await self._get(session, host, key, f'/airquality/v1/current/{lat:.2f}/{lon:.2f}')
            return None

        now_r, d3_r, aq_v1 = await asyncio.gather(
            self._get(session, host, key, '/v7/weather/now', {'location': loc['id']}),
            self._get(session, host, key, '/v7/weather/3d', {'location': loc['id']}),
            _safe_air_v1(),
        )
        n = now_r.get('now') or {}
        s = lambda v, lim=12: str(v)[:lim] if v is not None else ''
        daily = []
        for d in (d3_r.get('daily') or [])[:3]:
            if isinstance(d, dict):
                daily.append({'date': s(d.get('fxDate')), 'max': s(d.get('tempMax'), 4), 'min': s(d.get('tempMin'), 4),
                              'text': s(d.get('textDay')), 'icon': s(d.get('iconDay'), 4),
                              'text_night': s(d.get('textNight')), 'icon_night': s(d.get('iconNight'), 4),
                              # 2026-11-12 Claude: sunrise / sunset for the home page's sun path (light theme)
                              'sunrise': s(d.get('sunrise'), 5), 'sunset': s(d.get('sunset'), 5)})
        air = None
        if isinstance(aq_v1, dict):
            idx = [i for i in (aq_v1.get('indexes') or []) if isinstance(i, dict)]
            pick = next((i for i in idx if i.get('code') == 'cn-mee'), idx[0] if idx else None)
            if pick and pick.get('aqi') is not None:
                air = {'aqi': s(pick.get('aqiDisplay') or pick.get('aqi'), 5), 'category': s(pick.get('category'), 8)}
        if air is None:
            with contextlib.suppress(Exception):
                aq = await self._get(session, host, key, '/v7/air/now', {'location': loc['id']})
                a = aq.get('now') or {}
                if a.get('aqi') not in (None, ''):
                    air = {'aqi': s(a.get('aqi'), 5), 'category': s(a.get('category'), 8)}
        self.loc = loc
        return {'ok': True, 'city': loc['name'], 'cities': weather_cities(), 'updated': int(time.time()),
                'now': {'temp': s(n.get('temp'), 4), 'feels': s(n.get('feelsLike'), 4), 'text': s(n.get('text')),
                        'icon': s(n.get('icon'), 4), 'humidity': s(n.get('humidity'), 4),
                        'wind_dir': s(n.get('windDir')), 'wind_scale': s(n.get('windScale'), 6)},
                'daily': daily, 'air': air}

    async def _fetch_detail(self, session, city=None):
        host, key = weather_credentials()
        has_jwt = await asyncio.get_running_loop().run_in_executor(_IO_POOL, qweather_jwt)
        if not host or (not key and not has_jwt):
            return await self._fetch_open_meteo(session, city=city)
        try:
            return await self._fetch_detail_qweather(session, host, key, city=city)
        except Exception:
            return await self._fetch_open_meteo(session, city=city)

    async def _fetch_detail_qweather(self, session, host, key, city=None):
        city = (city or load_config()['city']).strip()
        loc = await self._ensure_loc(session, host, key, city)
        s = lambda v, lim=16: str(v)[:lim] if v is not None else ''
        tasks = [
            self._get(session, host, key, '/v7/weather/now', {'location': loc['id']}),
            self._get(session, host, key, '/v7/weather/7d', {'location': loc['id']}),
            self._get(session, host, key, '/v7/weather/24h', {'location': loc['id']}),
            self._get(session, host, key, '/v7/indices/1d', {'location': loc['id'], 'type': '1,2,3,5,8,9,15,16'}),
        ]
        has_coord = False
        lat = lon = 0.0
        with contextlib.suppress(Exception):
            lat, lon = float(loc['lat']), float(loc['lon'])
            has_coord = True
        if has_coord:
            tasks.append(self._get(session, host, key, f'/airquality/v1/current/{lat:.2f}/{lon:.2f}'))
            tasks.append(self._get(session, host, key, f'/weatheralert/v1/current/{lat:.2f}/{lon:.2f}'))
        res = await asyncio.gather(*tasks, return_exceptions=True)
        now_r = res[0]
        if isinstance(now_r, Exception) or not isinstance(now_r, dict):
            raise now_r if isinstance(now_r, Exception) else RuntimeError('weather now failed')
        d7_r = res[1] if not isinstance(res[1], Exception) and isinstance(res[1], dict) else None
        if d7_r is None:
            d7_r = await self._get(session, host, key, '/v7/weather/3d', {'location': loc['id']})
        h24_r = res[2] if not isinstance(res[2], Exception) and isinstance(res[2], dict) else None
        if not (h24_r or {}).get('hourly'):
            # 2026-12-03 Claude：逐小时预报偶尔一次取不到（12-03 14:00 就空了一次），马上再取一次
            LOG.warning('weather 24h missing (%s): %s, retrying once', city, type(res[2]).__name__)
            try:
                h24_r = await self._get(session, host, key, '/v7/weather/24h', {'location': loc['id']})
            except Exception as exc:  # noqa: BLE001
                LOG.warning('weather 24h retry failed (%s): %s', city, type(exc).__name__)
                h24_r = {}
        if not isinstance(h24_r, dict):
            h24_r = {}
        idx_r = res[3] if not isinstance(res[3], Exception) and isinstance(res[3], dict) else {}
        aq_r = res[4] if has_coord and not isinstance(res[4], Exception) and isinstance(res[4], dict) else None
        al_r = res[5] if has_coord and not isinstance(res[5], Exception) and isinstance(res[5], dict) else {}
        missed = [k for k, r in (('indices', res[3]), ('alerts', res[5] if has_coord else {})) if not isinstance(r, dict)]

        n = now_r.get('now') or {}
        daily7 = []
        for d in (d7_r.get('daily') or [])[:7]:
            if isinstance(d, dict):
                daily7.append({
                    'date': s(d.get('fxDate'), 12),
                    'max': s(d.get('tempMax'), 5),
                    'min': s(d.get('tempMin'), 5),
                    'text': s(d.get('textDay'), 14),
                    'icon': s(d.get('iconDay'), 4),
                    'text_night': s(d.get('textNight'), 14),
                    'icon_night': s(d.get('iconNight'), 4),
                    'sunrise': s(d.get('sunrise'), 5),
                    'sunset': s(d.get('sunset'), 5),
                    'moonrise': s(d.get('moonrise'), 5),
                    'moonset': s(d.get('moonset'), 5),
                    'moon_phase': s(d.get('moonPhase'), 12),
                    'uv': s(d.get('uvIndex'), 4),
                    'humidity': s(d.get('humidity'), 4),
                    'vis': s(d.get('vis'), 6),
                    'precip': s(d.get('precip'), 6),
                    'wind_dir': s(d.get('windDirDay'), 10),
                    'wind_scale': s(d.get('windScaleDay'), 8),
                    'wind_dir_night': s(d.get('windDirNight'), 10),
                    'wind_scale_night': s(d.get('windScaleNight'), 8),
                })

        hourly = []
        for h in (h24_r.get('hourly') or [])[:24]:
            if isinstance(h, dict):
                fxt = s(h.get('fxTime'), 25)
                hm_m = re.search(r'T(\d{2}:\d{2})', fxt)
                hourly.append({
                    'time': hm_m.group(1) if hm_m else fxt[:5],
                    'temp': s(h.get('temp'), 5),
                    'icon': s(h.get('icon'), 4),
                    'text': s(h.get('text'), 12),
                    'pop': s(h.get('pop'), 4),
                    'wind_dir': s(h.get('windDir'), 10),
                    'wind_scale': s(h.get('windScale'), 8),
                })

        air_short = None
        air_detail = None
        if aq_r:
            idx_list = [i for i in (aq_r.get('indexes') or []) if isinstance(i, dict)]
            pick = next((i for i in idx_list if i.get('code') == 'cn-mee'), idx_list[0] if idx_list else None)
            pols = []
            for p_it in (aq_r.get('pollutants') or [])[:8]:
                if not isinstance(p_it, dict):
                    continue
                code = str(p_it.get('code') or '').lower()
                conc = p_it.get('concentration') if isinstance(p_it.get('concentration'), dict) else {}
                val = conc.get('value')
                if isinstance(val, (int, float)):
                    v_str = f'{val:.1f}' if code == 'co' else (str(int(round(val))) if abs(val - round(val)) < 0.05 else f'{val:.1f}')
                else:
                    v_str = s(val, 8)
                pols.append({
                    'code': code[:10],
                    'name': _POLLUTANT_LABELS.get(code, s(p_it.get('name'), 10)),
                    'value': v_str,
                    'unit': s(conc.get('unit'), 10),
                })
            if pick and pick.get('aqi') is not None:
                aqi_s = s(pick.get('aqiDisplay') or pick.get('aqi'), 5)
                cat_s = s(pick.get('category'), 8)
                air_short = {'aqi': aqi_s, 'category': cat_s}
                pri = pick.get('primaryPollutant') if isinstance(pick.get('primaryPollutant'), dict) else {}
                pri_code = str(pri.get('code') or '').lower()
                hlth = pick.get('health') if isinstance(pick.get('health'), dict) else {}
                adv = hlth.get('advice') if isinstance(hlth.get('advice'), dict) else {}
                adv_txt = ' '.join(x for x in (s(adv.get('generalPopulation'), 80), s(adv.get('sensitivePopulation'), 80)) if x)
                air_detail = {
                    'aqi': aqi_s,
                    'category': cat_s,
                    'primary': _POLLUTANT_LABELS.get(pri_code, s(pri.get('name'), 12)),
                    'effect': s(hlth.get('effect'), 120),
                    'advice': adv_txt[:160],
                    'pollutants': pols,
                }
        if air_short is None:
            with contextlib.suppress(Exception):
                aq2 = await self._get(session, host, key, '/v7/air/now', {'location': loc['id']})
                a = aq2.get('now') or {}
                if a.get('aqi') not in (None, ''):
                    air_short = {'aqi': s(a.get('aqi'), 5), 'category': s(a.get('category'), 8)}
                    pols = []
                    for k_code, lbl, unit in (('pm2p5', 'PM2.5', 'μg/m³'), ('pm10', 'PM10', 'μg/m³'),
                                              ('no2', 'NO₂', 'μg/m³'), ('o3', 'O₃', 'μg/m³'),
                                              ('so2', 'SO₂', 'μg/m³'), ('co', 'CO', 'mg/m³')):
                        if a.get(k_code) is not None:
                            pols.append({'code': k_code, 'name': lbl, 'value': s(a.get(k_code), 8), 'unit': unit})
                    air_detail = {'aqi': air_short['aqi'], 'category': air_short['category'],
                                  'primary': s(a.get('primary'), 12), 'effect': '', 'advice': '', 'pollutants': pols}

        indices = []
        want_order = {'3': 0, '9': 1, '1': 2, '5': 3, '8': 4, '2': 5, '16': 6, '15': 7}
        raw_idx = [x for x in (idx_r.get('daily') or []) if isinstance(x, dict)]
        raw_idx.sort(key=lambda x: want_order.get(str(x.get('type') or ''), 99))
        for x in raw_idx[:8]:
            nm = s(x.get('name'), 12).replace('指数', '')
            indices.append({
                'type': s(x.get('type'), 4),
                'name': nm or s(x.get('name'), 12),
                'category': s(x.get('category'), 12),
                'text': s(x.get('text'), 180),
            })

        alerts = _clean_alerts(al_r.get('alerts'))

        ts = int(time.time())
        obs_m = re.search(r'T(\d{2}:\d{2})', s(n.get('obsTime'), 28))
        base = {
            'ok': True,
            'city': loc['name'],
            'cities': weather_cities(),
            'updated': ts,
            'now': {
                'temp': s(n.get('temp'), 4),
                'feels': s(n.get('feelsLike'), 4),
                'text': s(n.get('text'), 12),
                'icon': s(n.get('icon'), 4),
                'humidity': s(n.get('humidity'), 4),
                'wind_dir': s(n.get('windDir'), 12),
                'wind_scale': s(n.get('windScale'), 6),
            },
            'daily': [
                {
                    'date': d['date'], 'max': d['max'][:4], 'min': d['min'][:4],
                    'text': d['text'][:12], 'icon': d['icon'],
                    'text_night': d['text_night'][:12], 'icon_night': d['icon_night'],
                    'sunrise': d['sunrise'], 'sunset': d['sunset'],
                } for d in daily7[:3]
            ],
            'air': air_short,
        }
        det = {
            'ok': True,
            'city': loc['name'],
            'cities': weather_cities(),
            'adm1': loc.get('adm1', ''),
            'adm2': loc.get('adm2', ''),
            'lat': f"{float(loc['lat']):.2f}" if has_coord else '',
            'lon': f"{float(loc['lon']):.2f}" if has_coord else '',
            'updated': ts,
            'obs_hm': obs_m.group(1) if obs_m else '',
            'now': {
                'temp': s(n.get('temp'), 5),
                'feels': s(n.get('feelsLike'), 5),
                'text': s(n.get('text'), 14),
                'icon': s(n.get('icon'), 4),
                'humidity': s(n.get('humidity'), 4),
                'wind_dir': s(n.get('windDir'), 12),
                'wind_scale': s(n.get('windScale'), 8),
                'wind_speed': s(n.get('windSpeed'), 6),
                'pressure': s(n.get('pressure'), 6),
                'vis': s(n.get('vis'), 6),
                'precip': s(n.get('precip'), 6),
                'cloud': s(n.get('cloud'), 4),
                'dew': s(n.get('dew'), 5),
            },
            'hourly': hourly,
            'hourly_at': ts if hourly else 0,
            'daily': daily7,
            'air': air_detail,
            'indices': indices,
            'alerts': alerts,
            'alerts_at': 0 if 'alerts' in missed else ts,
        }
        if missed:
            det['_missed'] = missed
        return base, det


# ---- calendar (lunar_python, MIT, vendored in /opt/thinksmart-addons/vendor) ------------
def _short(name):
    return FEST_SHORT.get(name, name)[:3]


_MONTH_CACHE = {}
_TODAY_CACHE = {}
_CAL_LOCK = threading.Lock()
_HOLIDAYS_EXTRA_CACHE = {'stamp': None, 'days': {}}


def _holidays_extra():
    p = CONFIG_PATH.with_name('holidays_extra.json')
    try:
        st = os.lstat(p)
        if not stat.S_ISREG(st.st_mode) or st.st_size > 65536:
            raise OSError('non-regular')
        stamp = (str(p), st.st_ino, st.st_mtime_ns, st.st_size)
    except OSError:
        stamp = ('missing', str(p))
    with _CAL_LOCK:
        if _HOLIDAYS_EXTRA_CACHE['stamp'] == stamp:
            return _HOLIDAYS_EXTRA_CACHE['days']
    days = {}
    if stamp[0] != 'missing':
        try:
            raw = json.loads(_read_regular_bytes(p, 65536, private=True).decode('utf-8'))
            if isinstance(raw, dict):
                for k, val in (('workdays', True), ('worked', True), ('holidays', False), ('off', False)):
                    items = raw.get(k)
                    if isinstance(items, list):
                        for ds in items:
                            with contextlib.suppress(ValueError):
                                days[dt.date.fromisoformat(str(ds).strip()[:10])] = val
                for k, v in raw.items():
                    if len(k) == 10 and k[4] == '-' and k[7] == '-':
                        with contextlib.suppress(ValueError):
                            d = dt.date.fromisoformat(k)
                            if isinstance(v, bool):
                                days[d] = v
                            elif isinstance(v, str):
                                s = v.strip().lower()
                                if s in ('0', 'work', 'workday', 'true'):
                                    days[d] = True
                                elif s in ('1', 'off', 'holiday', 'false'):
                                    days[d] = False
                            elif isinstance(v, dict) and 'work' in v:
                                days[d] = bool(v['work'])
        except (OSError, ValueError, UnicodeDecodeError):
            days = {}
    with _CAL_LOCK:
        if _HOLIDAYS_EXTRA_CACHE['stamp'] != stamp:
            _MONTH_CACHE.clear()
            _TODAY_CACHE.clear()
        _HOLIDAYS_EXTRA_CACHE['stamp'] = stamp
        _HOLIDAYS_EXTRA_CACHE['days'] = days
        return days


def day_info(day):
    info = {'d': day.day, 'label': '', 'kind': '', 'hol': None}
    if Solar is None:
        return info
    s = Solar.fromYmd(day.year, day.month, day.day)
    lu = s.getLunar()
    fest = list(lu.getFestivals()) + [f for f in s.getFestivals() if f not in SOLAR_FEST_SKIP]
    jq = lu.getJieQi()
    if fest:
        info.update(label=_short(fest[0]), kind='fest')
    elif jq:
        info.update(label=jq, kind='jq')
    elif lu.getDay() == 1:
        info.update(label=lu.getMonthInChinese() + '月', kind='m1')
    else:
        info['label'] = lu.getDayInChinese()
    extra = _holidays_extra()
    if day in extra:
        info['hol'] = 'work' if extra[day] else 'off'
    elif HolidayUtil is not None:
        h = HolidayUtil.getHoliday(day.year, day.month, day.day)
        if h is not None:
            info['hol'] = 'work' if h.isWork() else 'off'
            info['hol_name'] = h.getName()
    return info


def month_grid(year, month):
    key = (year, month, dt.datetime.now(LOCAL_TZ).date().isoformat())
    with _CAL_LOCK:
        if key in _MONTH_CACHE:
            return _MONTH_CACHE[key]
    today = dt.datetime.now(LOCAL_TZ).date()
    first = dt.date(year, month, 1)
    start = first - dt.timedelta(days=first.weekday())
    days = []
    for i in range(42):
        d = start + dt.timedelta(days=i)
        info = day_info(d)
        info.update(inMonth=d.month == month, today=d == today, weekend=d.weekday() >= 5, date=d.isoformat())
        days.append(info)
    res = {'year': year, 'month': month, 'days': days}
    with _CAL_LOCK:
        if len(_MONTH_CACHE) > 24:
            _MONTH_CACHE.clear()
        _MONTH_CACHE[key] = res
    return res


HOL_SHORT = {'元旦节': '元旦', '劳动节': '五一', '国庆节': '国庆', '清明节': '清明', '端午节': '端午', '中秋节': '中秋'}


def _rest_day(d):
    """这天放不放假：先看国务院的放假和调休（及本地补充 holidays_extra.json），没有就看周末。"""
    extra = _holidays_extra() if '_holidays_extra' in globals() else {}
    if d in extra:
        return not extra[d]
    h = HolidayUtil.getHoliday(d.year, d.month, d.day) if HolidayUtil is not None else None
    return (not h.isWork()) if h is not None else d.weekday() >= 5


def coming_days(today):
    """2026-11-25 Claude：主页竖版「接下来」一条要的日子——最近的周末、下两个节气、下两个假期（连放几天）。
    [{name, days, date, kind: rest|jq|off, len}]，按远近排；算不出来的就不给。"""
    out = []
    extra = _holidays_extra() if '_holidays_extra' in globals() else {}
    if not _rest_day(today):
        for i in range(1, 12):
            d = today + dt.timedelta(days=i)
            if _rest_day(d):
                h = HolidayUtil.getHoliday(d.year, d.month, d.day) if HolidayUtil is not None else None
                if d.weekday() >= 5 and (h is None or d in extra):  # 放假的那几天下面单列
                    out.append({'name': '周末', 'days': i, 'date': d.isoformat(), 'kind': 'rest'})
                elif d.weekday() < 5 and d in extra:
                    n = 1
                    while _rest_day(d + dt.timedelta(days=n)) and n < 12:
                        n += 1
                    out.append({'name': '休假', 'days': i, 'date': d.isoformat(), 'kind': 'off', 'len': n})
                break
    if Solar is not None:
        with contextlib.suppress(Exception):
            cur, n = Solar.fromYmd(today.year, today.month, today.day).getLunar(), 0
            for _ in range(3):
                nxt = cur.getNextJieQi()
                ns = nxt.getSolar()
                d = dt.date(ns.getYear(), ns.getMonth(), ns.getDay())
                if d > today:
                    out.append({'name': nxt.getName(), 'days': (d - today).days, 'date': d.isoformat(), 'kind': 'jq'})
                    n += 1
                    if n == 2:
                        break
                after = max(d, today) + dt.timedelta(days=1)
                cur = Solar.fromYmd(after.year, after.month, after.day).getLunar()
    if HolidayUtil is not None:
        with contextlib.suppress(Exception):
            here = HolidayUtil.getHoliday(today.year, today.month, today.day)
            seen = {here.getName()} if (here is not None and not here.isWork() and _rest_day(today)) else set()
            i = 1
            while i < 300 and len([x for x in out if x['kind'] == 'off']) < 2:
                d = today + dt.timedelta(days=i)
                h = HolidayUtil.getHoliday(d.year, d.month, d.day)
                if h is not None and not h.isWork() and _rest_day(d) and h.getName() not in seen:
                    seen.add(h.getName())
                    n = 1
                    while _rest_day(d + dt.timedelta(days=n)) and n < 12:
                        n += 1
                    out.append({'name': HOL_SHORT.get(h.getName(), h.getName()), 'days': i, 'date': d.isoformat(), 'kind': 'off', 'len': n})
                i += 1
    out.sort(key=lambda x: x['days'])
    return out


def today_info():
    now = dt.datetime.now(LOCAL_TZ)
    today = now.date()
    tkey = today.isoformat()
    with _CAL_LOCK:
        if tkey in _TODAY_CACHE:
            return _TODAY_CACHE[tkey]
    res = {'date': tkey, 'weekday': '星期' + WEEK_CN[today.weekday()], 'lunar': '', 'year': '', 'tags': []}
    if Solar is None:
        return res
    s = Solar.fromYmd(today.year, today.month, today.day)
    lu = s.getLunar()
    res['lunar'] = f'农历{lu.getMonthInChinese()}月{lu.getDayInChinese()}'
    res['year'] = f'{lu.getYearInGanZhi()}{lu.getYearShengXiao()}年'
    tags = []
    for f in list(lu.getFestivals()) + [f for f in s.getFestivals() if f not in SOLAR_FEST_SKIP]:
        tags.append({'text': f, 'kind': 'fest'})
    jq = lu.getJieQi()
    if jq:
        tags.append({'text': f'今日{jq}', 'kind': 'jq'})
    else:
        with contextlib.suppress(Exception):
            nxt = lu.getNextJieQi()
            ns = nxt.getSolar()
            days = (dt.date(ns.getYear(), ns.getMonth(), ns.getDay()) - today).days
            if days > 0:
                tags.append({'text': f'{days}天后{nxt.getName()}', 'kind': 'jq-next'})
    extra = _holidays_extra()
    if today in extra:
        is_w = bool(extra[today])
        tags.append({'text': '调休上班' if is_w else '假期', 'kind': 'work' if is_w else 'off'})
    elif HolidayUtil is not None:
        h = HolidayUtil.getHoliday(today.year, today.month, today.day)
        if h is not None:
            tags.append({'text': f'{h.getName()}调休上班' if h.isWork() else f'{h.getName()}假期', 'kind': 'work' if h.isWork() else 'off'})
    res['tags'] = tags[:3]
    with contextlib.suppress(Exception):
        res['coming'] = coming_days(today)
    with _CAL_LOCK:
        if len(_TODAY_CACHE) > 4:
            _TODAY_CACHE.clear()
        _TODAY_CACHE[tkey] = res
    return res


# ---- message board (two-way text & voice: phone <-> screen) --------------------------------
def _write_private_bytes(path, raw_bytes):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _harden_private_dir(path.parent)
    tmp = path.parent / f'.{path.name}.{os.getpid()}.{threading.get_ident()}.tmp'
    created = False
    try:
        if path.is_symlink():
            raise OSError('refusing symlink')
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        created = True
        with os.fdopen(fd, 'wb') as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(raw_bytes)
            f.flush()
            os.fsync(f.fileno())
        if path.is_symlink():
            raise OSError('refusing symlink')
        os.replace(tmp, path)
        created = False
    finally:
        if created:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)


def _transcode_to_voice_mp3(raw_bytes: bytes, is_raw_pcm16: bool = False) -> tuple[bytes, float]:
    """Convert 16kHz s16le raw PCM or browser WAV into normalized 24kHz 32kbps mono MP3."""
    if is_raw_pcm16:
        if len(raw_bytes) < int(32000 * MIN_VOICE_SEC):
            raise ValueError('说话时间太短，请再录一次')
        pcm_even = raw_bytes[:(len(raw_bytes) // 2) * 2]
        samples = array.array('h')
        samples.frombytes(pcm_even)
        if sys.byteorder != 'little':
            samples.byteswap()
        peak = max((abs(x) for x in samples), default=0)
        if peak < 35:
            raise ValueError('没有录到声音，请检查机身顶部麦克风开关是否已打开')
        dur = min(MAX_VOICE_SEC, round(len(pcm_even) / 32000.0, 1))
        cmd = [
            'ffmpeg', '-nostdin', '-v', 'error', '-threads', '1', '-filter_threads', '1',
            '-f', 's16le', '-ar', '16000', '-ac', '1', '-i', 'pipe:0',
            '-t', '60',
            '-af', 'highpass=f=90,volume=5.2,alimiter=limit=0.95',
            '-ar', '24000', '-ac', '1', '-c:a', 'libmp3lame', '-b:a', '32k', '-f', 'mp3', 'pipe:1',
        ]
    else:
        if len(raw_bytes) < 400 or len(raw_bytes) > MAX_VOICE_WAV or raw_bytes[:4] != b'RIFF' or raw_bytes[8:12] != b'WAVE':
            raise ValueError('语音格式无效')
        # Parse WAV header for accurate duration when PCM
        dur = 0.0
        try:
            pos = 12
            byte_rate = 32000
            data_sz = max(0, len(raw_bytes) - 44)
            chunks_seen = 0
            while chunks_seen < 32 and pos + 8 <= len(raw_bytes):
                chunks_seen += 1
                cid = raw_bytes[pos:pos + 4]
                csz = struct.unpack_from('<I', raw_bytes, pos + 4)[0]
                if cid == b'fmt ' and csz >= 16 and pos + 24 <= len(raw_bytes):
                    _, nch, srate, brate, _, bps = struct.unpack_from('<HHIIHH', raw_bytes, pos + 8)
                    if srate < 8000 or srate > 96000 or nch < 1 or nch > 2 or bps not in (8, 16, 24, 32):
                        raise ValueError('语音采样参数无效')
                    if brate > 0:
                        byte_rate = brate
                elif cid == b'data':
                    data_sz = min(csz, len(raw_bytes) - (pos + 8))
                    break
                step = 8 + csz + (csz & 1)
                if step <= 0:
                    break
                pos += step
            dur = round(data_sz / float(max(8000, byte_rate)), 1)
        except ValueError:
            raise
        except Exception:
            dur = 0.0
        if 0.0 < dur < MIN_VOICE_SEC:
            raise ValueError('说话时间太短，请再录一次')
        cmd = [
            'ffmpeg', '-nostdin', '-v', 'error', '-threads', '1', '-filter_threads', '1',
            '-f', 'wav', '-i', 'pipe:0',
            '-t', '60',
            '-af', 'highpass=f=80,volume=1.8,alimiter=limit=0.95',
            '-ar', '24000', '-ac', '1', '-c:a', 'libmp3lame', '-b:a', '32k', '-f', 'mp3', 'pipe:1',
        ]
    try:
        proc = subprocess.run(cmd, input=raw_bytes, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=25)
    except subprocess.TimeoutExpired:
        raise OSError('voice transcode timed out') from None
    mp3 = proc.stdout or b''
    if proc.returncode != 0 or len(mp3) < 200 or len(mp3) > MAX_VOICE_MP3:
        raise ValueError('语音编码失败，请重试')
    if dur <= 0.0:
        dur = max(1.0, min(MAX_VOICE_SEC, round(len(mp3) * 8.0 / 32000.0, 1)))
    return mp3, max(0.5, min(MAX_VOICE_SEC, dur))


def _reg_file_sig(path: Path):
    try:
        st = os.lstat(path)
        if stat.S_ISREG(st.st_mode):
            return (st.st_ino, st.st_mtime_ns, st.st_size)
    except OSError:
        pass
    return None


class Inbox:
    def __init__(self, path=MSG_PATH):
        self.path = Path(path)
        self.voice_dir = self.path.parent / 'voice'
        self.lock = threading.Lock()
        self.recent_adds = collections.deque()
        self.version = 0
        self._path_sig = _reg_file_sig(self.path)
        self.items = self._load()
        self.family_path = self.path.parent / 'message_family.json'
        self._family_sig = _reg_file_sig(self.family_path)
        self.family = self._load_family()
        self.quick_path = self.path.parent / 'quick_replies.json'
        self._quick_sig = _reg_file_sig(self.quick_path)
        self.quick = self._load_quick()
        with self.lock:
            self._prune_voices_locked(self.items)

    def _sync_disk_locked(self, force=False):
        cur_sig = _reg_file_sig(self.path)
        if force or cur_sig != self._path_sig:
            self._path_sig = cur_sig
            self.items = self._load()
            self.version += 1
        f_sig = _reg_file_sig(self.family_path)
        if force or f_sig != self._family_sig:
            self._family_sig = f_sig
            self.family = self._load_family()
            self.version += 1
        q_sig = _reg_file_sig(self.quick_path)
        if force or q_sig != self._quick_sig:
            self._quick_sig = q_sig
            self.quick = self._load_quick()
            self.version += 1

    def sync_disk(self):
        with self.lock:
            self._sync_disk_locked()

    def _load(self):
        _harden_private_dir(self.path.parent)
        raw = _stored_json(self.path, 512 * 1024, list)
        out = []
        for m in raw if isinstance(raw, list) else []:
            if (isinstance(m, dict) and isinstance(m.get('id'), str) and re.fullmatch(r'[0-9a-f]{12}', m['id'])
                    and isinstance(m.get('text'), str) and type(m.get('at')) in (int, float) and math.isfinite(m['at'])):
                read_at = m.get('read_at')
                src = m.get('source') if m.get('source') in ('phone', 'screen') else 'phone'
                kind = m.get('kind') if m.get('kind') in ('text', 'voice') else 'text'
                raw_dur = m.get('duration')
                dur = round(float(raw_dur), 1) if (kind == 'voice' and type(raw_dur) in (int, float) and math.isfinite(raw_dur) and 0.3 <= float(raw_dur) <= 60.0) else 0.0
                tag = m.get('tag') if m.get('tag') in ('home', 'remind') else ''
                due = m.get('due') if (tag == 'remind' and type(m.get('due')) in (int, float) and math.isfinite(m['due']) and 0 < m['due'] < 4102444800) else None
                tr = m.get('transcript') if (kind == 'voice' and isinstance(m.get('transcript'), str)) else ''
                item = {'id': m['id'], 'text': m['text'][:MAX_MSG_CHARS], 'at': m['at'],
                        'read_at': read_at if (type(read_at) in (int, float) and math.isfinite(read_at)) else None,
                        'source': src, 'kind': kind, 'duration': dur,
                        'who': _family_name(m.get('who')), 'transcript': tr[:MAX_TRANSCRIPT],
                        'tag': 'remind' if due else ('home' if tag == 'home' else ''), 'due': due,
                        'fired': bool(m.get('fired')) if due else False}
                rp, days = parse_repeat(m.get('repeat'), m.get('days')) if due else (None, None)
                if rp and (rp not in ('weekly', 'monthly') or days):
                    item['repeat'] = rp
                    if days:
                        item['days'] = days
                if kind == 'voice' and m.get('no_speech') is True and not tr:
                    item['no_speech'] = True
                out.append(item)
        return _trim_items(out)

    def _prune_voices_locked(self, keep_items):
        if not self.voice_dir.exists() or self.voice_dir.is_symlink():
            return
        with contextlib.suppress(OSError):
            if time.time() - self.path.with_name(self.path.name + '.bad').stat().st_ctime < 30 * 86400:
                return
        keep_ids = {m['id'] for m in keep_items if m.get('kind') == 'voice'}
        with contextlib.suppress(OSError):
            for entry in os.scandir(self.voice_dir):
                if entry.name.endswith('.mp3') and entry.name[:-4] not in keep_ids:
                    with contextlib.suppress(OSError):
                        os.unlink(entry.path)

    def _save(self):
        _write_private_json(self.path, self.items)
        self._path_sig = _reg_file_sig(self.path)

    def _check_rate_locked(self, mono):
        while self.recent_adds and mono - self.recent_adds[0] > MSG_RATE[1]:
            self.recent_adds.popleft()
        if len(self.recent_adds) >= MSG_RATE[0]:
            raise OverflowError('留言太频繁，请稍后再发')

    def check_rate(self):
        with self.lock:
            self._check_rate_locked(time.monotonic())

    def add(self, text, source='phone', who='', tag='', due=None, repeat=None, days=None, *, strict_who=False):
        if source not in ('phone', 'screen'):
            source = 'phone'
        lines = [' '.join(part.split()) for part in str(text).splitlines()]
        text = '\n'.join(part for part in lines if part)[:MAX_MSG_CHARS + 1]
        if not text or len(text) > MAX_MSG_CHARS:
            raise ValueError(f'留言需为 1-{MAX_MSG_CHARS} 个字')
        now = time.time()
        rp, rdays = parse_repeat(repeat, days) if due is not None else (None, None)
        if due is not None:
            if isinstance(due, bool) or type(due) not in (int, float) or not (now + 20 <= due <= now + REMIND_AHEAD_MAX):
                raise ValueError('提醒时间要在一年以内的将来')
            if rp == 'monthly' and days and not rdays:
                raise ValueError('每月几号没听清')
            tag = 'remind'
            if rp in ('weekly', 'monthly') and not rdays:
                due_d = dt.datetime.fromtimestamp(due, LOCAL_TZ)
                rdays = [due_d.isoweekday() if rp == 'weekly' else due_d.day]
            if rp and not _repeat_hits(dt.datetime.fromtimestamp(due, LOCAL_TZ), rp, rdays):
                due = remind_next(due, rp, rdays)   # the first day that fits the rule, same time
                if due is None:
                    raise ValueError('没有找到符合重复规则的提醒日期')
        elif tag not in ('home',):
            tag = ''
        mono = time.monotonic()
        with self.lock:
            self._sync_disk_locked()
            if strict_who and who and who not in self.family:
                raise FamilyChanged('该成员已更改，未发送，请重新选择署名')
            if due is not None:
                coming = [m for m in self.items if m.get('due') and not m.get('fired')]
                want = _series({'text': text, 'who': who if who in self.family else '', 'repeat': rp, 'days': rdays})
                twin = next((m for m in coming if abs(m['due'] - due) < 60 and _series(m) == want), None)
                if twin is not None:
                    return dict(twin, existing=True)
                if len(coming) >= MAX_PENDING:
                    raise ValueError(f'还没到点的提醒最多 {MAX_PENDING} 条，先取消几条再加')
            self._check_rate_locked(mono)
            item = {'id': secrets.token_hex(6), 'text': text, 'at': now, 'read_at': None,
                    'source': source, 'kind': 'text', 'duration': 0.0,
                    'who': who if who in self.family else '', 'transcript': '', 'tag': tag,
                    'due': float(due) if due is not None else None, 'fired': False}
            if rp:
                item['repeat'] = rp
                if rdays:
                    item['days'] = rdays
            next_items = _trim_items(self.items + [item])
            _write_private_json(self.path, next_items)
            self._path_sig = _reg_file_sig(self.path)
            self._prune_voices_locked(next_items)
            self.recent_adds.append(mono)
            self.items = next_items
            self.version += 1
            return dict(item)

    def add_voice(self, mp3_bytes: bytes, duration: float, source='phone', who='', *, strict_who=False):
        if source not in ('phone', 'screen'):
            source = 'phone'
        if not isinstance(mp3_bytes, (bytes, bytearray)) or not (100 <= len(mp3_bytes) <= MAX_VOICE_MP3):
            raise ValueError('语音数据大小无效')
        dur = max(0.5, min(MAX_VOICE_SEC, round(float(duration), 1)))
        sec_lbl = max(1, int(round(dur)))
        label = f'🎙️ {"语音留言" if source == "phone" else "屏幕语音回复"} ({sec_lbl}″)'
        now = time.time()
        mono = time.monotonic()
        msg_id = secrets.token_hex(6)
        with self.lock:
            self._sync_disk_locked()
            if strict_who and who and who not in self.family:
                raise FamilyChanged('该成员已更改，未发送，请重新选择署名')
            self._check_rate_locked(mono)
            vpath = self.voice_dir / f'{msg_id}.mp3'
            _write_private_bytes(vpath, bytes(mp3_bytes))
            item = {'id': msg_id, 'text': label, 'at': now, 'read_at': None,
                    'source': source, 'kind': 'voice', 'duration': dur,
                    'who': who if who in self.family else '', 'transcript': '', 'tag': '', 'due': None, 'fired': False}
            next_items = _trim_items(self.items + [item])
            try:
                _write_private_json(self.path, next_items)
                self._path_sig = _reg_file_sig(self.path)
            except BaseException:
                with contextlib.suppress(OSError):
                    vpath.unlink(missing_ok=True)
                raise
            self._prune_voices_locked(next_items)
            self.recent_adds.append(mono)
            self.items = next_items
            self.version += 1
            return dict(item)

    def read_voice_bytes(self, msg_id: str) -> bytes:
        if not isinstance(msg_id, str) or not re.fullmatch(r'[0-9a-f]{12}', msg_id):
            raise FileNotFoundError()
        with self.lock:
            self._sync_disk_locked()
            found = next((m for m in self.items if m['id'] == msg_id and m.get('kind') == 'voice'), None)
        if not found:
            raise FileNotFoundError()
        vpath = self.voice_dir / f'{msg_id}.mp3'
        try:
            return _read_regular_bytes(vpath, MAX_VOICE_MP3, private=True)
        except OSError:
            raise FileNotFoundError() from None

    def ack(self, msg_id, expected_source=None):
        with self.lock:
            self._sync_disk_locked()
            for idx, m in enumerate(self.items):
                if m['id'] == msg_id:
                    if expected_source is not None and m.get('source', 'phone') != expected_source:
                        return None, False
                    first = m['read_at'] is None
                    if first:
                        updated = dict(m, read_at=time.time())
                        next_items = list(self.items)
                        next_items[idx] = updated
                        _write_private_json(self.path, next_items)
                        self._path_sig = _reg_file_sig(self.path)
                        self.items = next_items
                        self.version += 1
                        return dict(updated), True
                    return dict(m), False
        return None, False

    def recent(self, n=10):
        """The latest n messages, plus every reminder still to come, newest first."""
        with self.lock:
            self._sync_disk_locked()
            rest = [m for m in self.items if not (m.get('due') and not m.get('fired'))]
            keep = {m['id'] for m in rest[-n:]} | {m['id'] for m in self.items if m.get('due') and not m.get('fired')}
            return [dict(m) for m in reversed(self.items) if m['id'] in keep]

    def remove(self, msg_id, source=None, max_age=None):
        """Take a message back / delete it (and its voice file). LookupError: not there; ValueError: not allowed."""
        with self.lock:
            self._sync_disk_locked()
            m = next((x for x in self.items if x['id'] == msg_id), None)
            if m is None:
                raise LookupError(msg_id)
            if source is not None and m.get('source', 'phone') != source:
                raise ValueError('只能撤回自己发的留言')
            if max_age is not None and time.time() - float(m['at']) > max_age:
                raise ValueError('超过 2 分钟了，不能撤回')
            keep = [x for x in self.items if x['id'] != msg_id]
            _write_private_json(self.path, keep)
            self._path_sig = _reg_file_sig(self.path)
            self.items = keep
            self.version += 1
            self._prune_voices_locked(keep)
            return dict(m)

    def unread(self):
        """What the screen shows until 「收到」: phone messages, and reminders once their time has come."""
        with self.lock:
            self._sync_disk_locked()
            return [dict(m) for m in self.items if m['read_at'] is None and (
                (m.get('due') and m.get('fired')) or (not m.get('due') and m.get('source', 'phone') == 'phone'))]

    def _replace_locked(self, idx, updated):
        next_items = list(self.items)
        next_items[idx] = updated
        _write_private_json(self.path, next_items)
        self._path_sig = _reg_file_sig(self.path)
        self.items = next_items
        self.version += 1

    def set_transcript(self, msg_id, text):
        """The words of a voice message; none recognised: no_speech (shown as 「没听清」)."""
        text = ' '.join(str(text or '').split())[:MAX_TRANSCRIPT]
        with self.lock:
            self._sync_disk_locked()
            for idx, m in enumerate(self.items):
                if m['id'] == msg_id and m.get('kind') == 'voice':
                    if text and m.get('transcript') != text:
                        upd = dict(m, transcript=text)
                        upd.pop('no_speech', None)
                        self._replace_locked(idx, upd)
                    elif not text and not m.get('transcript') and not m.get('no_speech'):
                        self._replace_locked(idx, dict(m, no_speech=True))
                    return True
        return False

    def pending(self):
        with self.lock:
            self._sync_disk_locked()
            return sorted((dict(m) for m in self.items if m.get('due') and not m.get('fired')), key=lambda m: m['due'])

    def fire_due(self, now=None):
        """Reminders whose time has come: shown (unread) from now on. Returns them."""
        now = time.time() if now is None else now
        fired = []
        with self.lock:
            self._sync_disk_locked()
            if not any(m.get('due') and not m.get('fired') and m['due'] <= now for m in self.items):
                return fired
            next_items, just_fired, later = [], [], []
            for m in self.items:
                if m.get('due') and not m.get('fired') and m['due'] <= now:
                    m = dict(m, fired=True, read_at=None)
                    fired.append(dict(m))
                    just_fired.append(m)
                    if m.get('repeat'):   # the next one of a repeating reminder (skipping any missed while off)
                        seed_due = m['due']
                        if now - seed_due > 172800:
                            d0 = dt.datetime.fromtimestamp(seed_due, LOCAL_TZ)
                            dn = dt.datetime.fromtimestamp(now, LOCAL_TZ) - dt.timedelta(days=1)
                            seed_due = dn.replace(hour=d0.hour, minute=d0.minute, second=d0.second, microsecond=d0.microsecond).timestamp()
                        nxt = remind_next(seed_due, m['repeat'], m.get('days'))
                        while nxt is not None and nxt <= now:
                            nxt = remind_next(nxt, m['repeat'], m.get('days'))
                        if nxt is not None:
                            later.append(dict(m, id=secrets.token_hex(6), at=now, due=nxt, fired=False, read_at=None))
                else:
                    next_items.append(m)
            again = {_series(m) for m in just_fired if m.get('repeat')}
            next_items = [m for m in next_items if not (m.get('fired') and _series(m) in again)]
            next_items = _trim_items(next_items + later + just_fired)
            _write_private_json(self.path, next_items)
            self._path_sig = _reg_file_sig(self.path)
            self.items = next_items
            self.version += 1
            self._prune_voices_locked(next_items)
        return fired

    def cancel_reminder(self, msg_id):
        with self.lock:
            self._sync_disk_locked()
            keep = [m for m in self.items if not (m['id'] == msg_id and m.get('due') and not m.get('fired'))]
            if len(keep) == len(self.items):
                return False
            _write_private_json(self.path, keep)
            self._path_sig = _reg_file_sig(self.path)
            self.items = keep
            self.version += 1
            return True

    def _load_family(self):
        try:
            raw = _read_regular_bytes(self.family_path, 4096, private=True)
            return _clean_family(json.loads(raw.decode('utf-8')))
        except (OSError, ValueError, RecursionError):
            return FAMILY

    def set_family(self, items, previous=None):
        clean = _clean_family(items)
        with self.lock:
            self._sync_disk_locked(force=True)
            if clean != self.family:
                if previous is not None and previous != list(self.family):
                    raise FamilyChanged('成员已在别处修改，请重新载入后编辑')
                _write_private_json(self.family_path, clean)
                self._family_sig = _reg_file_sig(self.family_path)
                self.family = clean
                self.version += 1
            return list(clean)

    def _load_quick(self):
        try:
            raw = json.loads(_read_regular_bytes(self.quick_path, 16384, private=True).decode('utf-8'))
            if isinstance(raw, list):
                return _clean_quick(raw) or list(QUICK_DEFAULT)
        except (OSError, ValueError, UnicodeDecodeError):
            pass
        return list(QUICK_DEFAULT)

    def set_quick(self, items):
        clean = _clean_quick(items)
        if not clean:
            raise ValueError('至少留一条快捷回复')
        with self.lock:
            self._sync_disk_locked()
            _write_private_json(self.quick_path, clean)
            self._quick_sig = _reg_file_sig(self.quick_path)
            self.quick = clean
            self.version += 1
        return list(clean)


class FamilyChanged(ValueError):
    pass


def _family_name(value):
    if not isinstance(value, str) or re.search(r'[\x00-\x1f\x7f-\x9f\u200b-\u200f\u2028-\u202e\u2066-\u2069\ud800-\udfff\ufeff]', value):
        return ''
    name = ' '.join(value.split())
    return name if 1 <= len(name) <= 8 else ''


def _clean_family(items):
    if not isinstance(items, list) or not 1 <= len(items) <= 8:
        raise ValueError('请保留 1 到 8 位家庭成员')
    names = tuple(_family_name(item) for item in items)
    if not all(names):
        raise ValueError('每个称呼请填写 1 到 8 个可见字符')
    if len({n.casefold() for n in names}) != len(names):
        raise ValueError('家庭成员的称呼不能重复')
    return names


def _clean_quick(items):
    out = []
    for q in items if isinstance(items, list) else []:
        q = ' '.join(str(q).split()) if isinstance(q, str) else ''
        if q and len(q) <= MAX_QUICK_CHARS and q not in out:
            out.append(q)
    return out[:MAX_QUICK]


def _pulse_env():
    return {**os.environ, 'XDG_RUNTIME_DIR': '/run/user/1000', 'PULSE_SERVER': 'unix:/run/user/1000/pulse/native'}


class SpeakerClipPlayer:
    """Plays voice messages or gentle timer chimes on PipeWire without overlapping calls/AirPlay."""

    def __init__(self):
        self.lock = threading.Lock()
        self.procs = ()
        self.gen = 0
        self._active = False
        self._current_path = None

    @property
    def is_playing(self) -> bool:
        with self.lock:
            return self._active

    @property
    def current_path(self):
        with self.lock:
            return self._current_path

    def stop(self):
        with self.lock:
            self.gen += 1
            self._active = False
            self._current_path = None
            old = self.procs
            self.procs = ()
        for p in old:
            if p is not None:
                with contextlib.suppress(Exception):
                    p.kill()
                with contextlib.suppress(Exception):
                    p.wait(timeout=0.3)

    def play_mp3_file(self, mp3_path: Path, on_done=None):
        if _media_busy():
            return False
        try:
            st = mp3_path.lstat()
            if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_VOICE_MP3:
                return False
        except OSError:
            return False
        self.stop()
        with self.lock:
            self.gen += 1
            my_gen = self.gen
            self._active = True
            self._current_path = mp3_path

        def _worker():
            p_dec = p_out = None
            try:
                env = _pulse_env()
                p_dec = subprocess.Popen(
                    ['ffmpeg', '-nostdin', '-v', 'error', '-threads', '1', '-filter_threads', '1', '-i', str(mp3_path),
                     '-af', 'volume=1.85,alimiter=limit=0.96', '-f', 'f32le', '-ar', '48000', '-ac', '2', 'pipe:1'],
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env,
                )
                p_out = subprocess.Popen(
                    ['pacat', '--rate=48000', '--channels=2', '--format=float32le', '--latency-msec=60'],
                    stdin=p_dec.stdout, stderr=subprocess.DEVNULL, env=env,
                )
                if p_dec.stdout:
                    p_dec.stdout.close()
                with self.lock:
                    if self.gen != my_gen:
                        return
                    self.procs = (p_dec, p_out)
                deadline = time.monotonic() + 62.0
                while p_out.poll() is None and time.monotonic() < deadline:
                    if _media_busy():
                        break
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        p_out.wait(timeout=0.2)
                if not _media_busy():
                    p_dec.wait(timeout=2)
            except Exception:
                pass
            finally:
                if p_dec is not None and p_dec.stdout:
                    with contextlib.suppress(Exception):
                        p_dec.stdout.close()
                for p in (p_dec, p_out):
                    if p is not None:
                        with contextlib.suppress(Exception):
                            p.kill()
                        with contextlib.suppress(Exception):
                            p.wait(timeout=1.0)
                with self.lock:
                    if self.procs == (p_dec, p_out):
                        self.procs = ()
                    if self.gen == my_gen:
                        self._active = False
                        self._current_path = None
                if on_done is not None:
                    with contextlib.suppress(Exception):
                        on_done()

        threading.Thread(target=_worker, daemon=True).start()
        return True

    _chime_raw = None

    @classmethod
    def _get_chime_raw(cls) -> bytes:
        if cls._chime_raw is None:
            rate = 48000
            notes = ((523.25, 0.0, 0.45), (659.25, 0.16, 0.48), (783.99, 0.32, 0.55), (1046.50, 0.50, 0.85))
            total = int(rate * 1.45)
            buf = array.array('f', [0.0] * (total * 2))
            for hz, start_s, dur_s in notes:
                i0 = int(start_s * rate)
                ln = min(int(dur_s * rate), total - i0)
                w = 2.0 * math.pi * hz / rate
                for i in range(ln):
                    env_a = min(1.0, i / (0.008 * rate)) * math.exp(-3.8 * i / ln)
                    s = 0.22 * env_a * (math.sin(w * i) + 0.22 * math.sin(2.0 * w * i))
                    idx = (i0 + i) * 2
                    buf[idx] += s
                    buf[idx + 1] += s
            cls._chime_raw = buf.tobytes()
        return cls._chime_raw

    def play_timer_chime(self, on_done=None):
        if _media_busy():
            return False
        self.stop()
        with self.lock:
            self.gen += 1
            my_gen = self.gen
            self._active = True

        def _chime():
            p_out = None
            try:
                raw = self._get_chime_raw()
                with self.lock:
                    if self.gen != my_gen:
                        return
                p_out = subprocess.Popen(
                    ['pacat', '--rate=48000', '--channels=2', '--format=float32le', '--latency-msec=60'],
                    stdin=subprocess.PIPE, stderr=subprocess.DEVNULL, env=_pulse_env(),
                )
                with self.lock:
                    if self.gen != my_gen:
                        return
                    self.procs = (p_out,)
                deadline = time.monotonic() + 4.0
                if p_out.stdin:
                    mv = memoryview(raw)
                    off = 0
                    aborted = False
                    fileno_fn = getattr(p_out.stdin, 'fileno', None)
                    fd = None
                    if callable(fileno_fn):
                        try:
                            fd = fileno_fn()
                            os.set_blocking(fd, False)
                        except Exception:
                            fd = None
                    while off < len(mv):
                        if self.gen != my_gen or _media_busy() or time.monotonic() >= deadline:
                            aborted = True
                            break
                        if fd is not None:
                            rem = deadline - time.monotonic()
                            if rem <= 0:
                                aborted = True
                                break
                            _, w_ready, _ = select.select([], [fd], [], min(0.2, rem))
                            if not w_ready:
                                continue
                            try:
                                n = os.write(fd, mv[off:off + 16384])
                                if n <= 0:
                                    aborted = True
                                    break
                                off += n
                            except BlockingIOError:
                                continue
                        else:
                            p_out.stdin.write(mv[off:off + 16384])
                            off += 16384
                    if aborted:
                        return
                    p_out.stdin.close()
                while p_out.poll() is None and time.monotonic() < deadline:
                    if _media_busy():
                        break
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        p_out.wait(timeout=0.2)
            except Exception:
                pass
            finally:
                if p_out is not None:
                    with contextlib.suppress(Exception):
                        p_out.kill()
                    if p_out.stdin:
                        with contextlib.suppress(Exception):
                            p_out.stdin.close()
                    with contextlib.suppress(Exception):
                        p_out.wait(timeout=1.0)
                with self.lock:
                    if self.procs == (p_out,):
                        self.procs = ()
                    if self.gen == my_gen:
                        self._active = False
                        self._current_path = None
                if on_done is not None:
                    with contextlib.suppress(Exception):
                        on_done()

        threading.Thread(target=_chime, daemon=True).start()
        return True


class ScreenVoiceRecorder:
    """Captures up to 60.5 s (since 11-12; was 15.5 s) of 16kHz mono PCM from thinksmart_mic on screen demand (0% idle CPU)."""

    def __init__(self):
        self.lock = asyncio.Lock()
        self.proc = None
        self.buf = bytearray()
        self.reader_task = None
        self.started_mono = 0.0
        self.finished_mono = 0.0
        self.aborted_reason = ''
        self.gen = 0
        self._recording = False

    @property
    def is_recording(self) -> bool:
        return self._recording

    async def start(self, on_done=None):
        async with self.lock:
            if _media_busy():
                raise RuntimeError('当前正在视频通话或投屏，暂时无法录语音留言')
            await self._stop_locked()
            self.gen += 1
            my_gen = self.gen
            self.buf = bytearray()
            self.finished_mono = 0.0
            self.aborted_reason = ''
            loop = asyncio.get_running_loop()
            self.proc = await asyncio.create_subprocess_exec(
                '/usr/bin/parec',
                '--device=thinksmart_mic',
                '--format=s16le',
                '--rate=16000',
                '--channels=1',
                '--latency-msec=40',
                env=_pulse_env(),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            self.started_mono = time.monotonic()
            self._recording = True
            proc = self.proc

            async def _drain():
                max_bytes = int(60.6 * 32000)
                last_data = time.monotonic()
                try:
                    while proc.stdout and len(self.buf) < max_bytes:
                        if _media_busy():
                            self.aborted_reason = '通话或投屏中已自动取消录音'
                            break
                        if time.monotonic() - self.started_mono >= 62.0 or time.monotonic() - last_data >= 5.0:
                            break
                        try:
                            chunk = await asyncio.wait_for(proc.stdout.read(4096), timeout=1.0)
                        except asyncio.TimeoutError:
                            continue
                        if not chunk:
                            break
                        last_data = time.monotonic()
                        if _media_busy():
                            self.aborted_reason = '通话或投屏中已自动取消录音'
                            break
                        take = min(len(chunk), max_bytes - len(self.buf))
                        self.buf.extend(chunk[:take])
                        if len(self.buf) >= max_bytes:
                            break
                except Exception:
                    pass
                finally:
                    if proc.returncode is None:
                        with contextlib.suppress(Exception):
                            proc.terminate()
                        try:
                            await asyncio.wait_for(proc.wait(), timeout=1.0)
                        except BaseException as exc:
                            with contextlib.suppress(Exception):
                                proc.kill()
                            with contextlib.suppress(BaseException):
                                await asyncio.wait_for(proc.wait(), timeout=1.0)
                            if isinstance(exc, asyncio.CancelledError):
                                raise
                    if self.gen == my_gen:
                        self._recording = False
                        self.finished_mono = time.monotonic()

                        def _expire_stale_buf():
                            if self.gen == my_gen and not self._recording and (self.buf or self.aborted_reason):
                                self.buf = bytearray()
                                self.aborted_reason = ''

                        with contextlib.suppress(RuntimeError):
                            loop.call_later(15.0, _expire_stale_buf)
                        if on_done is not None:
                            with contextlib.suppress(Exception):
                                on_done()

            self.reader_task = asyncio.create_task(_drain())
            return {'ok': True, 'max_seconds': 60}

    async def _stop_locked(self) -> bytes:
        self.gen += 1
        self.finished_mono = 0.0
        proc, rtask = self.proc, self.reader_task
        self.proc, self.reader_task = None, None
        self._recording = False
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(Exception):
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=1.2)
            except BaseException as exc:
                with contextlib.suppress(Exception):
                    proc.kill()
                with contextlib.suppress(BaseException):
                    await asyncio.wait_for(proc.wait(), timeout=1.0)
                if isinstance(exc, asyncio.CancelledError):
                    raise
        if rtask is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(rtask, timeout=1.0)
            if not rtask.done():
                rtask.cancel()
                await asyncio.gather(rtask, return_exceptions=True)
        raw = bytes(self.buf)
        self.buf = bytearray()
        return raw

    async def cancel(self):
        async with self.lock:
            self.aborted_reason = ''
            await self._stop_locked()
        return {'ok': True}

    async def finish_to_mp3(self) -> tuple[bytes, float]:
        async with self.lock:
            was_rec = self._recording
            fin_mono = self.finished_mono
            aborted = self.aborted_reason
            self.aborted_reason = ''
            raw = await self._stop_locked()
        if aborted:
            raise ValueError(aborted)
        if not was_rec and (fin_mono <= 0.0 or time.monotonic() - fin_mono > 15.0):
            raise ValueError('录音未开启或已超时，请重录')
        if not raw:
            raise ValueError('没有录到声音，请重试')
        return await asyncio.get_running_loop().run_in_executor(_IO_POOL, _transcode_to_voice_mp3, raw, True)


def _left_txt(sec) -> str:
    """说给人听的时长：45 秒、3 分钟、3 分 5 秒、1 小时 5 分钟。"""
    s = max(0, int(round(float(sec or 0))))
    if s < 60:
        return f'{s} 秒'
    h, m, s = s // 3600, s % 3600 // 60, s % 60
    if h:
        return f'{h} 小时' + (f' {m} 分钟' if m else '')
    return f'{m} 分 {s} 秒' if s else f'{m} 分钟'


class DeskTimer:
    """Lightweight event-loop timer supporting both countdown (chimes on completion) and stopwatch (count-up + laps)."""

    def __init__(self, on_change, on_alarm, timer_path=None):
        self.mode = 'countdown'  # 'countdown' | 'stopwatch'
        self.phase = None        # None | 'running' | 'paused' | 'done'
        self.total = 0
        self.deadline = 0.0
        self.paused_rem = 0.0
        self.started_at = 0.0
        self.elapsed_acc = 0.0
        self.laps = []
        self.done_until = 0.0
        self.label = ''
        self.seq = 0
        self.timer_path = Path(timer_path) if timer_path is not None else None
        self._handle = None
        self._clear_handle = None
        self._alarm_tasks = set()
        self._on_change = on_change
        self._on_alarm = on_alarm

    def _save_state(self):
        tp = self.timer_path
        if tp is None:
            return
        with contextlib.suppress(OSError):
            if self.phase not in ('running', 'paused'):
                if not tp.is_symlink():
                    tp.unlink(missing_ok=True)
                return
            now_m = time.monotonic()
            now_w = time.time()
            doc = {
                'mode': self.mode,
                'phase': self.phase,
                'total': int(self.total or 0),
                'label': self.label,
                'laps': list(self.laps[:20]),
                'boot_id': _read_boot_id(),
                'saved_mono': round(now_m, 3),
                'saved_wall': round(now_w, 3),
            }
            if self.mode == 'stopwatch':
                el = self.elapsed_acc + (max(0.0, now_m - self.started_at) if self.phase == 'running' else 0.0)
                doc['elapsed'] = round(min(86400.0, el), 3)
            else:
                rem = max(0.5, self.deadline - now_m) if self.phase == 'running' else max(0.5, self.paused_rem)
                doc['rem'] = round(min(10800.0, rem), 3)
            _write_private_bytes(tp, json.dumps(doc, ensure_ascii=False).encode('utf-8'))

    def restore_on_start(self):
        tp = self.timer_path
        if tp is None or not tp.exists() or self.phase is not None:
            return
        try:
            raw = json.loads(_read_regular_bytes(tp, 32768, private=True).decode('utf-8'))
            if not isinstance(raw, dict):
                return
            mode = raw.get('mode')
            phase = raw.get('phase')
            if mode not in ('countdown', 'stopwatch') or phase not in ('running', 'paused'):
                return
            now_m = time.monotonic()
            now_w = time.time()
            saved_mono = float(raw.get('saved_mono') or 0.0)
            saved_wall = float(raw.get('saved_wall') or 0.0)
            cur_boot = _read_boot_id()
            if cur_boot and raw.get('boot_id') == cur_boot and now_m >= saved_mono > 0.0:
                dt_sec = max(0.0, now_m - saved_mono)
            elif saved_wall > 1700000000.0 and now_w >= saved_wall:
                dt_sec = max(0.0, now_w - saved_wall)
            elif cur_boot and raw.get('boot_id') and raw.get('boot_id') != cur_boot and saved_wall > 1700000000.0 and now_w < saved_wall:
                if mode == 'countdown' and phase == 'running':
                    self.phase = None
                    self._save_state()
                    return
                dt_sec = 0.0
            else:
                dt_sec = 0.0
            self.mode = mode
            self.label = str(raw.get('label') or '').strip()[:20]
            laps_in = raw.get('laps') if isinstance(raw.get('laps'), list) else []
            clean_laps = []
            for lp in laps_in[:20]:
                if isinstance(lp, dict) and type(lp.get('idx')) is int and isinstance(lp.get('split'), (int, float)) and isinstance(lp.get('total'), (int, float)):
                    clean_laps.append({'idx': lp['idx'], 'split': round(float(lp['split']), 1), 'total': round(float(lp['total']), 1)})
            self.laps = clean_laps
            if mode == 'stopwatch':
                self.total = 0
                saved_el = max(0.0, float(raw.get('elapsed') or 0.0))
                if phase == 'paused':
                    self.elapsed_acc = min(86400.0, saved_el)
                    self.phase = 'paused'
                else:
                    cur_el = saved_el + dt_sec
                    if cur_el >= 86400.0:
                        self.elapsed_acc = 86400.0
                        self.phase = 'paused'
                    else:
                        self.elapsed_acc = cur_el
                        self.started_at = now_m
                        self.phase = 'running'
                        self._arm(max(1.0, 86400.0 - cur_el))
            else:
                self.total = max(5, min(10800, int(raw.get('total') or 900)))
                saved_rem = max(0.5, min(10800.0, float(raw.get('rem') or self.total)))
                if phase == 'paused':
                    self.paused_rem = saved_rem
                    self.phase = 'paused'
                else:
                    rem = saved_rem - dt_sec
                    if rem > 0.5:
                        self.paused_rem = rem
                        self.deadline = now_m + rem
                        self.phase = 'running'
                        self._arm(rem)
                    elif rem > -120.0:
                        self.paused_rem = 0.05
                        self.deadline = now_m + 0.05
                        self.phase = 'running'
                        self._arm(0.05)
                    else:
                        self.phase = None
                        self._save_state()
                        return
            self.seq += 1
            self._save_state()
            self._on_change()
        except Exception:
            with contextlib.suppress(OSError):
                if not tp.is_symlink():
                    tp.unlink(missing_ok=True)

    def shutdown(self):
        if self.phase in ('running', 'paused'):
            self._save_state()
        self._cancel_handles()
        for t in list(self._alarm_tasks):
            t.cancel()

    def _cancel_handles(self):
        if self._handle is not None:
            self._handle.cancel()
            self._handle = None
        if self._clear_handle is not None:
            self._clear_handle.cancel()
            self._clear_handle = None

    def _arm(self, delay: float):
        self._cancel_handles()
        loop = asyncio.get_running_loop()
        self._handle = loop.call_later(max(0.05, delay), self._finish)

    def _finish(self):
        self._handle = None
        if self.phase != 'running':
            return
        if self.mode == 'stopwatch':
            self.elapsed_acc = 86400.0
            self.phase = 'paused'
            self.seq += 1
            self._save_state()
            self._on_change()
            return
        self.phase = 'done'
        self.paused_rem = 0.0
        self.done_until = time.monotonic() + 90.0
        self.seq += 1
        alarm_seq = self.seq
        self._save_state()
        self._on_change()
        loop = asyncio.get_running_loop()
        self._clear_handle = loop.call_later(90.0, self._auto_clear_done)
        try:
            coro = self._on_alarm(self.label, self.total, alarm_seq)
        except TypeError:
            coro = self._on_alarm(self.label, self.total)
        t = asyncio.create_task(coro)
        self._alarm_tasks.add(t)
        t.add_done_callback(self._alarm_tasks.discard)

    def _auto_clear_done(self):
        self._clear_handle = None
        if self.phase == 'done':
            self.phase = None
            self.seq += 1
            self._save_state()
            self._on_change()

    def start(self, seconds: int, label: str = '') -> dict:
        sec = max(5, min(10800, int(seconds)))
        self.mode = 'countdown'
        self.total = sec
        self.label = str(label or '').strip()[:20]
        self.phase = 'running'
        self.deadline = time.monotonic() + sec
        self.paused_rem = float(sec)
        self.laps = []
        self.seq += 1
        self._arm(float(sec))
        self._save_state()
        self._on_change()
        return {'ok': True, 'timer': self.public(), 'message': f'已开启 {max(1, round(sec / 60))} 分钟倒计时'}

    def start_stopwatch(self, label: str = '') -> dict:
        self._cancel_handles()
        self.mode = 'stopwatch'
        self.total = 0
        self.label = str(label or '').strip()[:20]
        self.phase = 'running'
        self.started_at = time.monotonic()
        self.elapsed_acc = 0.0
        self.laps = []
        self.seq += 1
        self._arm(86400.0)
        self._save_state()
        self._on_change()
        return {'ok': True, 'timer': self.public(), 'message': '已开启正向计时'}

    def set_label(self, label: str) -> dict:
        if self.phase not in ('running', 'paused', 'done'):
            return {'ok': False, 'error': '当前未在计时'}
        self.label = str(label or '').strip()[:20]
        self.seq += 1
        self._save_state()
        self._on_change()
        return {'ok': True, 'timer': self.public()}

    def lap(self) -> dict:
        if self.mode != 'stopwatch' or self.phase not in ('running', 'paused'):
            return {'ok': False, 'error': '当前未在正向计时'}
        now = time.monotonic()
        cur = self.elapsed_acc + (max(0.0, now - self.started_at) if self.phase == 'running' else 0.0)
        tot = round(cur, 1)
        prev_tot = self.laps[0]['total'] if self.laps else 0.0
        if self.laps and tot - prev_tot < 0.08:
            return {'ok': True, 'timer': self.public()}
        split = round(max(0.1, tot - prev_tot), 1)
        idx = (self.laps[0]['idx'] + 1) if self.laps else 1
        self.laps = [{'idx': idx, 'split': split, 'total': tot}] + self.laps[:19]
        self.seq += 1
        self._save_state()
        self._on_change()
        return {'ok': True, 'timer': self.public()}

    def pause(self) -> dict:
        if self.phase != 'running':
            return {'ok': False, 'error': '计时器未在运行'}
        now = time.monotonic()
        if self.mode == 'stopwatch':
            self.elapsed_acc = min(86400.0, self.elapsed_acc + max(0.0, now - self.started_at))
        else:
            self.paused_rem = max(0.5, self.deadline - now)
        self.phase = 'paused'
        self._cancel_handles()
        self.seq += 1
        self._save_state()
        self._on_change()
        return {'ok': True, 'timer': self.public()}

    def resume(self) -> dict:
        if self.phase != 'paused':
            return {'ok': False, 'error': '计时器未处于暂停态'}
        if self.mode == 'stopwatch' and self.elapsed_acc >= 86400.0:
            return {'ok': False, 'error': '正向计时已达 24 小时上限'}
        now = time.monotonic()
        self.phase = 'running'
        if self.mode == 'stopwatch':
            self.started_at = now
            self._arm(max(1.0, 86400.0 - self.elapsed_acc))
        else:
            rem = max(0.5, self.paused_rem)
            self.deadline = now + rem
            self._arm(rem)
        self.seq += 1
        self._save_state()
        self._on_change()
        return {'ok': True, 'timer': self.public()}

    def add_seconds(self, delta: int) -> dict:
        if self.mode == 'stopwatch':
            return self.lap()
        if self.phase not in ('running', 'paused', 'done'):
            return {'ok': False, 'error': '当前没有倒计时'}
        d = max(-3600, min(3600, int(delta)))
        if self.phase == 'done':
            if d <= 0:
                return self.stop()
            return self.start(max(30, d), self.label)
        if self.phase == 'running':
            rem = max(5.0, min(10800.0, (self.deadline - time.monotonic()) + d))
            self.deadline = time.monotonic() + rem
            self.total = min(10800, max(int(math.ceil(rem)), self.total + max(0, d)))
            self._arm(rem)
        else:
            self.paused_rem = max(5.0, min(10800.0, self.paused_rem + d))
            self.total = min(10800, max(int(math.ceil(self.paused_rem)), self.total + max(0, d)))
        self.seq += 1
        self._save_state()
        self._on_change()
        return {'ok': True, 'timer': self.public()}

    def stop(self) -> dict:
        self._cancel_handles()
        self.phase = None
        self.total = 0
        self.paused_rem = 0.0
        self.elapsed_acc = 0.0
        self.laps = []
        self.seq += 1
        self._save_state()
        self._on_change()
        return {'ok': True, 'timer': None, 'message': '已结束计时'}

    def public(self):
        if self.phase is None:
            return None
        now = time.monotonic()
        if self.mode == 'stopwatch':
            el = min(86400.0, self.elapsed_acc + (max(0.0, now - self.started_at) if self.phase == 'running' else 0.0))
            return {
                'mode': 'stopwatch',
                'phase': self.phase,
                'elapsed': round(el, 1),
                'laps': list(self.laps[:8]),
                'label': self.label,
                'seq': self.seq,
            }
        if self.phase == 'done' and now >= self.done_until:
            self._cancel_handles()
            self._auto_clear_done()
            return None
        if self.phase == 'running':
            rem = max(0.0, self.deadline - now)
        elif self.phase == 'paused':
            rem = max(0.0, self.paused_rem)
        else:
            rem = 0.0
        return {
            'mode': 'countdown',
            'phase': self.phase,
            'total': self.total,
            'remaining': round(rem, 1),
            'label': self.label,
            'seq': self.seq,
        }


# ---- HTTP ---------------------------------------------------------------------------------
DESK_TIMER = web.AppKey('desk_timer', DeskTimer)
FIRE_REMINDERS = web.AppKey('fire_reminders', object)   # 2026-11-12: the reminder step, for the tests
RETRY_TRANSCRIPTS = web.AppKey('retry_transcripts', object)


async def _read_bounded(stream, max_bytes: int) -> bytes:
    if hasattr(stream, 'iter_chunked'):
        buf = bytearray()
        async for chunk in stream.iter_chunked(min(65536, max_bytes + 1)):
            buf.extend(chunk)
            if len(buf) > max_bytes:
                break
        return bytes(buf)
    return await stream.read(max_bytes + 1)


async def _get_json(session, url, timeout=2.0, max_bytes=262144, etag_box=None):
    hdrs = {'If-None-Match': etag_box['etag']} if etag_box and etag_box.get('etag') else None
    try:
        async with session.get(url, headers=hdrs, timeout=aiohttp.ClientTimeout(total=timeout)) as r:
            if r.status == 304 and etag_box and isinstance(etag_box.get('data'), dict):
                return etag_box['data']
            raw = await _read_bounded(r.content, max_bytes)
            if r.status != 200 or len(raw) > max_bytes:
                if etag_box is not None:
                    etag_box['etag'], etag_box['data'] = '', None
                return None
            data = json.loads(raw.decode('utf-8'))
            if not isinstance(data, dict):
                if etag_box is not None:
                    etag_box['etag'], etag_box['data'] = '', None
                return None
            if etag_box is not None:
                etag_box['etag'] = r.headers.get('ETag') or ''
                etag_box['data'] = data
            return data
    except Exception:
        if etag_box is not None:
            etag_box['etag'], etag_box['data'] = '', None
        return None


async def _post_json(session, url, body, timeout=5.0, headers=None):
    try:
        async with session.post(url, json=body, headers=headers or {}, timeout=aiohttp.ClientTimeout(total=timeout)) as r:
            raw = await _read_bounded(r.content, 65536)
            try:
                data = json.loads(raw.decode('utf-8')) if raw and len(raw) <= 65536 else None
            except ValueError:
                data = None
            return r.status, data if isinstance(data, dict) else None
    except Exception:
        return 0, None


def _amb_public(amb):
    if not amb:
        return None
    raw_lg = amb.get('layer_gain')
    lg = round(max(0.1, min(1.0, float(raw_lg))), 2) if (type(raw_lg) in (int, float) and math.isfinite(raw_lg)) else 0.45
    out = {k: str(amb.get(k) or '')[:80] for k in ('preset', 'name', 'primary_name', 'icon', 'desc', 'layer', 'layer_name', 'layer_icon')}
    out['layer_gain'] = lg
    if type(amb.get('seq')) is int:
        out['seq'] = amb['seq']
    return out


_SUNRISE_MEMO = {'key': None, 'sr': None}


def _sunrise_wake_active(now_wall: float | None = None) -> bool:
    try:
        p_str = str(SUNRISE_RUNTIME_PATH)
        try:
            st = os.lstat(SUNRISE_RUNTIME_PATH)
            sig = (p_str, st.st_ino, st.st_mtime_ns, st.st_size) if stat.S_ISREG(st.st_mode) else None
        except OSError:
            _SUNRISE_MEMO['key'] = (p_str, None)
            _SUNRISE_MEMO['sr'] = None
            return False
        if sig is None:
            return False
        if _SUNRISE_MEMO['key'] == sig:
            sr = _SUNRISE_MEMO['sr']
        else:
            sr = json.loads(_read_regular_bytes(SUNRISE_RUNTIME_PATH, 4096).decode('utf-8'))
            _SUNRISE_MEMO['key'] = sig
            _SUNRISE_MEMO['sr'] = sr
        if not isinstance(sr, dict) or 'stopped' in sr:
            return False
        st_w, ramp, shold = sr.get('start'), sr.get('ramp'), sr.get('hold')
        if not all(type(v) in (int, float) and math.isfinite(v) for v in (st_w, ramp, shold)):
            return False
        ts_now = time.time() if now_wall is None else now_wall
        return 0 < ramp <= 3600 and 0 <= shold <= 7200 and st_w <= ts_now < st_w + ramp + shold
    except (OSError, ValueError):
        return False


def _music_problem(t: dict) -> str:
    """Why this song does not play, short enough for the card (2026-12-22 Claude r107)."""
    text = ' '.join(str(t.get('problem') or '').split())
    if len(text) > 22 and t.get('is_subsonic'):
        return f"连不上「{str(t.get('source') or 'NAS')[:12]}」，这首歌放不了"
    return text[:60]


def _music_public(st):
    if not st:
        return None
    t = st.get('track') if isinstance(st.get('track'), dict) else None
    vol = st.get('volume')
    pm = st.get('play_mode')
    lseq = st.get('lyrics_seq')
    amb = st.get('ambient') if isinstance(st.get('ambient'), dict) else None
    return {'playing': bool(st.get('playing')), 'paused': bool(st.get('paused')),
            'elapsed': st.get('elapsed') if type(st.get('elapsed')) in (int, float) else 0,
            'duration': st.get('duration') if type(st.get('duration')) in (int, float) else 0,
            'volume': int(vol) if type(vol) in (int, float) else 55,
            'play_mode': pm if pm in ('loop', 'shuffle', 'single') else 'loop',
            'lyrics_seq': int(lseq) if type(lseq) is int else 0,
            'ambient': _amb_public(amb),
            'sleep': st.get('sleep') if isinstance(st.get('sleep'), dict) else None,
            'sleep_session': st.get('sleep_session') if isinstance(st.get('sleep_session'), dict) else None,
            'sleep_preview': st.get('sleep_preview') if isinstance(st.get('sleep_preview'), dict) else None,
            'sunrise_wake': _sunrise_wake_active(),
            'boot_id': st.get('boot_id'),
            'open_ui_seq': int(st.get('open_ui_seq') or 0) if type(st.get('open_ui_seq')) in (int, float) else 0,
            'open_ui_fresh': bool(st.get('open_ui_fresh')),
            'open_ui_tab': str(st.get('open_ui_tab') or '')[:16],
            'track': ({
                **{k: str(t.get(k) or '')[:300] for k in ('title', 'artist', 'mid', 'radio_id', 'desc',
                                                        'source', 'nas_source', 'album', 'quality')},
                'is_local': bool(t.get('file') or t.get('is_local')),
                'is_subsonic': bool(t.get('is_subsonic')),
                'cover': str(t.get('cover') or '')[:1600],
                'is_live': bool(t.get('is_live')),
                'missing': t.get('missing') is True,
                'problem': _music_problem(t),
            } if t else None)}



# ---- family countdowns / birthdays / anniversaries / count-up (2026-11-13) ------------------
MAX_COUNTDOWNS = 60
CD_TITLE_MAX = 24
CD_KINDS = ('once', 'yearly_solar', 'yearly_lunar', 'countup')
CD_CATS = ('exam', 'birthday', 'anniv', 'life')
LUNAR_M_CN = ('', '正月', '二月', '三月', '四月', '五月', '六月', '七月', '八月', '九月', '十月', '冬月', '腊月')
LUNAR_D_CN = (
    '', '初一', '初二', '初三', '初四', '初五', '初六', '初七', '初八', '初九', '初十',
    '十一', '十二', '十三', '十四', '十五', '十六', '十七', '十八', '十九', '二十',
    '廿一', '廿二', '廿三', '廿四', '廿五', '廿六', '廿七', '廿八', '廿九', '三十',
)
_CN_DIG = {'零': 0, '〇': 0, '一': 1, '二': 2, '两': 2, '三': 3, '四': 4, '五': 5, '六': 6, '七': 7, '八': 8, '九': 9}


def _infer_cd_cat(title: str, kind: str) -> str:
    t = title or ''
    if any(k in t for k in ('生日', '生辰', '周岁', '寿', '诞辰')):
        return 'birthday'
    if any(k in t for k in ('考', '中考', '高考', '期末', '期中', '开学', '放假', '寒假', '暑假', '比赛', '竞赛', '报名', '答辩', '查分')):
        return 'exam'
    if any(k in t for k in ('纪念', '结婚', '领证', '相识', '恋爱', '在一起', '周年', '乔迁', '入职')):
        return 'anniv'
    return 'life'


def _solar_in_year(year: int, month: int, day: int) -> dt.date:
    if month == 2 and day == 29 and not _pycal.isleap(year):
        return dt.date(year, 2, 28)
    return dt.date(year, month, day)


def _lunar_occ_in_year(ly: int, lm: int, ld: int, is_leap: bool):
    if Lunar is None or LunarYear is None or LunarMonth is None:
        return None
    try:
        leap_m = LunarYear.fromYear(ly).getLeapMonth()
        eff_m = -lm if (is_leap and leap_m == lm) else lm
        m_obj = LunarMonth.fromYm(ly, eff_m)
        if m_obj is None:
            eff_m = lm
            m_obj = LunarMonth.fromYm(ly, eff_m)
        max_d = m_obj.getDayCount() if m_obj is not None else 29
        eff_d = min(max(1, ld), max_d)
        s = Lunar.fromYmd(ly, eff_m, eff_d).getSolar()
        return dt.date(s.getYear(), s.getMonth(), s.getDay())
    except Exception:
        return None


def _next_lunar_occ(today: dt.date, lm: int, ld: int, is_leap: bool):
    if Solar is None:
        return today, today.year
    base_ly = Solar.fromYmd(today.year, today.month, today.day).getLunar().getYear()
    best = None
    for ly in (base_ly - 1, base_ly, base_ly + 1, base_ly + 2):
        cand = _lunar_occ_in_year(ly, lm, ld, is_leap)
        if cand is not None and cand >= today:
            if best is None or cand < best[0]:
                best = (cand, ly)
    if best is not None:
        return best
    cand = _lunar_occ_in_year(base_ly, lm, ld, is_leap) or today
    return cand, base_ly


def _solar_lunar_str(d: dt.date) -> str:
    if Solar is None:
        return ''
    try:
        lu = Solar.fromYmd(d.year, d.month, d.day).getLunar()
        return f'农历{lu.getMonthInChinese()}月{lu.getDayInChinese()}'
    except Exception:
        return ''


def _parse_cn_num(s: str):
    s = (s or '').strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    if s == '初十':
        return 10
    if s.startswith('初') and len(s) == 2 and s[1] in _CN_DIG:
        return _CN_DIG[s[1]]
    if s == '十':
        return 10
    if s == '二十' or s == '廿':
        return 20
    if s == '三十' or s == '卅':
        return 30
    if s.startswith('十') and len(s) == 2 and s[1] in _CN_DIG:
        return 10 + _CN_DIG[s[1]]
    if s.startswith('廿') and len(s) == 2 and s[1] in _CN_DIG:
        return 20 + _CN_DIG[s[1]]
    if s.startswith('卅') and len(s) == 2 and s[1] in _CN_DIG:
        return 30 + _CN_DIG[s[1]]
    if s.startswith('二') and len(s) >= 2 and '百' not in s:
        rest = s[2:] if s.startswith('二十') else s[1:]
        if len(rest) == 1 and rest in _CN_DIG:
            return 20 + _CN_DIG[rest]
    if all(ch in _CN_DIG for ch in s):
        val = 0
        for ch in s:
            val = val * 10 + _CN_DIG[ch]
        return val
    # Standard Chinese numerals 1..999 with 百 / 十 (e.g. 四十五, 九十, 一百, 一百零五, 一百二十, 两百)
    rem = s
    total = 0
    if '百' in rem:
        hp, rem = rem.split('百', 1)
        if len(hp) != 1 or hp not in _CN_DIG or _CN_DIG[hp] == 0:
            return None
        total += _CN_DIG[hp] * 100
        if not rem:
            return total
        if rem[0] in ('零', '〇'):
            rem = rem[1:]
            if not rem:
                return total
            if '十' not in rem:
                return (total + _CN_DIG[rem]) if (len(rem) == 1 and rem in _CN_DIG) else None
        elif len(rem) == 1 and rem in _CN_DIG:
            # Colloquial '一百五' -> 150
            return total + _CN_DIG[rem] * 10
    if '十' in rem:
        tp, up = rem.split('十', 1)
        if tp == '':
            tval = 1
        elif len(tp) == 1 and tp in _CN_DIG and _CN_DIG[tp] > 0:
            tval = _CN_DIG[tp]
        else:
            return None
        total += tval * 10
        if not up:
            return total
        if len(up) == 1 and up in _CN_DIG:
            return total + _CN_DIG[up]
        return None
    return None


def parse_lunar_spec(raw) -> tuple:
    """Parse Chinese/numeric lunar month-day text like '闰六月十五', '腊月廿八', '10-12', '十月12日' -> (m, d, leap)."""
    s = str(raw or '').strip().replace('农历', '').replace('阴历', '').strip()
    if not s:
        raise ValueError('农历日期不能为空')
    is_leap = False
    if s.startswith('闰'):
        is_leap = True
        s = s[1:].strip()
    m_num = re.fullmatch(r'(\d{1,2})[-/.月](\d{1,2})[日号]?', s)
    if m_num:
        lm, ld = int(m_num.group(1)), int(m_num.group(2))
        if 1 <= lm <= 12 and 1 <= ld <= 30:
            return lm, ld, is_leap
        raise ValueError('农历月日超出范围')
    m_map = {'正': 1, '一': 1, '元': 1, '二': 2, '三': 3, '四': 4, '五': 5, '六': 6,
             '七': 7, '八': 8, '九': 9, '十': 10, '十一': 11, '冬': 11, '十二': 12, '腊': 12}
    if '月' in s:
        mp, dp = s.split('月', 1)
        mp = mp.strip()
        dp = dp.strip().rstrip('日号')
        lm = int(mp) if mp.isdigit() else m_map.get(mp)
        ld = _parse_cn_num(dp)
        if lm and ld and 1 <= lm <= 12 and 1 <= ld <= 30:
            return lm, ld, is_leap
    raise ValueError('没听清农历几月几日，例如“农历十月十二”')


def convert_calendar_preview(cal: str, y: int, m: int, d: int, is_leap: bool = False, today: dt.date = None, yearly_rule: bool = False) -> dict:
    today = today or dt.datetime.now(LOCAL_TZ).date()
    y = max(1920, min(2099, int(y)))
    m = max(1, min(12, int(m)))
    if cal == 'lunar':
        if Solar is None or Lunar is None or LunarYear is None or LunarMonth is None:
            raise ValueError('农历组件不可用')
        leap_in_year = LunarYear.fromYear(y).getLeapMonth()
        if yearly_rule:
            max_d = 30
            eff_d = max(1, min(int(d), 30))
            eff_leap = bool(is_leap)
            next_occ, next_occ_ly = _next_lunar_occ(today, m, eff_d, eff_leap)
            sd = next_occ
            occ_ly = next_occ_ly
        else:
            eff_leap = bool(is_leap and leap_in_year == m)
            eff_m = -m if eff_leap else m
            m_obj = LunarMonth.fromYm(y, eff_m)
            max_d = m_obj.getDayCount() if m_obj is not None else 29
            eff_d = max(1, min(int(d), max_d))
            lu = Lunar.fromYmd(y, eff_m, eff_d)
            so = lu.getSolar()
            sd = dt.date(so.getYear(), so.getMonth(), so.getDay())
            next_occ, next_occ_ly = _next_lunar_occ(today, m, eff_d, bool(is_leap))
            occ_ly = y
        return {
            'ok': True, 'cal': 'lunar',
            'solar': sd.isoformat(), 'solar_y': sd.year, 'solar_m': sd.month, 'solar_d': sd.day,
            'weekday': '星期' + WEEK_CN[sd.weekday()],
            'lunar_y': occ_ly, 'lunar_m': m, 'lunar_d': eff_d, 'lunar_leap': eff_leap,
            'leap_month_in_year': leap_in_year, 'max_days': max_d,
            'lunar_label': f'农历{"闰" if eff_leap else ""}{LUNAR_M_CN[m]}{LUNAR_D_CN[eff_d]}',
            'days_from_today': (sd - today).days,
            'next_yearly_solar': next_occ.isoformat(),
            'next_yearly_days': (next_occ - today).days,
            'next_yearly_occ_year': next_occ_ly,
        }
    max_d = (29 if m == 2 else _pycal.monthrange(2024, m)[1]) if yearly_rule else _pycal.monthrange(y, m)[1]
    eff_d = max(1, min(int(d), max_d))
    cand_yr = _solar_in_year(today.year, m, eff_d)
    if cand_yr < today:
        cand_yr = _solar_in_year(today.year + 1, m, eff_d)
    sd = cand_yr if yearly_rule else dt.date(y, m, eff_d)
    lu_y, lu_m, lu_d, lu_leap, leap_in_y, lu_lbl = sd.year, m, sd.day, False, 0, ''
    if Solar is not None:
        lu = Solar.fromYmd(sd.year, sd.month, sd.day).getLunar()
        raw_lm = lu.getMonth()
        lu_y, lu_m, lu_d, lu_leap = lu.getYear(), abs(raw_lm), lu.getDay(), (raw_lm < 0)
        leap_in_y = LunarYear.fromYear(lu_y).getLeapMonth() if LunarYear is not None else 0
        lu_lbl = f'农历{"闰" if lu_leap else ""}{LUNAR_M_CN[lu_m]}{LUNAR_D_CN[lu_d]}'
    return {
        'ok': True, 'cal': 'solar',
        'solar': sd.isoformat(), 'solar_y': sd.year, 'solar_m': m, 'solar_d': eff_d if yearly_rule else sd.day,
        'weekday': '星期' + WEEK_CN[sd.weekday()],
        'lunar_y': lu_y, 'lunar_m': lu_m, 'lunar_d': lu_d, 'lunar_leap': lu_leap,
        'leap_month_in_year': leap_in_y, 'max_days': max_d,
        'lunar_label': lu_lbl,
        'days_from_today': (sd - today).days,
        'next_yearly_solar': cand_yr.isoformat(),
        'next_yearly_days': (cand_yr - today).days,
        'next_yearly_occ_year': cand_yr.year,
    }


_CD_MILESTONES = (7, 21, 30, 50, 100, 200, 500, 1000, 2000, 3000, 5000, 10000, 20000, 30000)


def _cd_marks(orig: dt.date, days: int) -> tuple:
    y = (orig + dt.timedelta(days=max(0, days))).year - orig.year
    marks = [(m, f'{m} 天') for m in _CD_MILESTONES]
    for n in range(max(1, y - 1), y + 3):
        if orig.year + n <= 9998:
            marks.append(((_solar_in_year(orig.year + n, orig.month, orig.day) - orig).days, f'满 {n} 年'))
    marks.sort()
    last = max((m for m in marks if m[0] <= days), default=(0, ''))
    return last, min((m for m in marks if m[0] > days), default=(days + 365, f'{days + 365} 天'))


def _cd_span_and_progress(kind: str, days: int, today: dt.date, target_iso: str, created_at: float) -> tuple:
    """Return (span_hint, progress_pct, progress_label) with 0..100 integer-friendly float."""
    if kind == 'countup':
        if days < 0:
            ad = abs(days)
            return (f'{ad} 天后开始', 0, f'将于 {target_iso} 开始累计')
        (prev, prev_name), (nxt, nxt_name) = _cd_marks(dt.date.fromisoformat(target_iso), days)
        rem = nxt - days
        if days and days == prev:
            hint = f'今天{prev_name}' if prev_name.startswith('满') else f'已达成 {days} 天里程碑'
            return (hint, 100, f'里程碑达成 · 下一目标 {nxt_name}')
        pct = max(4, min(100, round((days - prev) * 100 / max(1, nxt - prev))))
        return (f'距{"" if nxt_name.startswith("满") else " "}{nxt_name}还差 {rem} 天', pct, f'下一里程碑 {nxt_name} · 还差 {rem} 天')

    if days == 0:
        return ('就是今天', 100, '今天到期 · 重要日子')
    if days < 0:
        ad = abs(days)
        hint = '昨天' if ad == 1 else ('前天' if ad == 2 else f'已过去 {ad} 天')
        return (hint, 100, f'目标日已过去 {ad} 天')

    if days == 1:
        hint = '明天'
    elif days == 2:
        hint = '后天'
    elif days < 14:
        hint = f'{days} 天后'
    elif days < 60:
        w, r = divmod(days, 7)
        hint = f'约 {w} 周' + (f' {r} 天' if r else '')
    else:
        mo, r = divmod(days, 30)
        wk = round(days / 7)
        hint = f'约 {mo} 个月' + (f' {r} 天' if r >= 3 else '') + f' · {wk} 周'

    if kind.startswith('yearly_'):
        pct = max(4, min(99, round(max(0, 365 - min(365, days)) * 100 / 365)))
        plbl = f'年度周期进度 · 还有 {days} 天（{hint}）'
    else:
        created_d = today
        if created_at and created_at > 946684800:
            try:
                created_d = dt.datetime.fromtimestamp(created_at, LOCAL_TZ).date()
            except (OSError, OverflowError, ValueError):
                created_d = today
        tgt_d = dt.date.fromisoformat(target_iso)
        total_d = (tgt_d - created_d).days
        if total_d > days and total_d >= 2:
            done_d = total_d - days
            pct = max(4, min(99, round(done_d * 100 / total_d)))
            plbl = f'自添加已走过 {done_d}/{total_d} 天 · 剩余 {hint}'
        else:
            pct = max(6, min(96, round(max(0, 100 - min(95, days)))))
            plbl = f'距离目标还有 {days} 天（{hint}）'
    return (hint, pct, plbl)


def _enrich_cd(item: dict, today: dt.date) -> dict:
    kind = item.get('kind') or 'once'
    cat = item.get('category') if item.get('category') in CD_CATS else _infer_cd_cat(item.get('title', ''), kind)
    start_year = item.get('start_year') if type(item.get('start_year')) is int else None
    created_at = float(item.get('created_at') or 0.0)
    anniv_num = None
    anniv_label = ''
    if kind == 'yearly_solar':
        m = int(item.get('month') or 1)
        d = int(item.get('day') or 1)
        cand = _solar_in_year(today.year, m, d)
        if cand < today:
            cand = _solar_in_year(today.year + 1, m, d)
        days = (cand - today).days
        target_iso = cand.isoformat()
        rule_lbl = f'每年公历 {m}月{d}日'
        lunar_s = _solar_lunar_str(cand)
        if start_year and cand.year > start_year:
            anniv_num = cand.year - start_year
            anniv_label = f'{anniv_num}{"周岁" if cat == "birthday" else "周年"}'
        wk = '星期' + WEEK_CN[cand.weekday()]
    elif kind == 'yearly_lunar':
        lm = int(item.get('lunar_month') or 1)
        ld = int(item.get('lunar_day') or 1)
        lp = bool(item.get('lunar_leap'))
        cand, occ_ly = _next_lunar_occ(today, lm, ld, lp)
        days = (cand - today).days
        target_iso = cand.isoformat()
        rule_lbl = f'每年农历{"闰" if lp else ""}{LUNAR_M_CN[lm]}{LUNAR_D_CN[ld]}'
        lunar_s = f'农历{"闰" if lp else ""}{LUNAR_M_CN[lm]}{LUNAR_D_CN[ld]}'
        if start_year and occ_ly > start_year:
            anniv_num = occ_ly - start_year
            anniv_label = f'{anniv_num}{"周岁" if cat == "birthday" else "周年"}'
        wk = '星期' + WEEK_CN[cand.weekday()]
    elif kind == 'countup':
        orig = dt.date.fromisoformat(item['date'])
        days = (today - orig).days
        target_iso = orig.isoformat()
        rule_lbl = f'起始日 {target_iso}'
        lunar_s = _solar_lunar_str(orig)
        yrs = today.year - orig.year - (today < _solar_in_year(today.year, orig.month, orig.day))
        if yrs >= 1:
            anniv_num = yrs
            anniv_label = f'满{yrs}年'
        wk = '星期' + WEEK_CN[orig.weekday()]
    else:
        tgt = dt.date.fromisoformat(item['date'])
        days = (tgt - today).days
        target_iso = tgt.isoformat()
        rule_lbl = '单次倒数'
        lunar_s = _solar_lunar_str(tgt)
        wk = '星期' + WEEK_CN[tgt.weekday()]
    span_hint, prog_pct, prog_lbl = _cd_span_and_progress(kind, days, today, target_iso, created_at)
    return {
        'id': item['id'],
        'title': item['title'],
        'kind': kind,
        'category': cat,
        'pinned': bool(item.get('pinned')),
        'who': item.get('who') or '',
        'date': item.get('date') or '',
        'month': int(item.get('month') or 0),
        'day': int(item.get('day') or 0),
        'lunar_month': int(item.get('lunar_month') or 0),
        'lunar_day': int(item.get('lunar_day') or 0),
        'lunar_leap': bool(item.get('lunar_leap')),
        'start_year': start_year,
        'created_at': created_at,
        'target_date': target_iso,
        'days': days,
        'weekday': wk,
        'lunar_str': lunar_s,
        'rule_label': rule_lbl,
        'anniv_num': anniv_num,
        'anniv_label': anniv_label,
        'span_hint': span_hint,
        'progress_pct': prog_pct,
        'progress_label': prog_lbl,
    }


def _cd_day_text(iso: str, weekday: str = '') -> str:
    try:
        d = dt.date.fromisoformat(iso)
    except (TypeError, ValueError):
        return str(iso or '')
    y = '' if d.year == dt.datetime.now(LOCAL_TZ).year else f'{d.year}年'
    return f'{y}{d.month}月{d.day}日{" " + weekday if weekday else ""}'


def _cd_find(items: list, kw: str) -> list:
    def bare(s):
        return re.sub(r"[\s的之那个「」“”'\"·,，。]|倒数日|倒计时|纪念日$", '', str(s or '')) or str(s or '')
    kw = ' '.join(str(kw or '').split())
    if not kw:
        return []
    k = bare(kw)
    return ([e for e in items if e['title'] == kw] or [e for e in items if bare(e['title']) == k]
            or [e for e in items if kw in e['title']] or [e for e in items if k in bare(e['title'])]
            or [e for e in items if len(bare(e['title'])) >= 2 and bare(e['title']) in k])


def _cd_sort_key(e: dict):
    active = (e['kind'] == 'countup' and e['days'] >= 0) or (e['kind'] != 'countup' and e['days'] >= 0)
    if e['pinned'] and active:
        return (0, 0 if e['kind'] != 'countup' else 1, e['days'] if e['kind'] != 'countup' else -e['days'], -e['created_at'])
    if e['kind'] != 'countup' and e['days'] >= 0:
        return (1, 0, e['days'], -e['created_at'])
    if e['kind'] == 'countup':
        return (2, 0 if e['days'] >= 0 else 1, -e['days'] if e['days'] >= 0 else abs(e['days']), -e['created_at'])
    return (3, 0, -e['days'], -e['created_at'])


class CountdownStore:
    def __init__(self, path=COUNTDOWN_PATH):
        self.path = Path(path)
        self.lock = threading.Lock()
        self.items = []
        self.version = 1
        self.open_ui_seq = 0
        self._open_ui_mono = 0.0
        self.close_ui_seq = 0
        self._close_ui_mono = 0.0
        self._summary_memo = {'key': None, 'val': None}
        self._path_sig = _reg_file_sig(self.path)
        self._load()

    def _sync_disk_locked(self):
        cur_sig = _reg_file_sig(self.path)
        if cur_sig != self._path_sig:
            self._path_sig = cur_sig
            self.items = []
            self._load()
            self.version += 1
            self._summary_memo = {'key': None, 'val': None}

    def sync_disk(self):
        with self.lock:
            self._sync_disk_locked()

    def _sanitize_stored(self, raw):
        if not isinstance(raw, dict):
            return None
        cid = raw.get('id')
        title = ' '.join(str(raw.get('title') or '').split())[:CD_TITLE_MAX]
        kind = raw.get('kind')
        if not (isinstance(cid, str) and re.fullmatch(r'[0-9a-f]{12}', cid) and title and kind in CD_KINDS):
            return None
        cat = raw.get('category') if raw.get('category') in CD_CATS else _infer_cd_cat(title, kind)
        sy = raw.get('start_year')
        sy = int(sy) if type(sy) is int and 1920 <= sy <= 2099 else None
        out = {
            'id': cid, 'title': title, 'kind': kind, 'category': cat,
            'pinned': bool(raw.get('pinned')),
            'who': str(raw.get('who') or '').strip()[:8],
            'date': '', 'month': 0, 'day': 0,
            'lunar_month': 0, 'lunar_day': 0, 'lunar_leap': False,
            'start_year': sy,
            'created_at': float(raw['created_at']) if (type(raw.get('created_at')) in (int, float) and math.isfinite(raw['created_at'])) else 0.0,
        }
        try:
            if kind in ('once', 'countup'):
                d = dt.date.fromisoformat(str(raw.get('date') or ''))
                if not (1920 <= d.year <= 2099):
                    return None
                out['date'] = d.isoformat()
            elif kind == 'yearly_solar':
                m, d = int(raw.get('month') or 0), int(raw.get('day') or 0)
                dt.date(2024, m, d)
                out['month'], out['day'] = m, d
            elif kind == 'yearly_lunar':
                lm, ld = int(raw.get('lunar_month') or 0), int(raw.get('lunar_day') or 0)
                if not (1 <= lm <= 12 and 1 <= ld <= 30):
                    return None
                out['lunar_month'], out['lunar_day'], out['lunar_leap'] = lm, ld, bool(raw.get('lunar_leap'))
        except Exception:
            return None
        return out

    def _load(self):
        with contextlib.suppress(OSError, ValueError, UnicodeDecodeError):
            raw = _stored_json(self.path, 256 * 1024, list)
            if isinstance(raw, list):
                seen = set()
                loaded = []
                pinned_seen = False
                for x in raw[:MAX_COUNTDOWNS]:
                    clean = self._sanitize_stored(x)
                    if clean and clean['id'] not in seen:
                        seen.add(clean['id'])
                        if clean['pinned']:
                            if pinned_seen:
                                clean['pinned'] = False
                            else:
                                pinned_seen = True
                        loaded.append(clean)
                self.items = loaded

    def trigger_open_ui(self):
        with self.lock:
            self.open_ui_seq += 1
            self._open_ui_mono = time.monotonic()
            return self.open_ui_seq

    def is_open_ui_fresh(self) -> bool:
        return self.open_ui_seq > 0 and (time.monotonic() - self._open_ui_mono) < 18.0

    def trigger_close_ui(self):
        with self.lock:
            self.close_ui_seq += 1
            self._close_ui_mono = time.monotonic()
            return self.close_ui_seq

    def is_close_ui_fresh(self) -> bool:
        return self.close_ui_seq > 0 and (time.monotonic() - self._close_ui_mono) < 18.0

    def upsert(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise ValueError('参数格式错误')
        cid = payload.get('id')
        is_edit = bool(cid)
        if is_edit and (not isinstance(cid, str) or not re.fullmatch(r'[0-9a-f]{12}', cid)):
            raise ValueError('条目 ID 无效')
        title = ' '.join(str(payload.get('title') or '').split())
        if not title:
            raise ValueError('请填写倒数日名称')
        if len(title) > CD_TITLE_MAX:
            raise ValueError(f'名称最多 {CD_TITLE_MAX} 个字')
        kind = str(payload.get('kind') or 'once').strip()
        if kind not in CD_KINDS:
            raise ValueError('不支持的日期类型')
        raw_cat = str(payload.get('category') or '').strip()
        cat = raw_cat if raw_cat in CD_CATS else _infer_cd_cat(title, kind)
        who = str(payload.get('who') or '').strip()[:8]
        sy_raw = payload.get('start_year')
        start_year = None
        if sy_raw not in (None, '', 0, '0', False):
            if isinstance(sy_raw, bool):
                raise ValueError('起始年份需在 1920 到 2099 之间')
            try:
                sy_val = int(sy_raw)
                if not (1920 <= sy_val <= 2099):
                    raise ValueError()
                start_year = sy_val
            except (TypeError, ValueError, OverflowError):
                raise ValueError('起始年份需在 1920 到 2099 之间') from None

        rec = {
            'id': cid or secrets.token_hex(6),
            'title': title, 'kind': kind, 'category': cat,
            'pinned': False, 'who': who,
            'date': '', 'month': 0, 'day': 0,
            'lunar_month': 0, 'lunar_day': 0, 'lunar_leap': False,
            'start_year': start_year if kind in ('yearly_solar', 'yearly_lunar') else None,
            'created_at': time.time(),
        }
        if kind in ('once', 'countup'):
            d_str = str(payload.get('date') or '').strip()
            try:
                d_obj = dt.date.fromisoformat(d_str)
            except ValueError:
                raise ValueError('请选择有效的公历日期（YYYY-MM-DD）') from None
            min_y = 1920 if kind == 'countup' else 1950
            if not (min_y <= d_obj.year <= 2099):
                raise ValueError(f'年份需在 {min_y} 到 2099 之间')
            rec['date'] = d_obj.isoformat()
        elif kind == 'yearly_solar':
            m_val, d_val = payload.get('month'), payload.get('day')
            if (m_val is None or d_val is None) and payload.get('date'):
                ds = str(payload.get('date')).strip()
                m_iso = re.fullmatch(r'(?:(\d{4})-)?(\d{1,2})-(\d{1,2})', ds)
                if m_iso:
                    m_val, d_val = int(m_iso.group(2)), int(m_iso.group(3))
            if isinstance(m_val, bool) or isinstance(d_val, bool):
                raise ValueError('请选择有效的公历月和日')
            try:
                m_i, d_i = int(m_val), int(d_val)
                dt.date(2024, m_i, d_i)
            except (TypeError, ValueError, OverflowError):
                raise ValueError('请选择有效的公历月和日') from None
            rec['month'], rec['day'] = m_i, d_i
        elif kind == 'yearly_lunar':
            if Solar is None or Lunar is None:
                raise ValueError('农历组件暂不可用')
            lm_raw, ld_raw = payload.get('lunar_month'), payload.get('lunar_day')
            if isinstance(lm_raw, bool) or isinstance(ld_raw, bool):
                raise ValueError('请选择有效的农历月和日')
            try:
                lm_i, ld_i = int(lm_raw), int(ld_raw)
            except (TypeError, ValueError, OverflowError):
                raise ValueError('请选择有效的农历月和日') from None
            if not (1 <= lm_i <= 12 and 1 <= ld_i <= 30):
                raise ValueError('农历月份需在 1-12、日期需在 1-30 之间')
            rec['lunar_month'] = lm_i
            rec['lunar_day'] = ld_i
            rec['lunar_leap'] = bool(payload.get('lunar_leap'))

        today = dt.datetime.now(LOCAL_TZ).date()
        with self.lock:
            self._sync_disk_locked()
            existing_idx = next((i for i, x in enumerate(self.items) if x['id'] == rec['id']), None)
            if is_edit and existing_idx is None:
                raise LookupError('要修改的倒数日不存在')
            same = ('title', 'kind', 'date', 'month', 'day', 'lunar_month', 'lunar_day', 'lunar_leap')
            twin = None if is_edit else next((x for x in self.items if all(x.get(k) == rec[k] for k in same)), None)
            if twin is not None:
                return dict(_enrich_cd(twin, today), existing=True)
            if existing_idx is None and len(self.items) >= MAX_COUNTDOWNS:
                raise OverflowError(f'倒数日最多保存 {MAX_COUNTDOWNS} 条，请先删除旧条目')
            if 'pinned' in payload and payload['pinned'] is not None:
                want_pin = bool(payload['pinned'])
            elif existing_idx is not None:
                want_pin = bool(self.items[existing_idx].get('pinned'))
            else:
                want_pin = False
            rec['pinned'] = want_pin
            if existing_idx is not None:
                rec['created_at'] = self.items[existing_idx].get('created_at') or rec['created_at']
            next_items = []
            for i, x in enumerate(self.items):
                if i == existing_idx:
                    next_items.append(rec)
                else:
                    nx = dict(x)
                    if want_pin and nx.get('pinned'):
                        nx['pinned'] = False
                    next_items.append(nx)
            if existing_idx is None:
                next_items.append(rec)
            _write_private_json(self.path, next_items)
            self._path_sig = _reg_file_sig(self.path)
            self.items = next_items
            self.version += 1
            return _enrich_cd(rec, today)

    def set_pin(self, cid: str, pinned=None) -> dict:
        if not isinstance(cid, str) or not re.fullmatch(r'[0-9a-f]{12}', cid):
            raise ValueError('条目 ID 无效')
        today = dt.datetime.now(LOCAL_TZ).date()
        with self.lock:
            self._sync_disk_locked()
            target = next((x for x in self.items if x['id'] == cid), None)
            if target is None:
                raise LookupError('这条倒数日不存在')
            want_pin = (not target.get('pinned')) if pinned is None else bool(pinned)
            next_items = []
            saved = None
            for x in self.items:
                nx = dict(x)
                if nx['id'] == cid:
                    nx['pinned'] = want_pin
                    saved = nx
                elif want_pin and nx.get('pinned'):
                    nx['pinned'] = False
                next_items.append(nx)
            _write_private_json(self.path, next_items)
            self._path_sig = _reg_file_sig(self.path)
            self.items = next_items
            self.version += 1
            return _enrich_cd(saved, today)

    def remove(self, cid: str) -> dict:
        if not isinstance(cid, str) or not re.fullmatch(r'[0-9a-f]{12}', cid):
            raise ValueError('条目 ID 无效')
        today = dt.datetime.now(LOCAL_TZ).date()
        with self.lock:
            self._sync_disk_locked()
            target = next((x for x in self.items if x['id'] == cid), None)
            if target is None:
                raise LookupError('这条倒数日已经不在了')
            next_items = [x for x in self.items if x['id'] != cid]
            _write_private_json(self.path, next_items)
            self._path_sig = _reg_file_sig(self.path)
            self.items = next_items
            self.version += 1
            return _enrich_cd(target, today)

    def clear_expired(self, today: dt.date = None) -> int:
        today = today or dt.datetime.now(LOCAL_TZ).date()
        today_iso = today.isoformat()
        with self.lock:
            self._sync_disk_locked()
            kept = [x for x in self.items if not (x.get('kind') == 'once' and str(x.get('date') or '') < today_iso)]
            removed_n = len(self.items) - len(kept)
            if removed_n > 0:
                _write_private_json(self.path, kept)
                self._path_sig = _reg_file_sig(self.path)
                self.items = kept
                self.version += 1
            return removed_n

    def list_enriched(self, today: dt.date = None) -> list:
        today = today or dt.datetime.now(LOCAL_TZ).date()
        with self.lock:
            self._sync_disk_locked()
            snap = [dict(x) for x in self.items]
        out = [_enrich_cd(x, today) for x in snap]
        out.sort(key=_cd_sort_key)
        return out

    def state_summary(self, today: dt.date = None) -> dict:
        today = today or dt.datetime.now(LOCAL_TZ).date()
        with self.lock:
            self._sync_disk_locked()
            key = (today.isoformat(), self.version)
            if self._summary_memo['key'] == key and self._summary_memo['val'] is not None:
                return self._summary_memo['val']
            snap = [dict(x) for x in self.items]
        enriched = [_enrich_cd(x, today) for x in snap]
        enriched.sort(key=_cd_sort_key)
        active = [e for e in enriched if e['kind'] == 'countup' or e['days'] >= 0]
        today_items = [e for e in active if e['kind'] != 'countup' and e['days'] == 0]
        top = active[0] if active else None
        nxt = active[1] if len(active) > 1 else None
        val = {
            'seq': self.version,
            'count': len(enriched),
            'active_count': len(active),
            'top': top,
            'next': nxt,
            'today_items': today_items,
        }
        with self.lock:
            if key == (today.isoformat(), self.version):
                self._summary_memo = {'key': key, 'val': val}
        return val

    def marks_for_dates(self, date_isos: list) -> dict:
        if not date_isos:
            return {}
        with self.lock:
            self._sync_disk_locked()
            if not self.items:
                return {}
            snap = [dict(x) for x in self.items]
        parsed_dates = []
        years = set()
        for iso in date_isos:
            try:
                d = dt.date.fromisoformat(iso)
                parsed_dates.append((iso, d))
                years.add(d.year)
            except ValueError:
                continue
        if not parsed_dates:
            return {}
        # Precompute lunar occurrence solar dates for candidate lunar years once per item (O(items) instead of O(42))
        lunar_by_iso = {}
        if Solar is not None:
            cand_lys = sorted({y + off for y in years for off in (-1, 0, 1)})
            for x in snap:
                if x['kind'] != 'yearly_lunar':
                    continue
                for ly in cand_lys:
                    if x.get('start_year') and ly < x['start_year']:
                        continue
                    occ = _lunar_occ_in_year(ly, x['lunar_month'], x['lunar_day'], x['lunar_leap'])
                    if occ is not None:
                        lunar_by_iso.setdefault(occ.isoformat(), []).append(x)
        marks = {}
        for iso, d in parsed_dates:
            hits = []
            for x in snap:
                k = x['kind']
                if k == 'once':
                    if x['date'] == iso:
                        hits.append(x)
                elif k == 'countup':
                    if x['date'] == iso:
                        hits.append(x)
                    else:
                        orig = dt.date.fromisoformat(x['date'])
                        if d > orig and d == _solar_in_year(d.year, orig.month, orig.day):
                            hits.append(x)
                elif k == 'yearly_solar':
                    if (not x.get('start_year') or d.year >= x['start_year']) and d == _solar_in_year(d.year, x['month'], x['day']):
                        hits.append(x)
            for lx in lunar_by_iso.get(iso, ()):
                if all(h['id'] != lx['id'] for h in hits):
                    hits.append(lx)
            if hits:
                hits.sort(key=lambda it: (0 if it.get('pinned') else 1, 0 if it.get('category') in ('birthday', 'exam') else 1))
                marks[iso] = [{'id': h['id'], 'title': h['title'], 'category': h['category'], 'kind': h['kind']} for h in hits[:3]]
        return marks


def make_app(inbox=None, countdowns=None):
    inbox = inbox or Inbox()
    if countdowns is None:
        cd_path = (inbox.path.parent / 'countdowns.json') if isinstance(getattr(inbox, 'path', None), Path) else COUNTDOWN_PATH
        countdowns = CountdownStore(cd_path)
    weather = Weather()
    clip_player = SpeakerClipPlayer()
    voice_recorder = ScreenVoiceRecorder()
    state_cache = {'at': 0.0, 'value': None}
    music_etag_box = {'etag': '', 'data': None}
    study_etag_box = {'etag': '', 'data': None}
    study_idle_memo = {'at': -1e9, 'dsig': None, 'data': None}
    lyrics_etag_box = {'etag': '', 'data': None}
    state_lock = asyncio.Lock()
    state_gen = 0

    def _etag_of(raw_bytes):
        return f'"{hashlib.blake2b(raw_bytes, digest_size=8).hexdigest()}"'

    def _json_etag_resp(request, payload, sem=None):
        body = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        etag = _etag_of(body if sem is None else json.dumps(sem, ensure_ascii=False, separators=(',', ':')).encode('utf-8'))
        if request.headers.get('If-None-Match') == etag:
            return web.Response(status=304, headers={'ETag': etag})
        return web.Response(body=body, content_type='application/json', charset='utf-8', headers={'ETag': etag})

    def _memo_resp(request, memo, key, build_fn, max_len=8):
        hit = memo.get(key)
        if hit is None:
            body = json.dumps(build_fn(), ensure_ascii=False, separators=(',', ':')).encode('utf-8')
            hit = (_etag_of(body), body)
            if len(memo) >= max_len:
                memo.clear()
            memo[key] = hit
        etag, body = hit
        if request.headers.get('If-None-Match') == etag:
            return web.Response(status=304, headers={'ETag': etag})
        return web.Response(body=body, content_type='application/json', charset='utf-8', headers={'ETag': etag})

    def _apply_common_headers(resp, origin):
        if getattr(resp, 'prepared', False):
            return resp
        if origin is not None:
            resp.headers['Access-Control-Allow-Origin'] = origin
            resp.headers['Vary'] = 'Origin'
            resp.headers['Access-Control-Allow-Methods'] = 'GET, POST, OPTIONS'
            resp.headers['Access-Control-Allow-Headers'] = 'Content-Type, If-None-Match'
            resp.headers['Access-Control-Expose-Headers'] = 'ETag'
            resp.headers['Access-Control-Max-Age'] = '600'
        resp.headers.setdefault('Cache-Control', 'no-store')
        resp.headers['X-Content-Type-Options'] = 'nosniff'
        return resp

    @web.middleware
    async def guard(request, handler):
        if request.remote not in ('127.0.0.1', '::1'):
            raise web.HTTPForbidden()
        if (request.headers.get('Host') or '').lower() not in ALLOWED_HOSTS:
            raise web.HTTPForbidden()
        origin = request.headers.get('Origin')
        if origin is not None and origin not in ALLOWED_ORIGINS:
            raise web.HTTPForbidden()
        if request.headers.get('Sec-Fetch-Site') == 'cross-site':
            if not (
                (origin is not None and origin in ALLOWED_ORIGINS)
                or (origin is None and request.method in ('GET', 'HEAD') and request.headers.get('Sec-Fetch-Dest') == 'iframe')
            ):
                raise web.HTTPForbidden()
        try:
            if request.method != 'OPTIONS' and request.method == 'POST':
                if request.path == '/api/home/messages/voice':
                    if request.content_type not in ('audio/wav', 'audio/x-wav', 'application/octet-stream', 'application/json'):
                        raise web.HTTPUnsupportedMediaType()
                elif request.content_type != 'application/json':
                    raise web.HTTPUnsupportedMediaType()
            resp = await handler(request)
        except web.HTTPException as exc:
            if exc.status != 403:
                _apply_common_headers(exc, origin)
            raise
        return _apply_common_headers(resp, origin)

    app = web.Application(client_max_size=2100 * 1024, middlewares=[guard])

    def internal(request):
        if request.headers.get('Origin') is not None or request.headers.get('X-TS-Internal') != '1':
            raise web.HTTPForbidden()

    async def body_of(request, max_bytes=16384):
        raw = await _read_bounded(request.content, max_bytes)
        if len(raw) > max_bytes:
            raise web.HTTPRequestEntityTooLarge(max_size=max_bytes, actual_size=len(raw))
        try:
            body = json.loads(
                raw.decode('utf-8'),
                parse_constant=lambda _c: (_ for _ in ()).throw(ValueError('non-finite constant')),
            ) if raw else None
        except (ValueError, UnicodeDecodeError):
            raise web.HTTPBadRequest()
        if not isinstance(body, dict):
            raise web.HTTPBadRequest()
        return body

    static_cache = {}

    def static_file(name, ctype, extra=None):
        async def handler(request):
            path = SHARE / name
            try:
                st = path.lstat()
                if not stat.S_ISREG(st.st_mode) or st.st_size > 1024 * 1024:
                    raise OSError()
                key = (st.st_ino, st.st_mtime_ns, st.st_size)
                cached = static_cache.get(name)
                if cached and cached[0] == key:
                    data, etag = cached[1], cached[2]
                else:
                    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
                    try:
                        fst = os.fstat(fd)
                        if not stat.S_ISREG(fst.st_mode) or fst.st_size > 1024 * 1024:
                            raise OSError()
                        chunks, rem = [], 1024 * 1024 + 1
                        while rem > 0:
                            b = os.read(fd, min(65536, rem))
                            if not b:
                                break
                            chunks.append(b)
                            rem -= len(b)
                        data = b''.join(chunks)
                        if len(data) > 1024 * 1024:
                            raise OSError()
                        key = (fst.st_ino, fst.st_mtime_ns, fst.st_size)
                        etag = f'"{fst.st_ino:x}-{fst.st_mtime_ns:x}-{fst.st_size:x}"'
                    finally:
                        os.close(fd)
                    static_cache[name] = (key, data, etag)
            except OSError:
                raise web.HTTPNotFound()
            headers = {'Cache-Control': 'no-cache', 'ETag': etag}
            for k, v in (extra or {}).items():
                headers[k] = v
            if request.headers.get('If-None-Match') == etag:
                return web.Response(status=304, headers=headers)
            return web.Response(body=data, content_type=ctype, charset='utf-8', headers=headers)
        return handler

    wx_photo_re = re.compile(r'[a-z]{3,8}-[a-z]{3,6}')

    async def get_wx_photo(request):
        name = request.match_info.get('name', '')
        if not wx_photo_re.fullmatch(name):
            raise web.HTTPNotFound()
        path = SHARE / 'wx' / f'{name}.webp'
        try:
            st = path.lstat()
            if not stat.S_ISREG(st.st_mode) or st.st_size > 2 * 1024 * 1024:
                raise OSError()
        except OSError:
            raise web.HTTPNotFound()
        etag = f'"wx-{st.st_mtime_ns:x}-{st.st_size:x}"'
        headers = {'ETag': etag, 'Cache-Control': 'public, max-age=604800', 'X-Content-Type-Options': 'nosniff'}
        if etag_matches(request.headers.get('If-None-Match'), etag):
            return web.Response(status=304, headers=headers)
        try:
            data = await asyncio.get_running_loop().run_in_executor(_IO_POOL, path.read_bytes)
        except OSError:
            raise web.HTTPNotFound()
        return web.Response(body=data, content_type='image/webp', headers=headers)

    csp = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; media-src 'self'; "
           "img-src 'self' data: http://127.0.0.1:8091 http://localhost:8091 https://*.gtimg.cn http://*.gtimg.cn https://gtimg.cn https://*.qq.com http://*.qq.com https://qq.com https://*.qlogo.cn http://*.qlogo.cn https://*.qpic.cn http://*.qpic.cn https://*.126.net http://*.126.net https://*.163.com http://*.163.com; connect-src 'self' http://127.0.0.1:8091 http://localhost:8091; "
           "frame-ancestors 'self' http://127.0.0.1:8090 http://localhost:8090")

    state_etag_memo = {'sem_key': None, 'etag': ''}
    inbox_state_memo = {'ver': -1, 'msgs': None}
    weather_memo = {}
    weather_detail_memo = {}
    cal_memo = {}
    inbox_memo = {}
    msgs_memo = {}
    photo_sum_memo = {'sig': None, 'val': {'count': 0, 'rev': 1, 'fit_mode': 'collage', 'interval': 15, 'active_album': ''}}
    # The sequence starts at the clock: when it began at 0 after a restart of this service, the pages on the
    # screen (which remember the last number they obeyed) ignored the next commands.
    photo_cmd_box = {'seq': int(time.time()), 'action': '', 'album': '', 'at': float('-inf')}

    def etag_matches(inm: str | None, etag: str) -> bool:
        if not inm or not etag:
            return False
        norm = etag[2:] if etag.startswith('W/') else etag
        for part in inm.split(','):
            tok = part.strip()
            if tok == '*':
                return True
            if tok.startswith('W/'):
                tok = tok[2:]
            if tok == norm:
                return True
        return False

    def _plg_on(pid: str) -> bool:
        if _ts_plugins is None:
            return True
        return _ts_plugins.is_plugin_enabled(pid)

    def _plg_off_resp(msg: str):
        return web.json_response({'ok': False, 'error': msg}, status=503, headers={'Cache-Control': 'no-store'})

    async def _io(fn, *args, **kwargs):
        return await asyncio.get_running_loop().run_in_executor(_IO_POOL, functools.partial(fn, *args, **kwargs))

    async def _photo_io(fn):
        return await asyncio.get_running_loop().run_in_executor(_PHOTO_POOL, fn)

    async def _photo_bg_io(fn):
        return await asyncio.get_running_loop().run_in_executor(_PHOTO_BG_POOL, fn)

    async def _photos_summary_fast_async():
        if _ts_photos is None:
            return dict(photo_sum_memo['val'])
        idx_p = _ts_photos.photos_root(STATE) / 'index.json'
        try:
            st_idx = idx_p.stat()
            sig = (st_idx.st_ino, st_idx.st_mtime_ns, st_idx.st_size)
        except OSError:
            sig = None
        if sig == photo_sum_memo['sig'] and photo_sum_memo['val'] is not None:
            return dict(photo_sum_memo['val'])
        val = await _io(lambda: _ts_photos.state_summary(STATE))
        photo_sum_memo['sig'] = sig
        photo_sum_memo['val'] = val
        return dict(val)

    VALID_AMBIENTS = frozenset({
        'rain', 'waves', 'forest', 'stream', 'night', 'sleep_piano',
        'fireplace', 'library', 'singing_bowl',
        'white_noise', 'pink_noise', 'brown_noise',
        'deep_study', 'cozy_read', 'deep_sleep',
    })
    ambient_owner = {'focus': False, 'timer': False}
    ambient_seen = [False]
    manual_amb_guard = [False]
    owned_amb_seq = [None]
    amb_op_gen = [0]
    play_op_gen = [0]
    focus_amb_handle = [None]
    focus_amb_retries = [0]
    focus_phase = [None]
    home_audio_ducked = [False]
    home_duck_hold = [0]
    timer_duck_count = [0]
    timer_say_sent = [False]
    voice_reply_lock = asyncio.Lock()
    app_loop = [None]
    bg_tasks = set()

    def _spawn_bg(coro):
        try:
            t = asyncio.create_task(coro)
        except RuntimeError:
            coro.close()
            return None
        bg_tasks.add(t)
        t.add_done_callback(bg_tasks.discard)
        return t

    def _note_owned_amb(data):
        amb_d = data.get('ambient') if isinstance(data, dict) else None
        owned_amb_seq[0] = amb_d.get('seq') if (isinstance(amb_d, dict) and type(amb_d.get('seq')) is int) else None
        if isinstance(amb_d, dict):
            ambient_seen[0] = True

    duck_gen = [0]

    async def _duck_home_audio(seconds: float = 24.0):
        duck_gen[0] += 1
        sess = app.get(SESSION)
        if sess is not None and not sess.closed:
            st_code, _ = await _post_json(sess, f'{MUSIC}/control', {'action': 'duck', 'seconds': seconds, 'source': 'home'}, 1.5)
            if st_code == 200:
                home_audio_ducked[0] = True

    async def _unduck_home_audio_if_idle():
        if not home_audio_ducked[0]:
            return
        if home_duck_hold[0] > 0 or clip_player.is_playing or voice_recorder.is_recording:
            return
        g = duck_gen[0]
        sess = app.get(SESSION)
        if sess is None or sess.closed:
            home_audio_ducked[0] = False
            return
        st_code = 0
        with contextlib.suppress(Exception):
            st_code, _ = await _post_json(sess, f'{MUSIC}/control', {'action': 'unduck', 'source': 'home'}, 1.5)
        if st_code == 200 and duck_gen[0] == g and home_duck_hold[0] <= 0 and not clip_player.is_playing and not voice_recorder.is_recording:
            home_audio_ducked[0] = False

    async def _unduck_timer_study_if_idle():
        if timer_duck_count[0] > 0:
            return
        sess = app.get(SESSION)
        if sess is not None and not sess.closed:
            with contextlib.suppress(Exception):
                await _post_json(sess, f'{MUSIC}/control', {'action': 'unduck', 'source': 'study'}, 1.5)

    async def _cancel_timer_voice_say():
        if not timer_say_sent[0]:
            return
        timer_say_sent[0] = False
        sess = app.get(SESSION)
        if sess is not None and not sess.closed:
            with contextlib.suppress(Exception):
                await _post_json(sess, f'{CLIENT_API}/api/voice/say', {'cancel_tag': 'timer_alarm'}, 1.5, {'X-TS-Internal': '1'})

    def _schedule_unduck_check():
        lp = app_loop[0]
        if lp is not None and not lp.is_closed():
            with contextlib.suppress(RuntimeError):
                lp.call_soon_threadsafe(lambda: _spawn_bg(_unduck_home_audio_if_idle()))

    def _clear_all_amb_owners():
        amb_op_gen[0] += 1
        ambient_seen[0] = False
        owned_amb_seq[0] = None
        ambient_owner['focus'] = False
        ambient_owner['timer'] = False
        _cancel_focus_amb()

    def _forget_state():
        nonlocal state_gen
        state_gen += 1
        state_cache['value'] = None
        music_etag_box['etag'] = ''
        study_etag_box['etag'] = ''
        study_idle_memo.update(at=-1e9, dsig=None, data=None)
        state_etag_memo['sem_key'] = None

    def _cancel_focus_amb():
        focus_amb_retries[0] = 0
        if focus_amb_handle[0] is not None:
            focus_amb_handle[0].cancel()
            focus_amb_handle[0] = None

    async def _stop_owned_ambient(kind: str) -> bool:
        was = ambient_owner.get(kind, False)
        ambient_owner[kind] = False
        if kind == 'focus':
            _cancel_focus_amb()
        sent_off = False
        if not any(ambient_owner.values()):
            amb_op_gen[0] += 1
            my_amb_gen = amb_op_gen[0]
            exp_seq = owned_amb_seq[0]
            owned_amb_seq[0] = None
            ambient_seen[0] = False
            if was:
                sess = app.get(SESSION)
                if sess is not None and not sess.closed:
                    should_stop = True
                    if exp_seq is not None:
                        cur_st = await _get_json(sess, f'{MUSIC}/status?lite=1', 1.2)
                        if isinstance(cur_st, dict):
                            cur_amb = cur_st.get('ambient')
                            if not isinstance(cur_amb, dict) or (type(cur_amb.get('seq')) is int and cur_amb['seq'] != exp_seq):
                                should_stop = False
                    if amb_op_gen[0] != my_amb_gen or any(ambient_owner.values()) or owned_amb_seq[0] is not None:
                        should_stop = False
                    if should_stop:
                        await _post_json(sess, f'{MUSIC}/ambient', {'preset': 'off'}, 3.0)
                        sent_off = True
                    _forget_state()
        return sent_off

    async def _ensure_ambient_off(sess):
        manual_amb_guard[0] = False
        _clear_all_amb_owners()
        if sess is not None and not sess.closed:
            cur_st = await _get_json(sess, f'{MUSIC}/status?lite=1', 1.2)
            if isinstance(cur_st, dict) and cur_st.get('ambient'):
                await _post_json(sess, f'{MUSIC}/ambient', {'preset': 'off'}, 3.0)
                _forget_state()

    def _arm_focus_amb_check(delay_sec: float):
        if focus_amb_handle[0] is not None:
            focus_amb_handle[0].cancel()
            focus_amb_handle[0] = None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _check():
            if not ambient_owner['focus']:
                return
            sess = app.get(SESSION)
            if sess is not None and not sess.closed:
                st = await _get_json(sess, f'{STUDY}/api/study', 1.5)
                if st is None:
                    focus_amb_retries[0] += 1
                    if focus_amb_retries[0] <= 6:
                        _arm_focus_amb_check(5.0)
                        return
                else:
                    focus_amb_retries[0] = 0
                    foc = st.get('focus') if isinstance(st.get('focus'), dict) else {}
                    if foc.get('phase') == 'focus':
                        rem = max(2.0, float(foc.get('remaining') or 2.0) + 1.0)
                        _arm_focus_amb_check(rem)
                        return
            await _stop_owned_ambient('focus')

        focus_amb_handle[0] = loop.call_later(max(1.0, delay_sec), lambda: _spawn_bg(_check()))

    alarm_cancel_ev = asyncio.Event()

    def _alarm_stale(alarm_seq) -> bool:
        return desk_timer.phase != 'done' or (alarm_seq is not None and desk_timer.seq != alarm_seq)

    def _poke_home_display(by='timer'):
        if send_preview is None or inbox.path != Path('/var/lib/thinksmart-home/messages.json'):
            return
        if CALL_FLAG.exists() or MIRROR_FLAG.exists():
            return
        with contextlib.suppress(OSError):
            send_preview({'wake': True, 'by': by})

    async def _on_timer_alarm(label, total_sec, alarm_seq=None):
        if _alarm_stale(alarm_seq):
            return
        alarm_cancel_ev.clear()
        await _stop_owned_ambient('timer')
        if alarm_cancel_ev.is_set() or _alarm_stale(alarm_seq) or _media_busy():
            return
        _poke_home_display()
        sess = app.get(SESSION)
        ducked = False
        if sess is not None and not sess.closed:
            m_st = await _get_json(sess, f'{MUSIC}/status?lite=1', 1.2)
            if alarm_cancel_ev.is_set() or _alarm_stale(alarm_seq):
                return
            if isinstance(m_st, dict) and (m_st.get('playing') or m_st.get('ambient')):
                st_code, _ = await _post_json(sess, f'{MUSIC}/control', {'action': 'duck', 'source': 'study'}, 1.5)
                ducked = st_code == 200
        if alarm_cancel_ev.is_set() or _alarm_stale(alarm_seq):
            if ducked:
                await _unduck_timer_study_if_idle()
            return
        if ducked:
            timer_duck_count[0] += 1
        handed_to_voice = False
        try:
            try:
                clip_player.play_timer_chime(on_done=_schedule_unduck_check)
            except TypeError:
                clip_player.play_timer_chime()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(alarm_cancel_ev.wait(), 1.15)
            if alarm_cancel_ev.is_set() or _alarm_stale(alarm_seq):
                clip_player.stop()
                return
            if sess is not None and not sess.closed:
                mins = max(1, round(total_sec / 60))
                txt = f'{label}倒计时时间到啦' if label else f'{mins}分钟倒计时时间到啦'
                say_body = {'text': txt[:60], 'tag': 'timer_alarm'}
                if ducked:
                    say_body['from_duck'] = True
                timer_say_sent[0] = True
                st_code, _ = await _post_json(sess, f'{CLIENT_API}/api/voice/say', say_body, 3.0, {'X-TS-Internal': '1'})
                if st_code != 200:
                    timer_say_sent[0] = False
                else:
                    handed_to_voice = ducked
                    if alarm_cancel_ev.is_set() or _alarm_stale(alarm_seq):
                        timer_say_sent[0] = False
                        await _post_json(sess, f'{CLIENT_API}/api/voice/say', {'cancel_tag': 'timer_alarm'}, 1.5, {'X-TS-Internal': '1'})
        finally:
            if ducked:
                timer_duck_count[0] = max(0, timer_duck_count[0] - 1)
                if not handed_to_voice:
                    await _unduck_timer_study_if_idle()

    desk_timer = DeskTimer(_forget_state, _on_timer_alarm, timer_path=(inbox.path.parent / 'timer.json'))
    app[DESK_TIMER] = desk_timer

    usb_cam_cache = {'at': -1e9, 'tag': ''}
    alarms_etag_box = {'etag': None, 'data': None}
    alarms_memo = {'at': -1e9, 'items': []}

    def _tutor_wake_token() -> str:
        sig_ns = 0
        with contextlib.suppress(OSError):
            sig_p = Path(os.environ.get('TUTOR_OPEN_SIGNAL', '/run/user/1000/thinksmart-tutor-open.json'))
            sig_ns = int(sig_p.stat().st_mtime_ns)
        v4l_env = os.environ.get('HOME_V4L2_DIR')
        now_m = time.monotonic()
        if v4l_env or (now_m - usb_cam_cache['at'] >= 3.0):
            v4l_dir = Path(v4l_env or '/sys/class/video4linux')
            cams = []
            with contextlib.suppress(OSError):
                for entry in v4l_dir.iterdir():
                    if entry.name.startswith('video') and '.usb/' in os.path.realpath(entry):
                        cams.append(entry.name)
            usb_tag = ','.join(sorted(cams))
            if not v4l_env:
                usb_cam_cache['at'] = now_m
                usb_cam_cache['tag'] = usb_tag
        else:
            usb_tag = usb_cam_cache['tag']
        return f'{sig_ns}:{usb_tag}'

    def _study_disk_sig():
        base = Path(os.environ.get('STUDY_STATE_DIR', '/var/lib/thinksmart-study'))
        out = []
        for fn in ('config.json', 'focus.json'):
            try:
                st_f = (base / fn).stat()
                out.append((int(st_f.st_mtime_ns), int(st_f.st_size)))
            except OSError:
                out.append((0, 0))
        return tuple(out)

    async def get_state(request):
        session = request.app[SESSION]
        fresh_ok = True
        async with state_lock:
            if state_cache['value'] is not None and time.monotonic() - state_cache['at'] < 0.8:
                value = state_cache['value']
            else:
                g = state_gen
                local_study_box = dict(study_etag_box)
                use_idle_cache = (STUDY == 'http://127.0.0.1:8093') or bool(os.environ.get('STUDY_STATE_DIR'))
                now_m = time.monotonic()
                cur_dsig = _study_disk_sig() if use_idle_cache else None
                prev_st = study_idle_memo['data']
                local_music_box = dict(music_etag_box)
                if (
                    use_idle_cache
                    and (
                        (prev_st is None and cur_dsig == ((0, 0), (0, 0)))
                        or (isinstance(prev_st, dict) and not prev_st.get('enabled')
                            and not ((prev_st.get('focus') or {}).get('phase')))
                    )
                    and cur_dsig == study_idle_memo['dsig']
                    and (now_m - study_idle_memo['at']) < 15.0
                ):
                    music = await _get_json(session, f'{MUSIC}/status?lite=1', 1.5, etag_box=local_music_box)
                    study = prev_st
                else:
                    music, study = await asyncio.gather(
                        _get_json(session, f'{MUSIC}/status?lite=1', 1.5, etag_box=local_music_box),
                        _get_json(session, f'{STUDY}/api/study', 1.5, etag_box=local_study_box),
                    )
                    if state_gen == g and use_idle_cache:
                        # No study service on some builds. Cache absence briefly as unavailable,
                        # never as a successful response, and invalidate it on state changes.
                        study_idle_memo.update(at=time.monotonic(), dsig=cur_dsig,
                                               data=study if isinstance(study, dict) else None)
                today = (study or {}).get('today') if isinstance((study or {}).get('today'), dict) else {}
                value = {'now': int(time.time()),
                         'music': _music_public(music),
                         'study': {'enabled': bool((study or {}).get('enabled')), 'available': study is not None,
                                   'focus': (study or {}).get('focus') if isinstance((study or {}).get('focus'), dict) else {'phase': None},
                                   'today_focus': today.get('focus') if isinstance(today.get('focus'), dict) else None}}
                if state_gen == g:
                    music_etag_box.update(local_music_box)
                    study_etag_box.update(local_study_box)
                    state_cache.update(at=time.monotonic(), value=value)
                else:
                    fresh_ok = False
        if fresh_ok:
            if value['study']['available']:
                focus_phase[0] = (value['study']['focus'] or {}).get('phase')
                if ambient_owner['focus'] and focus_phase[0] != 'focus':
                    _spawn_bg(_stop_owned_ambient('focus'))
            if ambient_owner['timer'] and desk_timer.phase not in ('running', 'paused'):
                _spawn_bg(_stop_owned_ambient('timer'))
            m_pub = value.get('music')
            if m_pub is not None:
                amb_now = m_pub.get('ambient')
                if amb_now:
                    if owned_amb_seq[0] is not None and type(amb_now.get('seq')) is int and amb_now['seq'] != owned_amb_seq[0]:
                        _clear_all_amb_owners()
                        if desk_timer.phase not in ('running', 'paused') and focus_phase[0] != 'focus':
                            manual_amb_guard[0] = True
                    else:
                        ambient_seen[0] = True
                        if not any(ambient_owner.values()) and desk_timer.phase not in ('running', 'paused') and focus_phase[0] != 'focus':
                            manual_amb_guard[0] = True
                elif m_pub.get('playing') or ambient_seen[0]:
                    manual_amb_guard[0] = False
                    _clear_all_amb_owners()
        inbox.sync_disk()
        ver = inbox.version
        if inbox_state_memo['ver'] == ver and inbox_state_memo['msgs'] is not None:
            msgs = inbox_state_memo['msgs']
        else:
            rec_msgs = inbox.recent(3)
            unr_msgs = inbox.unread()
            if unr_msgs:
                unr_ids = {u['id'] for u in unr_msgs}
                if not any(m['id'] in unr_ids for m in rec_msgs):
                    rec_msgs.append(unr_msgs[-1])
            msgs = {'recent': rec_msgs, 'unread': len(unr_msgs)}
            inbox_state_memo.update(ver=ver, msgs=msgs)
        tmr = desk_timer.public()
        amb_owned = bool(any(ambient_owner.values()))
        today_cd = dt.datetime.now(LOCAL_TZ).date()
        cds_sum = countdowns.state_summary(today_cd)
        cd_oseq = countdowns.open_ui_seq
        cd_cseq = countdowns.close_ui_seq
        cd_ofresh = countdowns.is_open_ui_fresh()
        cd_cfresh = countdowns.is_close_ui_fresh()
        tw = _tutor_wake_token()
        want_client_alarms = (inbox.path == Path('/var/lib/thinksmart-home/messages.json')) or bool(os.environ.get('HOME_CLIENT_URL'))
        if want_client_alarms and (time.monotonic() - alarms_memo['at'] >= 4.0):
            al_raw = await _get_json(session, f'{CLIENT_API}/api/alarms', 1.0, etag_box=alarms_etag_box)
            alarms_memo['at'] = time.monotonic()
            if isinstance(al_raw, dict) and isinstance(al_raw.get('items'), list):
                alarms_memo['items'] = [
                    {k: x[k] for k in ('id', 'kind', 'type', 'label', 'at', 'when', 'in', 'repeat')
                     if isinstance(x, dict) and x.get(k) not in (None, '')}
                    for x in al_raw['items'][:4] if isinstance(x, dict)
                ]
        al_items = list(alarms_memo['items']) if want_client_alarms else []
        al_sig = tuple((x.get('id'), x.get('at'), x.get('label'), x.get('repeat')) for x in al_items)
        w_cfg = load_config()
        w_city = w_cfg['city']
        pflags = _ts_plugins.effective_flags() if _ts_plugins is not None else {}
        pflags_sig = tuple(sorted(pflags.items()))
        h_theme = w_cfg['home_theme']
        theme_sig = (
            str(h_theme.get('active') or 'classic'),
            tuple(h_theme.get('dock_order') or ()),
            str(h_theme.get('backdrop') or ''),
            tuple(h_theme.get('dock_hidden') or ()),
        )
        ph_on = _plg_on('photos')
        ph_sum = await _photos_summary_fast_async() if ph_on else {'count': 0, 'rev': 0, 'fit_mode': 'collage', 'interval': 15, 'active_album': ''}
        ph_cmd_fresh = bool(ph_on and photo_cmd_box['seq'] > 0 and (time.monotonic() - photo_cmd_box['at']) < 12.0)
        ph_out = {
            **ph_sum,
            'enabled': ph_on,
            'cmd_seq': photo_cmd_box['seq'] if ph_on else 0,
            'cmd_action': photo_cmd_box['action'] if ph_cmd_fresh else '',
            'cmd_album': photo_cmd_box['album'] if ph_cmd_fresh else '',
            'cmd_fresh': ph_cmd_fresh,
        }
        ph_sig = (ph_on, ph_sum['count'], ph_sum['rev'], ph_sum['fit_mode'], ph_sum['interval'], ph_sum['active_album'], ph_out['cmd_seq'], ph_cmd_fresh)
        sem_key = (value['music'], value['study'], tmr, ver, amb_owned, today_cd.isoformat(), countdowns.version, cd_oseq, cd_ofresh, cd_cseq, cd_cfresh, tw, al_sig, w_city, pflags_sig, theme_sig, ph_sig)
        if state_etag_memo['sem_key'] == sem_key and state_etag_memo.get('sem_bytes'):
            etag = state_etag_memo['etag']
            sem_bytes = state_etag_memo['sem_bytes']
        else:
            sem_bytes = json.dumps({'music': value['music'], 'study': value['study'], 'timer': tmr, 'messages': msgs,
                                    'ambient_owned': amb_owned, 'countdowns': dict(cds_sum, open_seq=cd_oseq, open_fresh=cd_ofresh, close_seq=cd_cseq, close_fresh=cd_cfresh),
                                    'tutor_wake': tw, 'alarms': al_items, 'weather_city': w_city,
                                    'plugins': pflags, 'home_theme': h_theme, 'photos': ph_out},
                                   ensure_ascii=False, separators=(',', ':')).encode('utf-8')
            etag = _etag_of(sem_bytes)
            state_etag_memo.update(sem_key=sem_key, etag=etag, sem_bytes=sem_bytes)
        if etag_matches(request.headers.get('If-None-Match'), etag):
            return web.Response(status=304, headers={'ETag': etag})
        body = f'{{"now":{value["now"]},'.encode('ascii') + sem_bytes[1:]
        return web.Response(body=body, content_type='application/json', charset='utf-8', headers={'ETag': etag})

    # 2026-11-25 Claude：设置页改天气城市。城市要在和风里查得到才存；存的还是 STATE/config.json（管理后台改的也是它）。
    cfg_lock = asyncio.Lock()

    async def get_home_config(request):
        cfg = load_config()
        return web.json_response({'ok': True, 'city': cfg['city'], 'extra_cities': cfg['extra_cities']})

    async def get_cities_search(request):
        q = (request.query.get('q') or '').strip()[:30]
        if not q:
            return web.json_response({'ok': True, 'items': []}, headers={'Cache-Control': 'no-store'})
        items = await weather.search_cities(request.app[SESSION], q)
        return web.json_response({'ok': True, 'items': items}, headers={'Cache-Control': 'no-store'})

    async def post_home_config(request):
        body = await body_of(request)
        bad = set(body) - {'city', 'extra_cities'}
        if bad or not body:
            return web.json_response({'ok': False, 'error': '没有要保存的内容'}, status=400)
        async with cfg_lock:
            cur = load_config()
            city, extras = cur['city'], list(cur['extra_cities'])
            if 'city' in body:
                if not isinstance(body['city'], str) or not 0 < len(body['city'].strip()) <= 20:
                    return web.json_response({'ok': False, 'error': '城市名不对'}, status=400)
                new = body['city'].strip()
                if new != city and 'extra_cities' not in body and extras:
                    extras = [city] + [c for c in extras if c != new]   # 换主城市：原来的主城市排到常看城市最前面
                city = new
            if 'extra_cities' in body:
                raw = body['extra_cities']
                if not isinstance(raw, list) or any(not isinstance(c, str) or not 0 < len(c.strip()) <= 20 for c in raw):
                    return web.json_response({'ok': False, 'error': '常看城市格式不对'}, status=400)
                extras = [c.strip() for c in raw]
            extras = [c for k, c in enumerate(extras) if c != city and c not in extras[:k]][:8]
            fresh = [c for c in [city] + extras if c != cur['city'] and c not in cur['extra_cities']]
            if fresh:
                host, key = weather_credentials()
                if not host or not key:
                    return web.json_response({'ok': False, 'error': '还没配置天气接口，先在管理后台填写'}, status=400)
                for c in fresh:
                    try:
                        await weather._ensure_loc(request.app[SESSION], host, key, c)
                    except RuntimeError:
                        return web.json_response({'ok': False, 'error': f'没找到「{c}」这个城市'}, status=400)
                    except Exception:
                        return web.json_response({'ok': False, 'error': '现在连不上天气服务，稍后再改'}, status=503)
            if city != cur['city'] or extras != cur['extra_cities']:
                def _save():
                    with _state_file_lock(CONFIG_PATH):
                        data = {}
                        with contextlib.suppress(OSError, ValueError, UnicodeDecodeError):
                            raw = json.loads(_read_regular_bytes(CONFIG_PATH, 65536, private=True).decode('utf-8'))
                            if isinstance(raw, dict):
                                data = raw
                        data.update(city=city, extra_cities=extras)
                        _write_private_json(CONFIG_PATH, data)
                await asyncio.get_running_loop().run_in_executor(None, _save)
                weather_memo.clear()
                weather_detail_memo.clear()
                _forget_state()
                if inbox.path == Path('/var/lib/thinksmart-home/messages.json'):
                    async def _warm_cfg_cities(sess, c_main, c_extras):
                        with contextlib.suppress(Exception):
                            await weather.get_detail_with_seq(sess, force=True, city=c_main)
                        for ec in c_extras[:2]:
                            await asyncio.sleep(0.8)
                            with contextlib.suppress(Exception):
                                await weather.get_detail_with_seq(sess, city=ec)
                    _spawn_bg(_warm_cfg_cities(request.app[SESSION], city, list(extras)))
            return web.json_response({'ok': True, 'city': city, 'extra_cities': extras})

    async def get_weather(request):
        w, w_key = await weather.get_with_seq(request.app[SESSION], force=(request.query.get('force') == '1'))
        cities_tup = tuple(weather_cities())
        slot = weather.detail_map.get(load_config()['city'])
        now_ts = time.time()
        alert = _alert_brief(slot.get('data') if isinstance(slot, dict) else None, now_ts)
        vsig, view = _weather_now_view(w, now_ts) if isinstance(w, dict) and w.get('ok') else ((), {})
        return _memo_resp(
            request,
            weather_memo,
            (w_key, cities_tup, tuple(alert.values()) if alert else None, vsig),
            lambda: {**w, 'cities': list(cities_tup), 'alert': alert, **view} if (isinstance(w, dict) and w.get('ok')) else w,
            4,
        )

    async def get_weather_detail(request):
        raw_city = (request.query.get('city') or '').strip()
        allowed = weather_cities()
        if raw_city and raw_city not in allowed and allowed:
            loc_name = str((weather.loc or {}).get('name') or '').strip()
            if loc_name and raw_city == loc_name:
                raw_city = allowed[0]
        if raw_city and raw_city not in allowed:
            raise web.HTTPBadRequest()
        target = raw_city or allowed[0]
        cities_tup = tuple(allowed)
        w, w_seq = await weather.get_detail_with_seq(request.app[SESSION], force=(request.query.get('force') == '1'), city=target)
        vsig, view = _weather_now_view(w, time.time()) if isinstance(w, dict) and w.get('ok') else ((), {})
        return _memo_resp(
            request,
            weather_detail_memo,
            (target, w_seq, cities_tup, vsig),
            lambda: {**w, 'cities': list(cities_tup), **view} if (isinstance(w, dict) and w.get('ok')) else w,
            12,
        )

    async def get_calendar(request):
        ym = request.query.get('ym') or dt.datetime.now(LOCAL_TZ).strftime('%Y-%m')
        m = re.fullmatch(r'(\d{4})-(\d{2})', ym)
        if not m or not 1 <= int(m.group(2)) <= 12 or not 1950 <= int(m.group(1)) <= 2099:
            raise web.HTTPBadRequest()
        y, mo = int(m.group(1)), int(m.group(2))
        today_iso = dt.datetime.now(LOCAL_TZ).date().isoformat()
        await asyncio.get_running_loop().run_in_executor(_IO_POOL, _holidays_extra)
        with _CAL_LOCK:
            hol_stamp = _HOLIDAYS_EXTRA_CACHE.get('stamp')
            grid = _MONTH_CACHE.get((y, mo, today_iso))
            today = _TODAY_CACHE.get(today_iso)
        if grid is None or today is None:
            grid, today = await asyncio.get_running_loop().run_in_executor(_IO_POOL, lambda: (month_grid(y, mo), today_info()))
            with _CAL_LOCK:
                hol_stamp = _HOLIDAYS_EXTRA_CACHE.get('stamp')
        countdowns.sync_disk()
        cd_ver = countdowns.version
        def _build_cal():
            marks = countdowns.marks_for_dates([c['date'] for c in grid['days']])
            if not marks:
                return {'month': grid, 'today': today}
            days_out = [dict(c, cd=marks[c['date']]) if c['date'] in marks else c for c in grid['days']]
            return {'month': {'year': grid['year'], 'month': grid['month'], 'days': days_out}, 'today': today}
        return _memo_resp(request, cal_memo, (y, mo, today_iso, cd_ver, hol_stamp), _build_cal, 12)

    async def get_music_lyrics(request):
        data = await _get_json(request.app[SESSION], f'{MUSIC}/lyrics', 2.0, max_bytes=262144, etag_box=lyrics_etag_box)
        if not isinstance(data, dict):
            return web.json_response({'ok': False, 'seq': 0, 'lyrics': []})
        raw_lrc = data.get('lyrics') if isinstance(data.get('lyrics'), list) else []
        clean_lrc = []
        for row in raw_lrc[:300]:
            if isinstance(row, dict) and type(row.get('time')) in (int, float) and isinstance(row.get('text'), str):
                txt = row['text'].strip()[:160]
                if txt:
                    clean_lrc.append([round(float(row['time']), 2), txt])
        payload = {'ok': True, 'seq': int(data.get('seq') or 0), 'mid': str(data.get('mid') or '')[:64], 'lyrics': clean_lrc}
        return _json_etag_resp(request, payload, sem=(payload['seq'], payload['mid'], len(clean_lrc)))

    async def post_music(request):
        body = await body_of(request)
        action = body.get('action')
        session = request.app[SESSION]
        if action == 'seek':
            raw_sec = body.get('sec')
            if isinstance(raw_sec, bool) or not isinstance(raw_sec, (int, float)):
                raise web.HTTPBadRequest()
            sec_f = float(raw_sec)
            if not math.isfinite(sec_f) or sec_f < 0:
                raise web.HTTPBadRequest()
            status, data = await _post_json(session, f'{MUSIC}/seek', {'sec': round(min(sec_f, 86400.0), 2)}, 6.0)
            _forget_state()
            ok = status == 200 and bool(data and data.get('ok'))
            return web.json_response(
                {'ok': ok, 'elapsed': data.get('elapsed') if isinstance(data, dict) else None},
                status=200 if ok else 400,
            )
        if action == 'volume':
            raw_v = body.get('volume')
            if isinstance(raw_v, bool) or not isinstance(raw_v, (int, float)):
                raise web.HTTPBadRequest()
            vf = float(raw_v)
            if not math.isfinite(vf):
                raise web.HTTPBadRequest()
            v = max(0, min(100, int(round(vf))))
            status, data = await _post_json(session, f'{MUSIC}/volume', {'volume': v}, 4.0)
            _forget_state()
            ok = status == 200 and bool(data and data.get('ok'))
            return web.json_response({'ok': ok, 'volume': data.get('volume', v) if isinstance(data, dict) else v}, status=200 if ok else 400)
        if action == 'ambient':
            preset = body.get('preset')
            if not isinstance(preset, str) or not preset.strip() or len(preset) > 24:
                raise web.HTTPBadRequest()
            p_clean = preset.strip()
            p_low = p_clean.lower()
            is_off = p_low in ('off', 'none', 'stop', '0', '关闭', '停止', '静音')
            rebind_owner = body.get('rebind_owner') is True
            if is_off:
                manual_amb_guard[0] = False
                _clear_all_amb_owners()
                await _unduck_home_audio_if_idle()
            else:
                _clear_all_amb_owners()
                play_op_gen[0] += 1
                clip_player.stop()
                await _unduck_home_audio_if_idle()
            my_amb_gen = amb_op_gen[0]
            fwd = {'preset': p_clean}
            if 'layer' in body and body.get('layer') is not None:
                rl = body.get('layer')
                if not isinstance(rl, str) or len(rl) > 24:
                    raise web.HTTPBadRequest()
                fwd['layer'] = rl.strip()
            if 'layer_gain' in body and body.get('layer_gain') is not None:
                rlg = body.get('layer_gain')
                if isinstance(rlg, bool) or not isinstance(rlg, (int, float)) or not math.isfinite(float(rlg)):
                    raise web.HTTPBadRequest()
                lg_val = float(rlg)
                if lg_val > 1.001:
                    lg_val = lg_val / 100.0
                fwd['layer_gain'] = round(max(0.10, min(1.00, lg_val)), 2)
            if 'volume' in body:
                rv = body.get('volume')
                if isinstance(rv, bool) or not isinstance(rv, (int, float)) or not math.isfinite(float(rv)):
                    raise web.HTTPBadRequest()
                fwd['volume'] = max(0, min(100, int(round(float(rv)))))
            status, data = await _post_json(session, f'{MUSIC}/ambient', fwd, 5.0)
            ok = status == 200 and bool(data and data.get('ok'))
            if ok and not is_off and amb_op_gen[0] == my_amb_gen and (p_low in VALID_AMBIENTS or (isinstance(data, dict) and data.get('ambient'))):
                ambient_seen[0] = False
                allow_bind = rebind_owner or not manual_amb_guard[0]
                has_owner = False
                if allow_bind and desk_timer.phase in ('running', 'paused'):
                    ambient_owner['timer'] = True
                    has_owner = True
                elif allow_bind and focus_phase[0] == 'focus':
                    ambient_owner['focus'] = True
                    has_owner = True
                    if focus_amb_handle[0] is None:
                        _arm_focus_amb_check(15.0)
                if has_owner:
                    manual_amb_guard[0] = False
                    _note_owned_amb(data)
                else:
                    manual_amb_guard[0] = True
                    ambient_seen[0] = True
            _forget_state()
            return web.json_response(data or {'ok': False}, status=200 if ok else 400)
        if action == 'toggle':
            st = await _get_json(session, f'{MUSIC}/status?lite=1', 1.5)
            if st and st.get('ambient'):
                manual_amb_guard[0] = False
                _clear_all_amb_owners()
                await _unduck_home_audio_if_idle()
                status, data = await _post_json(session, f'{MUSIC}/ambient', {'preset': 'off'}, 4.0)
                _forget_state()
                return web.json_response({'ok': status == 200 and bool(data and data.get('ok'))})
            action = 'pause' if st and st.get('playing') else 'resume'
        if action not in ('pause', 'resume', 'next', 'prev', 'mode', 'loop', 'shuffle', 'single'):
            raise web.HTTPBadRequest()
        if action in ('pause', 'resume', 'next', 'prev'):
            manual_amb_guard[0] = False
            _clear_all_amb_owners()
            if action != 'pause':
                play_op_gen[0] += 1
                clip_player.stop()
            await _unduck_home_audio_if_idle()
        status, data = await _post_json(session, f'{MUSIC}/control', {'action': action}, 8.0)
        _forget_state()
        ok = status == 200 and bool(data and data.get('ok'))
        err_msg = (data.get('message') or data.get('error')) if isinstance(data, dict) else None
        empty_q = (not ok and action == 'resume' and status == 200
                   and isinstance(data, dict) and data.get('error') == '当前没有暂停的音乐')
        return web.json_response({
            'ok': ok,
            'open': empty_q,
            'play_mode': data.get('play_mode') if isinstance(data, dict) else None,
            'message': err_msg,
        })

    async def post_sleep(request):
        body = await body_of(request)
        fwd = {k: body[k] for k in ('minutes', 'tracks', 'cancel') if k in body}
        if len(fwd) != 1:
            raise web.HTTPBadRequest()
        status, data = await _post_json(request.app[SESSION], f'{MUSIC}/sleep', fwd)
        _forget_state()
        return web.json_response(data or {'ok': False}, status=200 if status == 200 else 400)

    async def sleepmode_api(request):
        # 2026-11-12 (Claude): sleep sessions live in the music service; this only forwards checked requests.
        session = request.app[SESSION]
        if request.method == 'GET':
            data = await _get_json(session, f'{MUSIC}/sleep_session', 4.0)
            return web.json_response(data or {'ok': False}, status=200 if data else 502)
        body = await body_of(request)
        act = body.get('action')
        if act not in ('start', 'stop', 'extend', 'screen_off', 'preview', 'preview_stop', 'night_view', 'wake'):
            raise web.HTTPBadRequest()
        if act == 'screen_off' and _sunrise_wake_active():
            return web.json_response({'ok': False, 'error': '晨间温柔叫醒进行中，暂不熄屏'}, status=400)
        if act in ('night_view', 'wake'):   # the night view is up / gone; the 温柔叫醒 switch and its time
            fwd = {'action': act}
            if isinstance(body.get('on'), bool):
                fwd['on'] = body['on']
            if act == 'wake' and isinstance(body.get('time'), str) and len(body['time']) <= 5:
                fwd['time'] = body['time']
            if len(fwd) == 1 or (act == 'night_view' and 'on' not in fwd):
                raise web.HTTPBadRequest()
            status, data = await _post_json(session, f'{MUSIC}/sleep_session', fwd, 5.0)
            if act == 'wake':
                _forget_state()
            return web.json_response(data or {'ok': False}, status=200 if status == 200 else 400)

        def num(v):
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)):
                raise web.HTTPBadRequest()
            return v

        fwd = {'action': act}
        if act in ('start', 'preview'):
            snd = body.get('sound')
            if isinstance(snd, str):
                if len(snd) > 24:
                    raise web.HTTPBadRequest()
                fwd['sound'] = snd
            elif isinstance(snd, dict):
                clean = {}
                for k in ('kind', 'preset', 'name', 'id', 'layer'):
                    v = snd.get(k)
                    if v is not None:
                        if not isinstance(v, str) or len(v) > 24:
                            raise web.HTTPBadRequest()
                        clean[k] = v
                if snd.get('layer_gain') is not None:
                    clean['layer_gain'] = num(snd['layer_gain'])
                fwd['sound'] = clean
            elif snd is not None:
                raise web.HTTPBadRequest()
            for k in ('minutes', 'fade', 'volume', 'seconds'):
                if body.get(k) is not None:
                    fwd[k] = num(body[k])
            if body.get('until') is not None:
                if not isinstance(body['until'], str) or len(body['until']) > 8:
                    raise web.HTTPBadRequest()
                fwd['until'] = body['until']
            if body.get('night') is True:
                fwd['night'] = True
            # the sound belongs to the sleep session (or its preview) now, not to a focus or a desk timer
            manual_amb_guard[0] = False
            _clear_all_amb_owners()
            play_op_gen[0] += 1
            clip_player.stop()
            await _unduck_home_audio_if_idle()
        elif act == 'extend':
            fwd['minutes'] = num(body.get('minutes', 30))
        status, data = await _post_json(session, f'{MUSIC}/sleep_session', fwd, 20.0)
        _forget_state()
        return web.json_response(data or {'ok': False}, status=200 if status == 200 else 400)

    async def post_study(request):
        body = await body_of(request)
        if type(body.get('enabled')) is not bool:
            raise web.HTTPBadRequest()
        status, data = await _post_json(request.app[SESSION], f'{STUDY}/api/study/toggle', {'enabled': body['enabled']})
        _forget_state()
        return web.json_response({'ok': status == 200 and bool(data and data.get('ok')),
                                  'enabled': bool(data and data.get('enabled'))})

    def _clean_amb_layer_args(src: dict) -> dict:
        extra = {}
        rl = src.get('layer')
        if isinstance(rl, str) and 0 < len(rl.strip()) <= 24:
            extra['layer'] = rl.strip()
        rlg = src.get('layer_gain')
        if not isinstance(rlg, bool) and isinstance(rlg, (int, float)) and math.isfinite(float(rlg)):
            lg_val = float(rlg)
            if lg_val > 1.001:
                lg_val = lg_val / 100.0
            extra['layer_gain'] = round(max(0.10, min(1.00, lg_val)), 2)
        return extra

    async def post_focus(request):
        body = await body_of(request)
        act = str(body.get('action') or '').strip().lower()
        amb = str(body.get('ambient') or '').strip().lower()
        fwd = {k: body[k] for k in ('action', 'minutes', 'break_minutes', 'with_study') if k in body}
        status, data = await _post_json(request.app[SESSION], f'{STUDY}/api/study/focus', fwd)
        ok = status == 200 and bool(data and data.get('ok'))
        if ok and act == 'start':
            alarm_cancel_ev.set()
            desk_timer.stop()
            focus_phase[0] = 'focus'
            _forget_state()
            await _cancel_timer_voice_say()
            if amb in VALID_AMBIENTS:
                manual_amb_guard[0] = False
                play_op_gen[0] += 1
                clip_player.stop()
                await _unduck_home_audio_if_idle()
                _clear_all_amb_owners()
                my_amb_gen = amb_op_gen[0]
                amb_fwd = {'preset': amb, **_clean_amb_layer_args(body)}
                amb_st, amb_data = await _post_json(request.app[SESSION], f'{MUSIC}/ambient', amb_fwd, 4.0)
                if amb_st == 200 and isinstance(amb_data, dict) and amb_data.get('ok'):
                    if amb_op_gen[0] == my_amb_gen and focus_phase[0] == 'focus':
                        ambient_owner['focus'] = True
                        _note_owned_amb(amb_data)
                        tot_sec = int(data.get('remaining') or (int(data.get('minutes') or body.get('minutes') or 25) * 60))
                        _arm_focus_amb_check(tot_sec + 1.5)
                    elif amb_op_gen[0] == my_amb_gen and focus_phase[0] != 'focus':
                        await _post_json(request.app[SESSION], f'{MUSIC}/ambient', {'preset': 'off'}, 3.0)
            else:
                s_t = await _stop_owned_ambient('timer')
                s_f = await _stop_owned_ambient('focus')
                if amb in ('off', 'none', 'stop', '0', '关闭', '停止', '静音') and not (s_t or s_f):
                    await _ensure_ambient_off(request.app[SESSION])
                elif amb in ('off', 'none', 'stop', '0', '关闭', '停止', '静音'):
                    manual_amb_guard[0] = False
        elif act == 'stop':
            focus_phase[0] = None
            await _stop_owned_ambient('focus')
        _forget_state()
        return web.json_response(data or {'ok': False}, status=200 if status == 200 else 400)

    def _client_timers_on() -> bool:
        return (inbox.path == Path('/var/lib/thinksmart-home/messages.json')) or bool(os.environ.get('HOME_CLIENT_URL'))

    def _forget_client_alarms():
        alarms_memo['at'] = -1e9
        alarms_etag_box.update(etag=None, data=None)

    async def _client_timer_add(session, sec, label) -> dict | None:
        if not _client_timers_on():
            return None
        st_c, d = await _post_json(session, f'{CLIENT_API}/api/alarms/create',
                                   {'kind': 'timer', 'seconds': round(float(sec), 1), 'label': str(label or '').strip()[:20]}, 3.0)
        _forget_client_alarms()
        return (d.get('item') or {}) if st_c == 200 and isinstance(d, dict) and d.get('ok') else None

    async def _client_timers(session) -> list[dict]:
        if not _client_timers_on():
            return []
        d = await _get_json(session, f'{CLIENT_API}/api/alarms', 1.5)
        now = time.time()
        rows = [x for x in ((d or {}).get('items') or []) if isinstance(x, dict) and x.get('kind') == 'timer'
                and type(x.get('at')) in (int, float) and x['at'] > now]
        return sorted(rows, key=lambda x: x['at'])

    def _client_timer_txt(x) -> str:
        lbl = str(x.get('label') or '').strip()
        name = f'「{lbl}」' if lbl and lbl != '倒计时' else '一个倒计时'
        return f'{name}还有 {_left_txt(float(x["at"]) - time.time())}'

    async def _keep_countdown(session, new_label=None) -> str:
        t = desk_timer.public()
        if not t or t['phase'] == 'done':
            return ''
        old = str(t.get('label') or '')
        if t['mode'] == 'stopwatch':
            return f'原来的秒表停在 {_left_txt(t["elapsed"])}' if t['elapsed'] >= 1 else ''
        if new_label is not None and old and old == str(new_label or '').strip()[:20]:
            return ''
        name, left = (f'「{old}」' if old else '倒计时'), float(t['remaining'])
        if t['phase'] == 'running' and left > 5 and await _client_timer_add(session, left, old) is not None:
            return f'原来的{name}还剩 {_left_txt(left)}，到点照样响'
        return f'原来的{name}已经停了'

    async def timer_api(request):
        if request.method == 'GET':
            return web.json_response({'ok': True, 'timer': desk_timer.public()})
        body = await body_of(request)
        act = str(body.get('action') or '').strip().lower()
        if act == 'start':
            lbl = body.get('label', '')
            if not isinstance(lbl, str):
                raise web.HTTPBadRequest()
            amb = str(body.get('ambient') or '').strip().lower()
            is_sw = str(body.get('mode') or '').strip().lower() == 'stopwatch'
            sec = 0
            if not is_sw:
                raw_s = body.get('seconds')
                if isinstance(raw_s, bool) or not isinstance(raw_s, (int, float)) or not math.isfinite(float(raw_s)):
                    raise web.HTTPBadRequest()
                sec = int(round(float(raw_s)))
                if not (5 <= sec <= 10800):
                    raise web.HTTPBadRequest()
            note = await _keep_countdown(request.app[SESSION], lbl)
            alarm_cancel_ev.set()
            res = desk_timer.start_stopwatch(lbl) if is_sw else desk_timer.start(sec, lbl)
            if note:
                res = {**res, 'note': note, 'message': f"{res['message']}，{note}"}
            _poke_home_display()
            await _cancel_timer_voice_say()
            cached_foc = ((state_cache.get('value') or {}).get('study') or {}).get('focus', {}).get('phase')
            need_stop_foc = bool(focus_phase[0] or cached_foc)
            if not need_stop_foc and state_cache.get('value') is None and (STUDY != 'http://127.0.0.1:8093' or inbox.path == Path('/var/lib/thinksmart-home/messages.json')):
                cold_st = await _get_json(request.app[SESSION], f'{STUDY}/api/study', 1.2)
                need_stop_foc = bool(((cold_st or {}).get('focus') or {}).get('phase'))
            if need_stop_foc:
                focus_phase[0] = None
                await _post_json(request.app[SESSION], f'{STUDY}/api/study/focus', {'action': 'stop'}, 2.0)
            if amb in VALID_AMBIENTS:
                manual_amb_guard[0] = False
                play_op_gen[0] += 1
                clip_player.stop()
                await _unduck_home_audio_if_idle()
                _clear_all_amb_owners()
                my_amb_gen = amb_op_gen[0]
                amb_fwd = {'preset': amb, **_clean_amb_layer_args(body)}
                amb_st, amb_data = await _post_json(request.app[SESSION], f'{MUSIC}/ambient', amb_fwd, 4.0)
                if amb_st == 200 and isinstance(amb_data, dict) and amb_data.get('ok'):
                    if amb_op_gen[0] == my_amb_gen and desk_timer.phase in ('running', 'paused'):
                        ambient_owner['timer'] = True
                        _note_owned_amb(amb_data)
                    elif amb_op_gen[0] == my_amb_gen and desk_timer.phase not in ('running', 'paused'):
                        await _post_json(request.app[SESSION], f'{MUSIC}/ambient', {'preset': 'off'}, 3.0)
            else:
                s_f = await _stop_owned_ambient('focus')
                s_t = await _stop_owned_ambient('timer')
                if amb in ('off', 'none', 'stop', '0', '关闭', '停止', '静音') and not (s_f or s_t):
                    await _ensure_ambient_off(request.app[SESSION])
                elif amb in ('off', 'none', 'stop', '0', '关闭', '停止', '静音'):
                    manual_amb_guard[0] = False
            _forget_state()
            return web.json_response(res)
        if act == 'lap':
            res = desk_timer.lap()
            return web.json_response(res, status=200 if res.get('ok') else 400)
        if act == 'label':
            lbl = body.get('label', '')
            if not isinstance(lbl, str):
                raise web.HTTPBadRequest()
            res = desk_timer.set_label(lbl)
            return web.json_response(res, status=200 if res.get('ok') else 400)
        if act == 'pause':
            res = desk_timer.pause()
            return web.json_response(res, status=200 if res.get('ok') else 400)
        if act == 'resume':
            res = desk_timer.resume()
            if res.get('ok'):
                _poke_home_display()
            return web.json_response(res, status=200 if res.get('ok') else 400)
        if act == 'add':
            raw_d = body.get('seconds', 60)
            if isinstance(raw_d, bool) or not isinstance(raw_d, (int, float)) or not math.isfinite(float(raw_d)):
                raise web.HTTPBadRequest()
            was_done = desk_timer.phase == 'done'
            if was_done:
                alarm_cancel_ev.set()
                play_op_gen[0] += 1
                clip_player.stop()
            res = desk_timer.add_seconds(int(round(float(raw_d))))
            if was_done:
                await _cancel_timer_voice_say()
            return web.json_response(res, status=200 if res.get('ok') else 400)
        if act in ('stop', 'cancel', 'ack'):
            had_desk = desk_timer.phase is not None
            if had_desk:
                alarm_cancel_ev.set()
                play_op_gen[0] += 1
                clip_player.stop()
                res = desk_timer.stop()
                await _cancel_timer_voice_say()
                await _stop_owned_ambient('timer')
                others = await _client_timers(request.app[SESSION]) if act != 'ack' else []
                if others:
                    res = {**res, 'message': f"{res['message']}，{_client_timer_txt(others[0])}，到点照样响"}
                return web.json_response(res)
            others = await _client_timers(request.app[SESSION]) if act != 'ack' else []
            if others:
                if len(others) > 1:
                    return web.json_response({'ok': False, 'items': [{'id': x.get('id'), 'label': x.get('label') or '倒计时'} for x in others[:6]],
                                              'error': f'有 {len(others)} 个倒计时在走：' + '，'.join(_client_timer_txt(x) for x in others[:4]) + '。要取消哪一个？'})
                st_c, d = await _post_json(request.app[SESSION], f'{CLIENT_API}/api/alarms/delete', {'id': others[0].get('id')}, 4.0)
                _forget_client_alarms()
                _forget_state()
                if st_c == 200 and isinstance(d, dict) and d.get('ok'):
                    lbl_o = str(others[0].get('label') or '').strip()
                    return web.json_response({'ok': True, 'timer': None, 'message': f'「{lbl_o}」已取消' if lbl_o and lbl_o != '倒计时' else '倒计时已取消'})
                return web.json_response({'ok': False, 'error': '倒计时没有取消成功，请再试一次'})
            await _stop_owned_ambient('timer')
            return web.json_response({'ok': True, 'timer': None, 'message': '现在没有在走的计时'})
        raise web.HTTPBadRequest()

    async def alarms_api(request):
        session = request.app[SESSION]
        if request.method == 'GET':
            data = await _get_json(session, f'{CLIENT_API}/api/alarms', 2.5)
            if not isinstance(data, dict):
                return web.json_response({'ok': False, 'error': '闹钟服务暂时不可用'}, status=502)
            return web.json_response(data, headers={'Cache-Control': 'no-store'})
        body = await body_of(request)
        act = str(body.get('action') or '').strip().lower()
        route_map = {
            'create': ('/api/alarms/create', {
                k: body[k] for k in ('kind', 'time', 'days_from_today', 'date', 'hours', 'minutes', 'seconds',
                                     'repeat', 'weekdays', 'month_day', 'label', 'say')
                if k in body and body[k] is not None
            }),
            'update': ('/api/alarms/update', {
                k: body[k] for k in ('id', 'time', 'days_from_today', 'date', 'repeat', 'weekdays', 'month_day', 'label')
                if k in body and body[k] is not None
            }),
            'delete': ('/api/alarms/delete', {'id': body.get('id')}),
            'snooze': ('/api/alarms/snooze', {}),
            'stop': ('/api/alarms/stop', {}),
            'clear_missed': ('/api/alarms/missed/clear', {}),
            'volume': ('/api/alarm-volume', {'volume': body.get('volume')}),
            'tone': ('/api/alarm-tone', {'tone': body.get('tone')}),
            'preview_tone': ('/api/alarm-tone', {'preview': True, 'tone': body.get('tone')}),
            'stop_preview': ('/api/alarm-tone', {'stop': True}),
        }
        spec = route_map.get(act)
        if spec is None:
            raise web.HTTPBadRequest()
        path_u, fwd = spec
        status, data = await _post_json(session, f'{CLIENT_API}{path_u}', fwd, 4.0)
        alarms_memo['at'] = -1e9
        alarms_etag_box.update(etag=None, data=None)
        _forget_state()
        if not isinstance(data, dict):
            return web.json_response({'ok': False, 'error': '闹钟操作未响应，请稍后重试'}, status=502)
        return web.json_response(data, status=200 if status == 200 else 400, headers={'Cache-Control': 'no-store'})

    async def get_inbox(request):
        inbox.sync_disk()
        cd_seq = countdowns.open_ui_seq
        cd_fresh = countdowns.is_open_ui_fresh()
        cd_cseq = countdowns.close_ui_seq
        cd_cfresh = countdowns.is_close_ui_fresh()
        ph_on = _plg_on('photos')
        ph_seq = int(photo_cmd_box['seq']) if ph_on else 0
        ph_act = str(photo_cmd_box['action']) if ph_on else ''
        ph_fresh = bool(ph_on and ph_seq > 0 and (time.monotonic() - photo_cmd_box['at']) < 15.0)
        ph_alb = str(photo_cmd_box['album']) if ph_fresh else ''
        ph_rev = int((await _photos_summary_fast_async()).get('rev') or 0) if ph_on else 0
        tw = _tutor_wake_token()
        return _memo_resp(request, inbox_memo, (inbox.version, cd_seq, cd_fresh, cd_cseq, cd_cfresh, ph_seq, ph_act, ph_fresh, ph_alb, ph_rev, tw),
                          lambda: (lambda u: {'count': len(u), 'unread': u[:5], 'cd_open_seq': cd_seq, 'cd_open_fresh': cd_fresh, 'cd_close_seq': cd_cseq, 'cd_close_fresh': cd_cfresh, 'photo_cmd_seq': ph_seq, 'photo_cmd_action': ph_act, 'photo_cmd_fresh': ph_fresh, 'photo_cmd_album': ph_alb, 'photo_rev': ph_rev, 'tutor_wake': tw})(inbox.unread()), 4)

    async def post_ack(request):
        body = await body_of(request)
        msg_id = body.get('id')
        if not isinstance(msg_id, str) or not re.fullmatch(r'[0-9a-f]{12}', msg_id):
            raise web.HTTPBadRequest()
        with inbox.lock:
            cur_m = next((m for m in inbox.items if m['id'] == msg_id
                          and (m.get('source', 'phone') == 'phone' or (m.get('due') and m.get('fired')))), None)
        if cur_m is None:
            raise web.HTTPNotFound()
        if cur_m.get('kind') == 'voice':
            if voice_recorder.is_recording:
                return web.json_response({'ok': False, 'error': '正在录音，请先发送或取消'}, status=409)
            if _media_busy():
                return web.json_response({'ok': False, 'error': '当前正在视频通话或投屏，暂时无法播放语音'}, status=400)

        async def _play_voice_item(m_obj):
            duck_sec = max(24.0, min(65.0, float(m_obj.get('duration') or 20.0) + 4.0))
            home_duck_hold[0] += 1
            played_ok = False
            try:
                play_op_gen[0] += 1
                my_play_gen = play_op_gen[0]
                clip_player.stop()
                await _duck_home_audio(duck_sec)
                if play_op_gen[0] == my_play_gen and not voice_recorder.is_recording and not _media_busy():
                    played_ok = clip_player.play_mp3_file(inbox.voice_dir / f'{msg_id}.mp3', on_done=_schedule_unduck_check)
            finally:
                home_duck_hold[0] = max(0, home_duck_hold[0] - 1)
            if not played_ok:
                await _unduck_home_audio_if_idle()
            return played_ok

        preplay_voice = bool(
            cur_m.get('kind') == 'voice'
            and cur_m.get('read_at') is None
            and (inbox.voice_dir / f'{msg_id}.mp3').is_file()
        )
        if preplay_voice:
            if not await _play_voice_item(cur_m):
                with inbox.lock:
                    still_exists = any(m['id'] == msg_id for m in inbox.items) and (inbox.voice_dir / f'{msg_id}.mp3').is_file()
                if not still_exists:
                    raise web.HTTPNotFound()
                return web.json_response({'ok': False, 'error': '语音暂时无法播放，请重试'}, status=409)
        try:
            item, first = inbox.ack(msg_id, expected_source=None if cur_m.get('due') else 'phone')
        except OSError:
            if preplay_voice:
                clip_player.stop()
                await _unduck_home_audio_if_idle()
            return web.json_response({'ok': False, 'error': '留言状态保存失败，请稍后重试'}, status=503)
        if item is None:
            if preplay_voice:
                clip_player.stop()
                await _unduck_home_audio_if_idle()
            raise web.HTTPNotFound()
        if not voice_recorder.is_recording:
            if item.get('kind') == 'voice':
                if not preplay_voice:
                    await _play_voice_item(item)
            elif first and not item.get('due'):  # a reminder was already read out when it came up
                play_op_gen[0] += 1
                clip_player.stop()
                await _unduck_home_audio_if_idle()
                # read the message out once (shared voice channel: never over XiaoZhi / a call / AirPlay)
                status, _ = await _post_json(request.app[SESSION], f'{CLIENT_API}/api/voice/say',
                                             {'text': f'{item.get("who") or ""}留言：{item["text"]}'[:240]}, 3.0, {'X-TS-Internal': '1'})
                if status != 200:
                    LOG.warning('message read-out not queued (HTTP %s)', status)
        _forget_state()
        return web.json_response({'ok': True, 'message': item})

    async def get_messages(request):
        try:
            n = max(1, min(MAX_MSGS, int(request.query.get('limit', 20))))
        except ValueError:
            raise web.HTTPBadRequest()
        inbox.sync_disk()
        return _memo_resp(request, msgs_memo, (inbox.version, n),
                          lambda: {'messages': inbox.recent(n), 'quick': list(inbox.quick),
                                   'family': list(inbox.family), 'custom_family': inbox.family != FAMILY}, 6)

    def _who_of(v):
        if not isinstance(v, str):
            return ''
        s = v.strip()
        if not s:
            return ''
        with inbox.lock:
            inbox._sync_disk_locked()
            return s if s in inbox.family else ''

    def _clean_strict_who(v):
        if v is None:
            return ''
        if not isinstance(v, str):
            raise web.HTTPBadRequest()
        return v.strip()

    async def _sleep_on():
        sess = app.get(SESSION)
        if sess is None or sess.closed:
            return False
        st = await _get_json(sess, f'{MUSIC}/status?lite=1', 1.2)
        return isinstance(st, dict) and isinstance(st.get('sleep_session'), dict)

    async def _wake_for_message():
        """A new phone message lights the screen, except while a sleep session is on (付总 11-12)."""
        if send_preview is None:
            return
        if await _sleep_on():
            LOG.info('new message during sleep mode: the screen stays dark')
            return
        with contextlib.suppress(OSError):
            send_preview({'clear': True})   # wake the screen (same channel as the brightness panel)

    async def post_message(request):
        internal(request)
        body = await body_of(request)
        text = body.get('text')
        if not isinstance(text, str):
            raise web.HTTPBadRequest()
        who_s = _clean_strict_who(body.get('who'))
        due = body.get('due')
        if due is not None and (isinstance(due, bool) or not isinstance(due, (int, float)) or not math.isfinite(due)):
            raise web.HTTPBadRequest()
        rp = body.get('repeat')
        if rp is not None and (not isinstance(rp, str) or len(rp) > 12):
            raise web.HTTPBadRequest()
        days = body.get('days')
        if days is not None and not (isinstance(days, list) and len(days) <= 7):
            raise web.HTTPBadRequest()
        try:
            item = inbox.add(text, 'phone', who_s, '', due, rp, days, strict_who=True)
        except FamilyChanged as exc:
            return web.json_response({'ok': False, 'error': str(exc)}, status=409)
        except OverflowError as exc:
            return web.json_response({'ok': False, 'error': str(exc)}, status=429)
        except ValueError as exc:
            return web.json_response({'ok': False, 'error': str(exc)}, status=400)
        except OSError:
            return web.json_response({'ok': False, 'error': '留言保存失败，请稍后重试'}, status=503)
        _forget_state()
        LOG.info('new message (%d chars%s)', len(item['text']), (', reminder ' + (item.get('repeat') or 'once')) if item.get('due') else '')
        if not item.get('due'):
            await _wake_for_message()
        return web.json_response({'ok': True, 'message': item})

    async def post_message_voice(request):
        internal(request)
        if request.content_type == 'application/json':
            body = await body_of(request, 960 * 1024)
            b64 = body.get('wav_b64')
            if not isinstance(b64, str) or len(b64) > 920000:
                raise web.HTTPBadRequest()
            try:
                raw_wav = base64.b64decode(b64, validate=True)
            except Exception:
                raise web.HTTPBadRequest()
        else:
            buf = bytearray()
            async for part in request.content.iter_chunked(65536):
                buf.extend(part)
                if len(buf) > MAX_VOICE_WAV:
                    raise web.HTTPRequestEntityTooLarge(max_size=MAX_VOICE_WAV, actual_size=len(buf))
            raw_wav = bytes(buf)
        try:
            inbox.check_rate()
            mp3_bytes, dur = await asyncio.get_running_loop().run_in_executor(_IO_POOL, _transcode_to_voice_mp3, raw_wav, False)
            item = inbox.add_voice(mp3_bytes, dur, 'phone', _who_of(request.query.get('who')))
        except OverflowError as exc:
            return web.json_response({'ok': False, 'error': str(exc)}, status=429)
        except ValueError as exc:
            return web.json_response({'ok': False, 'error': str(exc)}, status=400)
        except OSError:
            return web.json_response({'ok': False, 'error': '语音保存失败，请稍后重试'}, status=503)
        _forget_state()
        LOG.info('new phone voice message (%.1fs, %dB)', dur, len(mp3_bytes))
        _start_transcript(item['id'])
        await _wake_for_message()
        return web.json_response({'ok': True, 'message': item})

    async def get_message_audio(request):
        msg_id = request.match_info.get('id', '')
        if not re.fullmatch(r'[0-9a-f]{12}', msg_id):
            raise web.HTTPNotFound()
        etag = f'"v-{msg_id}"'
        if request.headers.get('If-None-Match') == etag:
            with inbox.lock:
                has_msg = any(m.get('id') == msg_id and m.get('kind') == 'voice' for m in inbox.items)
            if not has_msg:
                raise web.HTTPNotFound()
            return web.Response(status=304, headers={'ETag': etag, 'Cache-Control': 'private, max-age=3600'})
        try:
            mp3 = await asyncio.get_running_loop().run_in_executor(_IO_POOL, inbox.read_voice_bytes, msg_id)
        except FileNotFoundError:
            raise web.HTTPNotFound()
        return web.Response(
            body=mp3,
            content_type='audio/mpeg',
            headers={'ETag': etag, 'Cache-Control': 'private, max-age=3600', 'Content-Disposition': 'inline'},
        )

    async def post_message_play(request):
        body = await body_of(request)
        msg_id = body.get('id')
        if body.get('stop') is True:
            play_op_gen[0] += 1
            clip_player.stop()
            await _unduck_home_audio_if_idle()
            return web.json_response({'ok': True, 'playing': False})
        if not isinstance(msg_id, str) or not re.fullmatch(r'[0-9a-f]{12}', msg_id):
            raise web.HTTPBadRequest()
        if voice_recorder.is_recording:
            return web.json_response({'ok': False, 'error': '正在录音，请先发送或取消'}, status=409)
        if _media_busy():
            return web.json_response({'ok': False, 'error': '当前正在视频通话或投屏，暂时无法播放语音'}, status=400)
        try:
            _ = await asyncio.get_running_loop().run_in_executor(_IO_POOL, inbox.read_voice_bytes, msg_id)
        except FileNotFoundError:
            raise web.HTTPNotFound()
        cur = None
        with inbox.lock:
            cur = next((m for m in inbox.items if m['id'] == msg_id), None)
        duck_sec = max(24.0, min(65.0, float((cur or {}).get('duration') or 20.0) + 4.0))
        home_duck_hold[0] += 1
        ok = False
        try:
            play_op_gen[0] += 1
            my_play_gen = play_op_gen[0]
            clip_player.stop()
            await _duck_home_audio(duck_sec)
            if play_op_gen[0] == my_play_gen and not voice_recorder.is_recording and not _media_busy():
                ok = clip_player.play_mp3_file(inbox.voice_dir / f'{msg_id}.mp3', on_done=_schedule_unduck_check)
        finally:
            home_duck_hold[0] = max(0, home_duck_hold[0] - 1)
        item = None
        if ok and cur and cur.get('source', 'phone') == 'phone' and cur.get('read_at') is None:
            with contextlib.suppress(OSError):
                item, _ = inbox.ack(msg_id, expected_source='phone')
                _forget_state()
        if not ok:
            await _unduck_home_audio_if_idle()
            with inbox.lock:
                still_exists = any(m['id'] == msg_id for m in inbox.items) and (inbox.voice_dir / f'{msg_id}.mp3').is_file()
            if not still_exists:
                raise web.HTTPNotFound()
        return web.json_response({'ok': ok, 'message': item})

    async def post_message_ack_phone(request):
        internal(request)
        body = await body_of(request)
        msg_id = body.get('id')
        if not isinstance(msg_id, str) or not re.fullmatch(r'[0-9a-f]{12}', msg_id):
            raise web.HTTPBadRequest()
        try:
            item, _ = inbox.ack(msg_id, expected_source='screen')
        except OSError:
            return web.json_response({'ok': False, 'error': '状态保存失败'}, status=503)
        if item is None:
            raise web.HTTPNotFound()
        _forget_state()
        return web.json_response({'ok': True, 'message': item})

    async def post_screen_reply(request):
        body = await body_of(request)
        text = body.get('text')
        if not isinstance(text, str):
            raise web.HTTPBadRequest()
        try:
            item = inbox.add(text, 'screen', _who_of(body.get('who')), 'home' if body.get('tag') == 'home' else '')
        except OverflowError as exc:
            return web.json_response({'ok': False, 'error': str(exc)}, status=429)
        except ValueError as exc:
            return web.json_response({'ok': False, 'error': str(exc)}, status=400)
        except OSError:
            return web.json_response({'ok': False, 'error': '回复保存失败，请稍后重试'}, status=503)
        _forget_state()
        LOG.info('new screen text reply (%d chars)', len(item['text']))
        return web.json_response({'ok': True, 'message': item})

    async def post_voice_reply(request):
        body = await body_of(request)
        act = str(body.get('action') or '').strip().lower()
        if act not in ('start', 'cancel', 'stop'):
            raise web.HTTPBadRequest()
        async with voice_reply_lock:
            if act == 'start':
                if _media_busy():
                    return web.json_response({'ok': False, 'error': '当前正在视频通话或投屏，暂时无法录语音留言'}, status=400)
                try:
                    inbox.check_rate()
                except OverflowError as exc:
                    return web.json_response({'ok': False, 'error': str(exc)}, status=429)
                home_duck_hold[0] += 1
                started_ok = False
                try:
                    play_op_gen[0] += 1
                    clip_player.stop()
                    await _duck_home_audio(66.0)
                    res = await voice_recorder.start(on_done=_schedule_unduck_check)
                    started_ok = True
                    return web.json_response(res)
                except Exception as exc:
                    return web.json_response({'ok': False, 'error': str(exc) or '麦克风暂时不可用'}, status=400)
                finally:
                    home_duck_hold[0] = max(0, home_duck_hold[0] - 1)
                    if not started_ok:
                        if voice_recorder.is_recording:
                            with contextlib.suppress(Exception):
                                await asyncio.shield(voice_recorder.cancel())
                        with contextlib.suppress(Exception):
                            await asyncio.shield(_unduck_home_audio_if_idle())
            if act == 'cancel':
                res = await voice_recorder.cancel()
                await _unduck_home_audio_if_idle()
                return web.json_response(res)
            try:
                mp3_bytes, dur = await voice_recorder.finish_to_mp3()
                item = inbox.add_voice(mp3_bytes, dur, 'screen', _who_of(body.get('who')))
            except OverflowError as exc:
                return web.json_response({'ok': False, 'error': str(exc)}, status=429)
            except ValueError as exc:
                return web.json_response({'ok': False, 'error': str(exc)}, status=400)
            except OSError:
                return web.json_response({'ok': False, 'error': '语音回复保存失败'}, status=503)
            finally:
                with contextlib.suppress(Exception):
                    await asyncio.shield(_unduck_home_audio_if_idle())
            _forget_state()
            LOG.info('new screen voice reply (%.1fs, %dB)', dur, len(mp3_bytes))
            _start_transcript(item['id'])
            return web.json_response({'ok': True, 'message': item})

    # ---- 2026-11-12 (Claude): transcripts, quick replies, reminders, 小麦's tool ----
    transcribe_tasks = set()
    transcribe_sem = asyncio.Semaphore(1)

    async def _transcribe(msg_id):
        cfg = asr_endpoint()
        if not cfg:
            return
        for attempt in range(2):
            with inbox.lock:
                still_present = any(m.get('id') == msg_id and m.get('kind') == 'voice' for m in inbox.items)
            if not still_present:
                return
            try:
                async with transcribe_sem:
                    with inbox.lock:
                        still_present = any(m.get('id') == msg_id and m.get('kind') == 'voice' for m in inbox.items)
                    if not still_present:
                        return
                    loop = asyncio.get_running_loop()
                    wav = await loop.run_in_executor(_IO_POOL, _mp3_to_wav16k, inbox.voice_dir / f'{msg_id}.mp3')
                    pieces = await loop.run_in_executor(_IO_POOL, _wav_pieces, wav)
                    wav = None
                    texts = []
                    for piece in pieces:
                        form = aiohttp.FormData()
                        form.add_field('file', piece, filename='audio.wav', content_type='audio/wav')
                        for k, v in (('model', cfg['model']), ('language', cfg['language']), ('prompt', cfg['prompt'])):
                            if v:
                                form.add_field(k, v)
                        hdrs = {'Authorization': f'Bearer {cfg["key"]}'} if cfg['key'] else {}
                        async with app[SESSION].post(cfg['url'], data=form, headers=hdrs, allow_redirects=False, timeout=aiohttp.ClientTimeout(total=40, sock_connect=5)) as r:
                            raw = await _read_bounded(r.content, 65536)
                            if r.status != 200 or len(raw) > 65536:
                                raise OSError(f'HTTP {r.status}')
                        payload = json.loads(raw.decode('utf-8'))
                        texts.append(str(payload.get('text') or '').strip() if isinstance(payload, dict) else '')
                    # each piece ends in 。 even when it was cut mid-sentence: join inner pieces with ，
                    text = ''.join((t[:-1] + '，') if (i < len(texts) - 1 and t.endswith('。')) else t for i, t in enumerate(texts)).strip()
                    if inbox.set_transcript(msg_id, text):
                        _forget_state()
                        LOG.info('voice message transcribed (%d chars)' if text else 'voice message: no words recognised (%d)', len(text))
                    _trim_idle_heap()
                    return
            except Exception as exc:
                LOG.warning('voice transcript failed (%s)%s', type(exc).__name__, '; retrying' if attempt == 0 else '')
                if attempt == 0:
                    await asyncio.sleep(20)

    transcript_later = {}

    def _retry_transcripts():
        if any(not t.done() for t in transcribe_tasks) or not asr_endpoint():
            return
        now_m, now_w = time.monotonic(), time.time()
        with inbox.lock:
            todo = [m['id'] for m in inbox.items if m.get('kind') == 'voice' and not m.get('transcript') and not m.get('no_speech')
                    and 120 < now_w - m['at'] < 2 * 86400]
        for k in [k for k in transcript_later if k not in todo]:
            transcript_later.pop(k)
        for msg_id in todo:
            n, at = transcript_later.get(msg_id, (0, -1e9))
            if n < 6 and now_m - at >= 1800:
                transcript_later[msg_id] = (n + 1, now_m)
                _start_transcript(msg_id)
                return

    app[RETRY_TRANSCRIPTS] = _retry_transcripts

    def _start_transcript(msg_id):
        t = asyncio.create_task(_transcribe(msg_id))
        transcribe_tasks.add(t)
        t.add_done_callback(transcribe_tasks.discard)

    async def _fire_reminders():
        for m in inbox.fire_due():
            _forget_state()
            if await _sleep_on():   # 付总 11-12: sleep mode is on: it waits on the screen, dark and silent
                LOG.info('reminder shown quietly (sleep mode, %d chars)', len(m['text']))
                continue
            if send_preview is not None:
                with contextlib.suppress(OSError):
                    send_preview({'clear': True})
            if time.time() - (m.get('due') or 0) <= 3600:   # read it out once (not when it is hours late)
                who = m.get('who') or ''
                say = f'{who}，提醒你：{m["text"]}' if who else f'提醒：{m["text"]}'
                status, _ = await _post_json(app[SESSION], f'{CLIENT_API}/api/voice/say', {'text': say[:240]}, 3.0, {'X-TS-Internal': '1'})
                if status != 200:
                    LOG.warning('reminder read-out not queued (HTTP %s)', status)
            LOG.info('reminder shown (%d chars)', len(m['text']))

    app[FIRE_REMINDERS] = _fire_reminders

    async def post_message_family(request):
        body = await body_of(request)
        prev = body.get('previous')
        if prev is not None and not isinstance(prev, list):
            raise web.HTTPBadRequest()
        try:
            family = inbox.set_family(body.get('family'), prev)
        except ValueError as exc:
            return web.json_response({'ok': False, 'error': str(exc)}, status=409 if isinstance(exc, FamilyChanged) else 400)
        except OSError:
            return web.json_response({'ok': False, 'error': '成员保存失败，请稍后重试'}, status=503)
        _forget_state()
        return web.json_response({'ok': True, 'family': family})

    async def post_message_quick(request):
        internal(request)
        body = await body_of(request)
        try:
            quick = inbox.set_quick(body.get('quick'))
        except ValueError as exc:
            return web.json_response({'ok': False, 'error': str(exc)}, status=400)
        except OSError:
            return web.json_response({'ok': False, 'error': '保存失败，请稍后重试'}, status=503)
        _forget_state()
        return web.json_response({'ok': True, 'quick': quick})

    async def post_message_recall(request):
        """Take a message back within 2 minutes: screen replies from the screen, phone messages from the phone."""
        body = await body_of(request)
        msg_id = body.get('id')
        if not isinstance(msg_id, str) or not re.fullmatch(r'[0-9a-f]{12}', msg_id):
            raise web.HTTPBadRequest()
        with inbox.lock:
            cur = next((m for m in inbox.items if m['id'] == msg_id), None)
        if cur is None:
            return web.json_response({'ok': False, 'error': '这条留言已经不在了'}, status=404)
        if cur.get('due'):
            return web.json_response({'ok': False, 'error': '提醒请点「取消」'}, status=400)
        if cur.get('source') == 'phone':
            internal(request)   # the phone (through the intercom relay) takes back its own
        try:
            inbox.remove(msg_id, source=cur.get('source'), max_age=RECALL_SEC)
        except LookupError:
            return web.json_response({'ok': False, 'error': '这条留言已经不在了'}, status=404)
        except ValueError as exc:
            return web.json_response({'ok': False, 'error': str(exc)}, status=400)
        except OSError:
            return web.json_response({'ok': False, 'error': '保存失败，请稍后重试'}, status=503)
        if clip_player.current_path == inbox.voice_dir / f'{msg_id}.mp3':
            clip_player.stop()
            await _unduck_home_audio_if_idle()
        _forget_state()
        LOG.info('message taken back (%s)', cur.get('source'))
        return web.json_response({'ok': True})

    async def post_message_delete(request):
        """The phone deletes a message (any age; a reminder still to come is cancelled with it)."""
        internal(request)
        body = await body_of(request)
        msg_id = body.get('id')
        if not isinstance(msg_id, str) or not re.fullmatch(r'[0-9a-f]{12}', msg_id):
            raise web.HTTPBadRequest()
        try:
            inbox.remove(msg_id)
        except LookupError:
            return web.json_response({'ok': False, 'error': '这条留言已经不在了'}, status=404)
        except OSError:
            return web.json_response({'ok': False, 'error': '保存失败，请稍后重试'}, status=503)
        if clip_player.current_path == inbox.voice_dir / f'{msg_id}.mp3':
            clip_player.stop()
            await _unduck_home_audio_if_idle()
        _forget_state()
        LOG.info('message deleted from the phone')
        return web.json_response({'ok': True})

    async def post_message_cancel(request):
        body = await body_of(request)
        msg_id = body.get('id')
        if not isinstance(msg_id, str) or not re.fullmatch(r'[0-9a-f]{12}', msg_id):
            raise web.HTTPBadRequest()
        try:
            ok = inbox.cancel_reminder(msg_id)
        except OSError:
            return web.json_response({'ok': False, 'error': '保存失败，请稍后重试'}, status=503)
        _forget_state()
        return web.json_response({'ok': ok}, status=200 if ok else 404)

    def _when_txt(t, m=None):
        d, now = dt.datetime.fromtimestamp(t, LOCAL_TZ), dt.datetime.now(LOCAL_TZ)
        if m is not None and repeat_label(m):
            return f'{repeat_label(m)} {d.hour}:{d.minute:02d}'
        day = {0: '今天', 1: '明天', -1: '昨天'}.get((d.date() - now.date()).days) or f'{d.month}月{d.day}日'
        return f'{day} {d.hour}:{d.minute:02d}'

    def _pend_txt(m):
        return _when_txt(m['due'], m) + (f'提醒{m["who"]}' if m.get('who') else '') + f'：{m["text"]}'

    def _pend_hits(pend, kw):
        hits = [m for m in pend if kw in m['text']]
        if hits:
            return hits
        hits = [m for m in pend if (m.get('who') and m['who'] in kw) or m['text'] in kw]
        clock = re.search(r'(\d{1,2})(?:[:：点](\d{2})?)', kw)
        if hits or not clock:
            return hits
        h, mi = int(clock.group(1)), clock.group(2)
        at = [(m, dt.datetime.fromtimestamp(m['due'], LOCAL_TZ)) for m in pend]
        at = [(m, d.hour) for m, d in at if mi is None or d.minute == int(mi)]
        return [m for m, x in at if x == h] or [m for m, x in at if h < 12 and x == h + 12]

    async def post_message_tool(request):
        """小麦 (voice bridge): send a message to the phones, read unread ones (no extra read-out), reminders."""
        internal(request)
        body = await body_of(request)
        act = body.get('action')
        try:
            if act == 'send':
                raw_t = body.get('text')
                if raw_t is not None and not isinstance(raw_t, str):
                    raise ValueError('留言内容需为文字')
                item = inbox.add(raw_t or '', 'screen', _who_of(body.get('from')))
                _forget_state()
                return web.json_response({'ok': True, 'text': '好的，已经留言到手机上了'})
            if act == 'read':
                unread = inbox.unread()
                if not unread:
                    last = next((m for m in inbox.recent(MAX_MSGS) if m.get('source') == 'phone' and not m.get('due')
                                 and time.time() - m['at'] < 3 * 86400), None)
                    said = (last.get('transcript') if last.get('kind') == 'voice' else last['text']) if last else ''
                    return web.json_response({'ok': True, 'text': '没有新留言' + (
                        f'。最近一条是{last.get("who") or "手机"}发的（{_when_txt(last["at"])}，已经看过）：{said}' if said else '')})
                parts = []
                for m in unread[:5]:
                    who = m.get('who') or ('提醒' if m.get('due') else '手机')
                    if m.get('kind') == 'voice':
                        body_t = m.get('transcript') or f'一段 {int(round(m.get("duration") or 0))} 秒的语音，内容还没转出来，可以在屏幕上点播放'
                    else:
                        body_t = m['text']
                    parts.append(f'{who}（{_when_txt(m["at"] if not m.get("due") else m["due"])}）：{body_t}')
                    if m.get('kind') != 'voice':   # voice ones stay unread until someone plays them
                        with contextlib.suppress(OSError):
                            inbox.ack(m['id'])
                _forget_state()
                more = f'；还有 {len(unread) - 5} 条在屏幕上' if len(unread) > 5 else ''
                return web.json_response({'ok': True, 'text': f'有 {len(unread)} 条新留言：' + '；'.join(parts) + more})
            if act == 'remind':
                raw_t = body.get('text')
                if raw_t is not None and not isinstance(raw_t, str):
                    raise ValueError('提醒内容需为文字')
                due = remind_due(
                    body.get('at'), body.get('day'), body.get('time'), body.get('in_minutes'),
                    repeat=bool(parse_repeat(body.get('repeat'), body.get('weekdays'))[0]),
                )
                if due is None:
                    return web.json_response({'ok': False, 'text': '这个时间不行：要说清楚几点，要是将来的、一年以内的'})
                rp = None if body.get('in_minutes') is not None else body.get('repeat')
                item = inbox.add(raw_t or '', 'screen', _who_of(body.get('who')), '', due,
                                 rp if isinstance(rp, str) else None, body.get('weekdays'))
                _forget_state()
                who = item.get('who')
                return web.json_response({'ok': True, 'text': ('这个提醒本来就有：' if item.get('existing') else '好的，')
                                          + _when_txt(item['due'], item) + (f'提醒{who}' if who else '提醒') + f'：{item["text"]}'})
            if act == 'reminders':
                pend = inbox.pending()
                if not pend:
                    return web.json_response({'ok': True, 'text': '现在没有待提醒的事'})
                return web.json_response({'ok': True, 'text': '；'.join(_pend_txt(m) for m in pend[:8]) + (f'；一共 {len(pend)} 条' if len(pend) > 8 else '')})
            if act == 'cancel':
                kw = ' '.join(str(body.get('keyword') or '').split())
                pend = inbox.pending()
                if not pend:
                    return web.json_response({'ok': False, 'text': '现在没有待提醒的事'})
                every = kw in ('全部', '所有', '都', '全部提醒', '所有提醒')
                hits = _pend_hits(pend, kw) if kw and not every else pend if (every or len(pend) == 1) else []
                if not hits or (len(hits) > 1 and not every):
                    ask = f'没有找到「{kw}」。现在有：' if kw and not hits else '要取消哪一个？'
                    return web.json_response({'ok': False, 'text': ask + '；'.join(_pend_txt(m) for m in (hits or pend)[:8])})
                for m in hits:
                    inbox.cancel_reminder(m['id'])
                _forget_state()
                return web.json_response({'ok': True, 'text': f'已取消全部 {len(hits)} 条提醒' if every and len(hits) > 1
                                          else f'已取消提醒：{_pend_txt(hits[0])}'})
        except OverflowError as exc:
            return web.json_response({'ok': False, 'text': str(exc)})
        except ValueError as exc:
            return web.json_response({'ok': False, 'text': str(exc)})
        except OSError:
            return web.json_response({'ok': False, 'text': '留言保存失败，请稍后再试'})
        raise web.HTTPBadRequest()

    # ---- 2026-11-13: family countdowns / birthdays / anniversaries / count-up routes ----
    cd_memo = {}

    def _cd_spoken_desc(e: dict) -> str:
        t = f'「{e["title"]}」'
        extra = f'（{e["anniv_label"]}）' if e.get('anniv_label') else ''
        day_s = _cd_day_text(e['target_date'], '' if e['kind'] == 'countup' else e['weekday'])
        if e['kind'] == 'countup':
            return f'{t}（{day_s}开始）已累计 {e["days"]} 天' if e['days'] >= 0 else f'{t}（{day_s}开始）还有 {-e["days"]} 天开始'
        when_s = f'{e["rule_label"]}，下一次 {day_s}' if e['kind'].startswith('yearly_') else day_s
        if e['days'] == 0:
            return f'{t}{extra}就是今天（{day_s}）'
        if e['days'] > 0:
            return f'{t}{extra}（{when_s}）还有 {e["days"]} 天'
        return f'{t}（{day_s}）已过去 {-e["days"]} 天'

    def _parse_voice_solar(raw_date, today: dt.date, prefer_past: bool = False):
        s = str(raw_date or '').strip().replace(' ', '')
        if not s:
            return None
        rel_fixed = {'今天': 0, '今日': 0, '明天': 1, '明日': 1, '后天': 2, '大后天': 3, '昨天': -1, '前天': -2}
        if s in rel_fixed:
            return today + dt.timedelta(days=rel_fixed[s])
        m_rel_after = re.fullmatch(r'(?:过)?(\d+|[一二两三四五六七八九十百]+)[天日]后', s)
        if m_rel_after:
            n = _parse_cn_num(m_rel_after.group(1))
            if n is not None and 0 <= n <= 36500:
                return today + dt.timedelta(days=n)
        m_rel_before = re.fullmatch(r'(\d+|[一二两三四五六七八九十百]+)[天日]前', s)
        if m_rel_before:
            n = _parse_cn_num(m_rel_before.group(1))
            if n is not None and 0 <= n <= 36500:
                return today - dt.timedelta(days=n)
        m_wk = re.fullmatch(r'(下周|下星期|本周|这周|这星期)([一二三四五六日天])', s)
        if m_wk:
            wk_idx = {'一': 0, '二': 1, '三': 2, '四': 3, '五': 4, '六': 5, '日': 6, '天': 6}[m_wk.group(2)]
            base = today - dt.timedelta(days=today.weekday())
            if m_wk.group(1).startswith('下'):
                base += dt.timedelta(days=7)
            return base + dt.timedelta(days=wk_idx)
        m_mon = re.fullmatch(r'(下下个?月|下个?月|这个?月|本月)?(\d{1,2}|[一二三四五六七八九十廿卅]{1,3})[日号]', s)
        if m_mon:
            dd, w = _parse_cn_num(m_mon.group(2)), m_mon.group(1) or ''
            k = 2 if w.startswith('下下') else 1 if w.startswith('下') else 0
            for add in ((k,) if w else (0, 1, 2) if not prefer_past else (0, -1, -2)):
                y_m, m_m = divmod(today.year * 12 + today.month - 1 + add, 12)
                if dd and dd <= _pycal.monthrange(y_m, m_m + 1)[1]:
                    cand = dt.date(y_m, m_m + 1, dd)
                    if w or (cand <= today if prefer_past else cand >= today):
                        return cand
            return None
        m_full = re.search(r'(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})', s)
        if m_full:
            try:
                d_full = dt.date(int(m_full.group(1)), int(m_full.group(2)), int(m_full.group(3)))
                return d_full if 1920 <= d_full.year <= 2099 else None
            except ValueError:
                return None
        yr_prefix = None
        rest = s
        if rest.startswith('明年'):
            yr_prefix, rest = today.year + 1, rest[2:]
        elif rest.startswith('后年'):
            yr_prefix, rest = today.year + 2, rest[2:]
        elif rest.startswith('今年'):
            yr_prefix, rest = today.year, rest[2:]
        elif rest.startswith('去年'):
            yr_prefix, rest = today.year - 1, rest[2:]
        m_md = re.fullmatch(r'(\d{1,2})[-/.月](\d{1,2})[日号]?', rest)
        if m_md:
            mm, dd = int(m_md.group(1)), int(m_md.group(2))
        else:
            mm = dd = None
            if '月' in rest:
                mp, dp = rest.split('月', 1)
                mm = _parse_cn_num(mp)
                dd = _parse_cn_num(dp.rstrip('日号'))
        if mm and dd and 1 <= mm <= 12 and 1 <= dd <= 31:
            try:
                if yr_prefix is not None:
                    return _solar_in_year(yr_prefix, mm, dd)
                cand = _solar_in_year(today.year, mm, dd)
                if prefer_past:
                    if cand > today:
                        cand = _solar_in_year(today.year - 1, mm, dd)
                elif cand < today:
                    cand = _solar_in_year(today.year + 1, mm, dd)
                return cand
            except ValueError:
                return None
        return None

    async def get_countdowns(request):
        today = dt.datetime.now(LOCAL_TZ).date()
        countdowns.sync_disk()
        return _memo_resp(request, cd_memo, (today.isoformat(), countdowns.version, inbox.family),
                          lambda: {'ok': True, 'today': today.isoformat(), 'family': list(inbox.family),
                                   'seq': countdowns.version, 'items': countdowns.list_enriched(today)}, 4)

    async def get_countdown_convert(request):
        cal = 'lunar' if request.query.get('cal') == 'lunar' else 'solar'
        today = dt.datetime.now(LOCAL_TZ).date()
        try:
            y = int(request.query.get('y') or today.year)
            m = int(request.query.get('m') or today.month)
            d = int(request.query.get('d') or today.day)
        except (TypeError, ValueError, OverflowError):
            return web.json_response({'ok': False, 'error': '日期参数无效'}, status=400)
        lp = request.query.get('leap') in ('1', 'true', 'True')
        yr = request.query.get('yearly') in ('1', 'true', 'True')
        try:
            res = convert_calendar_preview(cal, y, m, d, lp, today, yearly_rule=yr)
        except (TypeError, ValueError) as exc:
            return web.json_response({'ok': False, 'error': str(exc) or '日期参数无效'}, status=400)
        return web.json_response(res)

    async def post_countdown(request):
        body = await body_of(request)
        try:
            item = countdowns.upsert(body)
        except LookupError as exc:
            return web.json_response({'ok': False, 'error': str(exc)}, status=404)
        except (ValueError, OverflowError) as exc:
            return web.json_response({'ok': False, 'error': str(exc)}, status=400)
        except OSError:
            return web.json_response({'ok': False, 'error': '保存失败，请稍后重试'}, status=503)
        _forget_state()
        return web.json_response({'ok': True, 'item': item, 'seq': countdowns.version})

    async def post_countdown_pin(request):
        body = await body_of(request)
        try:
            item = countdowns.set_pin(body.get('id'), body.get('pinned'))
        except LookupError as exc:
            return web.json_response({'ok': False, 'error': str(exc)}, status=404)
        except ValueError as exc:
            return web.json_response({'ok': False, 'error': str(exc)}, status=400)
        except OSError:
            return web.json_response({'ok': False, 'error': '保存失败，请稍后重试'}, status=503)
        _forget_state()
        return web.json_response({'ok': True, 'item': item, 'seq': countdowns.version})

    async def post_countdown_delete(request):
        body = await body_of(request)
        if body.get('clear_expired') is True:
            try:
                removed_count = countdowns.clear_expired(dt.datetime.now(LOCAL_TZ).date())
            except OSError:
                return web.json_response({'ok': False, 'error': '清理失败，请稍后重试'}, status=503)
            _forget_state()
            return web.json_response({'ok': True, 'cleared': removed_count, 'seq': countdowns.version})
        try:
            removed = countdowns.remove(body.get('id'))
        except LookupError as exc:
            return web.json_response({'ok': False, 'error': str(exc)}, status=404)
        except ValueError as exc:
            return web.json_response({'ok': False, 'error': str(exc)}, status=400)
        except OSError:
            return web.json_response({'ok': False, 'error': '保存失败，请稍后重试'}, status=503)
        _forget_state()
        return web.json_response({'ok': True, 'removed': removed, 'seq': countdowns.version})

    async def post_countdown_tool(request):
        """小麦语音桥接：增删查置顶与打开倒数日页面（不含法定节假日，只管家里自己的日子）。"""
        internal(request)
        body = await body_of(request)
        act = str(body.get('action') or 'list').strip().lower()
        want_open = bool(body.get('open_ui')) or act in ('open', 'open_ui', 'show')
        today = dt.datetime.now(LOCAL_TZ).date()
        try:
            if act in ('close', 'hide', 'back', 'exit'):
                countdowns.trigger_close_ui()
                _forget_state()
                return web.json_response({'ok': True, 'close_ui': True, 'text': '好的，已关闭倒数日页面回到主页。'})

            if act in ('open', 'open_ui', 'show'):
                countdowns.trigger_open_ui()
                _forget_state()
                top = countdowns.state_summary(today).get('top')
                tail = f'最近一条是{_cd_spoken_desc(top)}。' if top else '目前还没有添加倒数日，可以在屏幕上点击新建。'
                return web.json_response({'ok': True, 'open_ui': True, 'text': f'好的，已在屏幕上打开倒数日页面。{tail}'})

            if act in ('list', 'query', 'check', 'get'):
                if want_open:
                    countdowns.trigger_open_ui()
                    _forget_state()
                items = countdowns.list_enriched(today)
                kw = ' '.join(str(body.get('keyword') or body.get('title') or '').split())
                if not items:
                    return web.json_response({'ok': True, 'text': '家里目前还没有添加倒数日或纪念日，可以对我说“帮我记个倒数日”'})
                if kw:
                    cat_alias = {'生日': 'birthday', '考试': 'exam', '纪念日': 'anniv', '正数日': 'countup'}
                    hits = [e for e in items if kw in e['title'] or (e['who'] and kw in e['who'])
                            or (cat_alias.get(kw) and (e['category'] == cat_alias[kw] or e['kind'] == cat_alias[kw]))] or _cd_find(items, kw)
                    if hits:
                        return web.json_response({'ok': True, 'text': '；'.join(_cd_spoken_desc(e) for e in hits[:5])})
                    names = '、'.join(f'「{e["title"]}」' for e in items[:5])
                    return web.json_response({'ok': True, 'text': f'家里还没有记「{kw}」；目前记着的有：{names}'})
                active = [e for e in items if e['kind'] == 'countup' or e['days'] >= 0] or items
                desc = '；'.join(_cd_spoken_desc(e) for e in active[:5])
                more = f'；一共 {len(items)} 条，可以在屏幕倒数日页面查看全部' if len(items) > 5 else ''
                return web.json_response({'ok': True, 'text': f'家里记着的日子：{desc}{more}'})

            if act in ('add', 'create', 'set', 'update', 'edit', 'modify'):
                title = ' '.join(str(body.get('title') or body.get('keyword') or '').split())
                kw_match = ' '.join(str(body.get('keyword') or '').split())
                if not title:
                    return web.json_response({'ok': False, 'text': '要记什么日子呢？请告诉我名称和日期'})
                existing_items = countdowns.list_enriched(today)
                matched_existing = next((e for e in existing_items if e['title'] == title), None)
                if matched_existing is None and act in ('update', 'edit', 'modify') and kw_match:
                    sub_hits = [e for e in existing_items if kw_match in e['title']]
                    if len(sub_hits) == 1:
                        matched_existing = sub_hits[0]
                        if not body.get('title'):
                            title = matched_existing['title']
                raw_kind = str(body.get('kind') or '').strip().lower()
                cal_hint = str(body.get('calendar') or '').strip().lower()
                lunar_txt = str(body.get('lunar_date') or body.get('lunar') or '').strip()
                lm, ld, lp = body.get('lunar_month'), body.get('lunar_day'), bool(body.get('lunar_leap'))
                is_lunar = (raw_kind == 'yearly_lunar' or cal_hint == 'lunar' or bool(lunar_txt) or (lm is not None and ld is not None))
                cat_guess = _infer_cd_cat(title, raw_kind or 'once')
                if not raw_kind or raw_kind not in CD_KINDS:
                    if is_lunar:
                        raw_kind = 'yearly_lunar'
                    elif body.get('repeat') or (cat_guess in ('birthday', 'anniv') and not re.search(r'\d{4}', str(body.get('date') or ''))):
                        raw_kind = 'yearly_solar'
                    else:
                        raw_kind = 'once'
                payload = {
                    'title': title,
                    'kind': raw_kind,
                    'category': body.get('category') or (matched_existing['category'] if matched_existing else cat_guess),
                    'who': _who_of(body.get('who')) or str(body.get('who') or '').strip()[:8] or (matched_existing['who'] if matched_existing else ''),
                    'pinned': bool(body['pinned']) if 'pinned' in body and body['pinned'] is not None else (matched_existing['pinned'] if matched_existing else False),
                    'start_year': body.get('start_year') if body.get('start_year') is not None else (matched_existing['start_year'] if matched_existing else None),
                }
                if matched_existing is not None:
                    payload['id'] = matched_existing['id']
                def _cd_int(val, is_lunar_month=False):
                    if isinstance(val, bool):
                        raise ValueError('没听清具体月日数字，请再说一遍')
                    if type(val) is int:
                        return val
                    if isinstance(val, float):
                        if math.isfinite(val) and val.is_integer():
                            return int(val)
                        raise ValueError('没听清具体月日数字，请再说一遍')
                    s_v = str(val or '').strip().rstrip('月日号')
                    if is_lunar_month and s_v in ('正', '元'):
                        return 1
                    if is_lunar_month and s_v == '冬':
                        return 11
                    if is_lunar_month and s_v == '腊':
                        return 12
                    n_v = _parse_cn_num(s_v)
                    if n_v is not None:
                        return n_v
                    raise ValueError('没听清具体月日数字，请再说一遍')

                if raw_kind == 'yearly_lunar':
                    if lm is None or ld is None:
                        lm, ld, lp = parse_lunar_spec(lunar_txt or body.get('date') or '')
                    payload.update(lunar_month=_cd_int(lm, is_lunar_month=True), lunar_day=_cd_int(ld), lunar_leap=bool(lp))
                elif raw_kind == 'yearly_solar':
                    m_v, d_v = body.get('month'), body.get('day')
                    if m_v is None or d_v is None:
                        sd = _parse_voice_solar(body.get('date'), today)
                        if sd is None:
                            return web.json_response({'ok': False, 'text': '没听清公历几月几日，请再说一下日期'})
                        m_v, d_v = sd.month, sd.day
                        m_yr = re.search(r'(\d{4})', str(body.get('date') or ''))
                        if m_yr and not payload.get('start_year') and int(m_yr.group(1)) < today.year:
                            payload['start_year'] = int(m_yr.group(1))
                    payload.update(month=_cd_int(m_v), day=_cd_int(d_v))
                else:
                    raw_d = str(body.get('date') or '').strip()
                    if is_lunar and not re.fullmatch(r'\d{4}-\d{1,2}-\d{1,2}', raw_d):
                        if lm is None or ld is None:
                            lm, ld, lp = parse_lunar_spec(lunar_txt or raw_d)
                        sd, _ = _next_lunar_occ(today, _cd_int(lm, is_lunar_month=True), _cd_int(ld), bool(lp))
                    else:
                        sd = _parse_voice_solar(body.get('date') or ('今天' if raw_kind == 'countup' else ''), today, prefer_past=(raw_kind == 'countup'))
                    if sd is None:
                        return web.json_response({'ok': False, 'text': '没听清具体哪一天，请说清楚年月日'})
                    payload['date'] = sd.isoformat()
                saved = countdowns.upsert(payload)
                if want_open:
                    countdowns.trigger_open_ui()
                _forget_state()
                pin_s = '，并已置顶到主页' if saved.get('pinned') else ''
                verb = '更新' if matched_existing is not None else '记下'
                return web.json_response({'ok': True, 'item': saved, 'updated': matched_existing is not None, 'text': f'好的，已{verb}{_cd_spoken_desc(saved)}{pin_s}'})

            if act in ('delete', 'remove', 'cancel'):
                items = countdowns.list_enriched(today)
                if not items:
                    return web.json_response({'ok': False, 'text': '家里现在没有倒数日记录'})
                cid = str(body.get('id') or '').strip()
                kw = ' '.join(str(body.get('keyword') or body.get('title') or '').split())
                if cid and re.fullmatch(r'[0-9a-f]{12}', cid):
                    hits = [e for e in items if e['id'] == cid]
                elif kw:
                    hits = _cd_find(items, kw)
                else:
                    hits = items if len(items) == 1 else []
                if len(hits) != 1:
                    names = '、'.join(f'「{e["title"]}」' for e in items[:6])
                    return web.json_response({'ok': False, 'text': f'要删除哪一条倒数日？目前有：{names}'})
                removed = countdowns.remove(hits[0]['id'])
                _forget_state()
                return web.json_response({'ok': True, 'text': f'已删除倒数日「{removed["title"]}」'})

            if act in ('pin', 'unpin'):
                items = countdowns.list_enriched(today)
                if not items:
                    return web.json_response({'ok': False, 'text': '家里现在没有倒数日记录'})
                kw = ' '.join(str(body.get('keyword') or body.get('title') or '').split())
                exact = [e for e in items if kw and e['title'] == kw]
                hits = exact if len(exact) == 1 else ([e for e in items if kw in e['title']] if kw else (items if len(items) == 1 else []))
                if len(hits) != 1:
                    names = '、'.join(f'「{e["title"]}」' for e in items[:6])
                    return web.json_response({'ok': False, 'text': f'要把哪一条置顶到主页？目前有：{names}'})
                want_pin = (act == 'pin') and (body.get('pinned') is not False)
                updated = countdowns.set_pin(hits[0]['id'], want_pin)
                if want_open:
                    countdowns.trigger_open_ui()
                _forget_state()
                return web.json_response({'ok': True, 'text': f'已将「{updated["title"]}」{"置顶到屏幕主页" if want_pin else "取消主页置顶"}'})
        except (ValueError, OverflowError, LookupError) as exc:
            return web.json_response({'ok': False, 'text': str(exc)})
        except OSError:
            return web.json_response({'ok': False, 'text': '倒数日保存失败，请稍后再试'})
        return web.json_response({'ok': False, 'text': '不支持的倒数日操作'}, status=400)


    async def _keepalive_304(_req, resp):
        if resp.status == 304:
            resp.headers['Content-Length'] = '0'

    async def lifecycle(app_):
        app_loop[0] = asyncio.get_running_loop()
        _ckw = ({'connector': aiohttp.TCPConnector(ssl=_get_ssl_ctx(), limit=16, ttl_dns_cache=300)}
                if aiohttp.ClientSession is _ORIG_CLIENT_SESSION else {})
        app_[SESSION] = aiohttp.ClientSession(trust_env=False, **_ckw)
        desk_timer.restore_on_start()
        keepalive_task = None
        if inbox.path == Path('/var/lib/thinksmart-home/messages.json'):
            async def _timer_screen_keepalive():
                while True:
                    await asyncio.sleep(15.0)
                    if desk_timer.phase in ('running', 'done'):
                        _poke_home_display()
            keepalive_task = asyncio.create_task(_timer_screen_keepalive())
        remind_task = None
        weather_warm_task = None
        if inbox.path == Path('/var/lib/thinksmart-home/messages.json'):
            async def _reminder_loop():
                while True:
                    with contextlib.suppress(Exception):
                        await _fire_reminders()
                    await asyncio.sleep(10.0)
            remind_task = asyncio.create_task(_reminder_loop())

            async def _weather_warm_loop():
                await asyncio.sleep(0.4)
                while True:
                    with contextlib.suppress(Exception):
                        cfg_w = load_config()
                        await weather.get_detail_with_seq(app_[SESSION], city=cfg_w['city'])
                        for ec in (cfg_w.get('extra_cities') or [])[:2]:
                            if _city_ready(weather.detail_map.get(ec), time.monotonic(), dt.datetime.now(LOCAL_TZ).hour):
                                continue
                            await asyncio.sleep(1.5)
                            await weather.get_detail_with_seq(app_[SESSION], city=ec)
                    with contextlib.suppress(Exception):
                        _retry_transcripts()
                    await asyncio.sleep(600.0)
            weather_warm_task = asyncio.create_task(_weather_warm_loop())
        try:
            yield
        finally:
            app_loop[0] = None
            _cancel_focus_amb()
            for t in ([x for x in (keepalive_task, remind_task, weather_warm_task) if x is not None]
                      + list(transcribe_tasks) + list(bg_tasks) + list(desk_timer._alarm_tasks)):
                t.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await t
            desk_timer.shutdown()
            clip_player.stop()
            with contextlib.suppress(Exception):
                await voice_recorder.cancel()
            with contextlib.suppress(Exception):
                await _unduck_home_audio_if_idle()
            await app_[SESSION].close()

    app.on_response_prepare.append(_keepalive_304)
    app.cleanup_ctx.append(lifecycle)
    app.router.add_get('/', static_file('index.html', 'text/html', {'Content-Security-Policy': csp}))
    app.router.add_get('/apps.json', static_file('apps.json', 'application/json'))
    app.router.add_get('/gallery.js', static_file('gallery.js', 'application/javascript'))
    app.router.add_get('/spectrum.js', static_file('spectrum.js', 'application/javascript'))
    app.router.add_get('/spectrum.css', static_file('spectrum.css', 'text/css'))
    app.router.add_get('/buddy.js', static_file('buddy.js', 'application/javascript'))
    app.router.add_get('/wx/{name}.webp', get_wx_photo)
    app.router.add_get('/api/home/state', get_state)
    app.router.add_get('/api/home/config', get_home_config)
    app.router.add_post('/api/home/config', post_home_config)
    app.router.add_get('/api/home/cities/search', get_cities_search)
    app.router.add_get('/api/home/weather', get_weather)
    app.router.add_get('/api/home/weather/detail', get_weather_detail)
    app.router.add_get('/api/home/calendar', get_calendar)
    app.router.add_get('/api/home/music/lyrics', get_music_lyrics)
    app.router.add_post('/api/home/music', post_music)
    app.router.add_post('/api/home/sleep', post_sleep)
    app.router.add_get('/api/home/sleepmode', sleepmode_api)
    app.router.add_post('/api/home/sleepmode', sleepmode_api)
    app.router.add_post('/api/home/study', post_study)
    app.router.add_post('/api/home/focus', post_focus)
    app.router.add_get('/api/home/timer', timer_api)
    app.router.add_post('/api/home/timer', timer_api)
    app.router.add_get('/api/home/alarms', alarms_api)
    app.router.add_post('/api/home/alarms', alarms_api)
    app.router.add_get('/api/home/inbox', get_inbox)
    app.router.add_post('/api/home/inbox/ack', post_ack)
    app.router.add_get('/api/home/messages', get_messages)
    app.router.add_post('/api/home/messages', post_message)
    app.router.add_post('/api/home/messages/voice', post_message_voice)
    app.router.add_get('/api/home/messages/audio/{id}', get_message_audio)
    app.router.add_post('/api/home/messages/play', post_message_play)
    app.router.add_post('/api/home/messages/ack_phone', post_message_ack_phone)
    app.router.add_post('/api/home/messages/reply', post_screen_reply)
    app.router.add_post('/api/home/messages/family', post_message_family)
    app.router.add_post('/api/home/messages/quick', post_message_quick)
    app.router.add_post('/api/home/messages/cancel', post_message_cancel)
    app.router.add_post('/api/home/messages/recall', post_message_recall)
    app.router.add_post('/api/home/messages/delete', post_message_delete)
    app.router.add_post('/api/home/messages/tool', post_message_tool)
    app.router.add_post('/api/home/voice_reply', post_voice_reply)
    # 2026-11-20 Claude: 重力感应原始读数（x/y/z，1g ≈ 512），读不到回 sensor:false
    def _read_accel_sync():
        acc = _accel_dir()
        if acc is None:
            return None
        now_m = time.monotonic()
        use_ttl = not os.environ.get('HOME_IIO_DIR')
        if use_ttl and _ACCEL_CACHE.get('sample_dir') == acc and _ACCEL_CACHE.get('sample') is not None and (now_m - _ACCEL_CACHE.get('sample_at', 0.0)) < 0.10:
            return _ACCEL_CACHE['sample']
        try:
            xyz = tuple(int((acc / f'in_accel_{a}_raw').read_text().strip()) for a in ('x', 'y', 'z'))
            _ACCEL_CACHE['sample'] = xyz
            _ACCEL_CACHE['sample_dir'] = acc
            _ACCEL_CACHE['sample_at'] = now_m
            return xyz
        except (OSError, ValueError):
            _ACCEL_CACHE['dir'] = None
            _ACCEL_CACHE['checked'] = 0.0
            _ACCEL_CACHE['sample'] = None
            _ACCEL_CACHE['sample_dir'] = None
            return None

    async def get_orient(request):
        acc = _ACCEL_CACHE.get('dir')
        now_m = time.monotonic()
        if (not os.environ.get('HOME_IIO_DIR') and acc is not None
                and _ACCEL_CACHE.get('sample_dir') == acc
                and _ACCEL_CACHE.get('sample') is not None
                and (now_m - _ACCEL_CACHE.get('sample_at', 0.0)) < 0.10):
            xyz = _ACCEL_CACHE['sample']
        else:
            xyz = await asyncio.get_running_loop().run_in_executor(None, _read_accel_sync)
        if xyz is not None:
            x, y, z = xyz
            etag = f'"{(x + 8) >> 4}:{(y + 8) >> 4}:{(z + 8) >> 4}"'
            if request.headers.get('If-None-Match') == etag:
                return web.Response(status=304, headers={'ETag': etag, 'Cache-Control': 'no-store'})
            return web.json_response(
                {'ok': True, 'sensor': True, 'x': x, 'y': y, 'z': z},
                headers={'ETag': etag, 'Cache-Control': 'no-store'},
            )
        return web.json_response({'ok': True, 'sensor': False})
    app.router.add_get('/api/home/orient', get_orient)
    app.router.add_get('/api/home/countdowns', get_countdowns)
    app.router.add_post('/api/home/countdowns', post_countdown)
    app.router.add_get('/api/home/countdowns/convert', get_countdown_convert)
    app.router.add_post('/api/home/countdowns/pin', post_countdown_pin)
    app.router.add_post('/api/home/countdowns/delete', post_countdown_delete)
    app.router.add_post('/api/home/countdowns/tool', post_countdown_tool)

    # ---- Digital Photo Frame APIs (shared storage via thinksmart_photos) ----
    async def get_photos_playback(request):
        if not _plg_on('photos'):
            return _plg_off_resp('电子相框插件已关闭')
        if _ts_photos is None:
            return web.json_response({'ok': False, 'error': '电子相框模块未安装', 'photos': [], 'albums': []}, status=503)
        alb = (request.query.get('album') or '').strip()[:32]
        res = await _io(lambda: _ts_photos.list_playback(STATE, album_override=alb))
        return web.json_response(res, headers={'Cache-Control': 'no-cache'})

    async def get_photo_file(request):
        if not _plg_on('photos') or _ts_photos is None:
            raise web.HTTPNotFound()
        pid = request.match_info.get('id', '')
        thumb = request.query.get('thumb') == '1' or request.query.get('size') == 'thumb'
        local_fp = _ts_photos.resolve_photo_file(pid, thumb=thumb, home_state=STATE)
        inm = request.headers.get('If-None-Match')
        if local_fp is not None and inm:
            try:
                st_fp = local_fp.stat()
                loc_etag = f'"{st_fp.st_mtime_ns:x}-{st_fp.st_size:x}"'
                if etag_matches(inm, loc_etag):
                    return web.Response(status=304, headers={'ETag': loc_etag, 'Cache-Control': 'public, max-age=86400, immutable'})
            except OSError:
                pass
        runner = _io if local_fp is not None else _photo_io
        try:
            loaded = await runner(lambda: _ts_photos.load_photo_media(pid, thumb=thumb, home_state=STATE))
        except _ts_photos.PhotoError as e:
            return web.Response(status=e.status, text=e.message)
        except Exception:
            return web.Response(status=502, text='NAS 照片暂时无法读取')
        if loaded is None:
            raise web.HTTPNotFound()
        raw, etag, meta, is_remote = loaded
        cc = 'public, max-age=600' if is_remote else 'public, max-age=86400, immutable'
        if etag_matches(request.headers.get('If-None-Match'), etag):
            return web.Response(status=304, headers={'ETag': etag, 'Cache-Control': cc})
        hdrs = {
            'ETag': etag,
            'Cache-Control': cc,
            'X-Content-Type-Options': 'nosniff',
        }
        if meta:
            if meta.get('w'):
                hdrs['X-Photo-W'] = str(meta['w'])
            if meta.get('h'):
                hdrs['X-Photo-H'] = str(meta['h'])
            if meta.get('orientation'):
                hdrs['X-Photo-Ori'] = str(meta['orientation'])
            if meta.get('bg_color'):
                hdrs['X-Photo-Bg'] = str(meta['bg_color'])
            if meta.get('taken_at'):
                hdrs['X-Photo-Taken'] = str(meta['taken_at'])
        return web.Response(body=raw, content_type='image/webp', headers=hdrs)

    async def post_photo_prefetch(request):
        if not _plg_on('photos'):
            return _plg_off_resp('电子相框插件已关闭')
        if _ts_photos is None:
            return web.json_response({'ok': False, 'error': '电子相框模块未安装'}, status=503)
        body = await body_of(request, 8192)
        raw_ids = body.get('ids') if isinstance(body.get('ids'), list) else []
        wait_first = bool(body.get('wait_first', False))
        runner = _photo_io if wait_first else _io
        try:
            res = await runner(lambda: _ts_photos.prefetch_photos(raw_ids, home_state=STATE, wait_first=wait_first))
        except _ts_photos.PhotoError as e:
            return web.json_response({'ok': False, 'error': e.message}, status=e.status)
        except Exception as e:
            return web.json_response({'ok': False, 'error': str(e)}, status=500)
        return web.json_response(res, headers={'Cache-Control': 'no-cache'})

    async def post_photo_favorite(request):
        if not _plg_on('photos'):
            return _plg_off_resp('电子相框插件已关闭')
        if _ts_photos is None:
            return web.json_response({'ok': False, 'error': '电子相框模块未安装'}, status=503)
        body = await body_of(request, 2048)
        pid = str(body.get('id') or '').strip().lower()
        fav = bool(body.get('favorite', True))
        try:
            res = await _io(lambda: _ts_photos.update_photos([pid], {'favorite': fav}, home_state=STATE))
        except _ts_photos.PhotoError as e:
            return web.json_response({'ok': False, 'error': e.message}, status=e.status)
        _forget_state()
        return web.json_response({'ok': True, 'id': pid, 'favorite': fav, 'rev': res.get('rev')})

    async def post_photo_hide(request):
        if not _plg_on('photos'):
            return _plg_off_resp('电子相框插件已关闭')
        if _ts_photos is None:
            return web.json_response({'ok': False, 'error': '电子相框模块未安装'}, status=503)
        body = await body_of(request, 2048)
        pid = str(body.get('id') or '').strip().lower()
        hid = bool(body.get('hidden', True))
        try:
            res = await _io(lambda: _ts_photos.update_photos([pid], {'hidden': hid}, home_state=STATE))
        except _ts_photos.PhotoError as e:
            return web.json_response({'ok': False, 'error': e.message}, status=e.status)
        _forget_state()
        return web.json_response({'ok': True, 'id': pid, 'hidden': hid, 'rev': res.get('rev')})

    async def post_photo_settings(request):
        if not _plg_on('photos'):
            return _plg_off_resp('电子相框插件已关闭')
        if _ts_photos is None:
            return web.json_response({'ok': False, 'error': '电子相框模块未安装'}, status=503)
        body = await body_of(request, 4096)
        try:
            res = await _io(lambda: _ts_photos.update_settings(body, home_state=STATE))
        except _ts_photos.PhotoError as e:
            return web.json_response({'ok': False, 'error': e.message}, status=e.status)
        _forget_state()
        return web.json_response({'ok': True, 'settings': res.get('settings'), 'rev': res.get('rev')})

    async def post_photo_tool(request):
        internal(request)
        if not _plg_on('photos'):
            return web.json_response({'ok': False, 'disabled': True, 'text': '电子相框插件已在「设置 → 插件中心」关闭，如需使用请先在设置或管理后台重新开启。'})
        if _ts_photos is None:
            return web.json_response({'ok': False, 'text': '电子相框模块还没有安装'})
        body = await body_of(request, 4096)
        raw_act = str(body.get('action') or 'open').strip().lower()
        act_map = {
            '打开': 'open', '开始': 'open', '播放': 'open', '看照片': 'open', '电子相框': 'open', '相框': 'open',
            '关闭': 'close', '退出': 'close', '返回': 'close', '关掉': 'close',
            '下一张': 'next', '换一张': 'next', '切换': 'next', '下张': 'next',
            '上一张': 'prev', '上张': 'prev', '前一张': 'prev',
            '暂停': 'pause', '停一下': 'pause', '定格': 'pause',
            '继续': 'resume', '继续播放': 'resume', '恢复': 'resume',
            '切换相册': 'album', '相册': 'album',
            '状态': 'status', '查询': 'status', '有几张': 'status',
        }
        act = act_map.get(raw_act, raw_act)
        alb_q = str(body.get('album') or '').strip()[:32]
        lib = await _io(lambda: _ts_photos.list_playback(STATE))
        vis_cnt = int(lib.get('total_visible') or 0)
        albums = lib.get('albums') or []

        if act == 'status':
            if vis_cnt <= 0:
                return web.json_response({'ok': True, 'text': '相框里还没有照片，可以在手机管理后台的电子相框页面上传照片。'})
            alb_names = '、'.join(a['name'] for a in albums if a.get('count', 0) > 0) or '家庭相册'
            return web.json_response({'ok': True, 'text': f'电子相框里共有 {vis_cnt} 张照片，包含相册：{alb_names}。'})

        chosen_album = str((lib.get('settings') or {}).get('active_album') or '') if act == 'open' else ''
        chosen_label = ''
        if act == 'album' or (act == 'open' and alb_q):
            alb_low = alb_q.lower()
            if alb_low in ('全部', '所有', 'all', ''):
                chosen_album = ''
                chosen_label = '全部照片'
            elif alb_low in ('收藏', '精选', '喜欢', '我的收藏', '__fav__', 'fav'):
                chosen_album = '__fav__'
                chosen_label = '精选收藏'
            else:
                match = next((a for a in albums if str(a['id']).lower() == alb_low or str(a['name']).lower() == alb_low), None)
                if match is None:
                    match = next((a for a in albums if alb_low in str(a['name']).lower()), None)
                if match is None:
                    avail = '、'.join(a['name'] for a in albums) or '家庭相册'
                    return web.json_response({'ok': False, 'text': f'没有找到叫「{alb_q}」的相册，目前有：{avail}。'})
                chosen_album = match['id']
                chosen_label = match['name']
            # Do not switch to an empty album: the choice is saved, the frame and the screensaver would stay without photos.
            if chosen_album and vis_cnt > 0:
                n_in = int(lib.get('favorite_count') or 0) if chosen_album == '__fav__' else int(match.get('count') or 0)
                if n_in <= 0:
                    return web.json_response({'ok': False, 'text': '还没有收藏的照片。看照片时点一下屏幕，再点收藏就有了。' if chosen_album == '__fav__'
                                              else f'「{chosen_label}」里还没有照片，先不切换。'})
            try:
                await _io(lambda: _ts_photos.update_settings({'active_album': chosen_album}, home_state=STATE))
            except _ts_photos.PhotoError as e:
                return web.json_response({'ok': False, 'text': e.message}, status=e.status)

        if act not in ('open', 'close', 'next', 'prev', 'pause', 'resume', 'album'):
            return web.json_response({'ok': False, 'text': f'不支持的相框操作：{raw_act}'}, status=400)
        if act in ('next', 'prev') and len(lib.get('photos') or []) < 2:
            return web.json_response({'ok': False, 'text': '现在放的相册里只有一张照片，没有可以换的。' if lib.get('photos') else '现在放的相册里还没有照片。'})

        photo_cmd_box['seq'] += 1
        photo_cmd_box['action'] = 'open' if act == 'album' else act
        photo_cmd_box['album'] = chosen_album
        photo_cmd_box['at'] = time.monotonic()
        _forget_state()

        if act == 'open':
            if vis_cnt <= 0:
                return web.json_response({'ok': True, 'text': '已打开电子相框，不过里面还没有照片，可以在管理后台上传。'})
            extra = f'，当前播放{chosen_label}' if chosen_label else ''
            return web.json_response({'ok': True, 'text': f'好的，已打开电子相框{extra}。'})
        if act == 'album':
            return web.json_response({'ok': True, 'text': f'好的，已切换到「{chosen_label}」并打开相框。'})
        if act == 'close':
            return web.json_response({'ok': True, 'text': '好的，已退出电子相框。'})
        if act == 'next':
            return web.json_response({'ok': True, 'text': '好的，已切换到下一张照片。'})
        if act == 'prev':
            return web.json_response({'ok': True, 'text': '好的，已切回上一张照片。'})
        if act == 'pause':
            return web.json_response({'ok': True, 'text': '好的，已暂停照片轮播。'})
        return web.json_response({'ok': True, 'text': '好的，继续轮播照片。'})

    nas_auto_task = {'t': None}

    async def _boot_nas_photo_sync(_app_inst):
        if _ts_photos is None or STATE != Path('/var/lib/thinksmart-home'):
            return
        async def _nas_loop():
            await asyncio.sleep(10.0)
            did_boot_opt = False
            last_nas_check = -600.0
            while True:
                if _plg_on('photos'):
                    if not did_boot_opt:
                        did_boot_opt = True
                        with contextlib.suppress(Exception):
                            opt = await _photo_bg_io(lambda: _ts_photos.optimize_existing_local_photos(STATE))
                            if opt.get('optimized'):
                                _forget_state()
                    with contextlib.suppress(Exception):
                        if await _photo_bg_io(lambda: _ts_photos.has_local_inbox_files(STATE)):
                            imp = await _photo_bg_io(lambda: _ts_photos.ingest_local_inbox(STATE))
                            if imp.get('imported'):
                                _forget_state()
                    now_m = time.monotonic()
                    if (now_m - last_nas_check) >= 600.0:
                        last_nas_check = now_m
                        with contextlib.suppress(Exception):
                            lib = await _photo_bg_io(lambda: _ts_photos.list_library(STATE, redact_nas=False))
                            nas = lib.get('nas') or {}
                            hrs = int(nas.get('auto_sync_hours') or 0)
                            if nas.get('enabled') and nas.get('host') and hrs > 0:
                                last_at = int(nas.get('last_sync_at') or 0)
                                interval_s = 1800 if nas.get('last_sync_ok') is False else (hrs * 3600)
                                if (time.time() - last_at) >= interval_s:
                                    await _photo_bg_io(lambda: _ts_photos.sync_nas_blocking(STATE))
                                    _forget_state()
                await asyncio.sleep(30.0)
        nas_auto_task['t'] = asyncio.create_task(_nas_loop())

    async def _stop_nas_photo_sync(_app_inst):
        t = nas_auto_task.get('t')
        if t is not None:
            t.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t

    app.on_startup.append(_boot_nas_photo_sync)
    app.on_cleanup.append(_stop_nas_photo_sync)

    async def post_photo_sync(request):
        internal(request)
        if not _plg_on('photos') or _ts_photos is None:
            return web.json_response({'ok': False, 'plugin_disabled': 'photos', 'error': '电子相框插件未开启'}, status=409)
        try:
            res = await _photo_bg_io(lambda: _ts_photos.sync_nas_blocking(STATE, prefetch_after=False))
            _forget_state()
            return web.json_response({
                'ok': bool(res.get('ok', True)) if isinstance(res, dict) else True,
                'added': int((res or {}).get('added', 0)) if isinstance(res, dict) else 0,
                'removed': int((res or {}).get('pruned', (res or {}).get('removed', 0))) if isinstance(res, dict) else 0,
                'total': int((res or {}).get('total', 0)) if isinstance(res, dict) else 0,
                'message': str((res or {}).get('message') or 'NAS 照片同步完成') if isinstance(res, dict) else 'NAS 照片同步完成',
            })
        except Exception as exc:
            st_err = int(getattr(exc, 'status', 502) or 502)
            if not (400 <= st_err < 600):
                st_err = 502
            err_txt = str(exc or '').strip()
            msg = err_txt if err_txt.startswith('NAS ') else f'NAS 同步失败：{err_txt}'
            out_err: dict[str, object] = {'ok': False, 'error': msg}
            if st_err == 409 and '正在同步' in err_txt:
                out_err['busy'] = True
            return web.json_response(out_err, status=st_err)

    app.router.add_get('/api/home/photos', get_photos_playback)
    app.router.add_get('/api/home/photos/file/{id}', get_photo_file)
    app.router.add_post('/api/home/photos/prefetch', post_photo_prefetch)
    app.router.add_post('/api/home/photos/favorite', post_photo_favorite)
    app.router.add_post('/api/home/photos/hide', post_photo_hide)
    app.router.add_post('/api/home/photos/settings', post_photo_settings)
    app.router.add_post('/api/home/photos/tool', post_photo_tool)
    app.router.add_post('/api/home/photos/sync', post_photo_sync)

    async def preflight(_request):
        return web.Response(status=204)

    for path in (
        '/api/home/inbox', '/api/home/inbox/ack', '/api/home/orient', '/api/home/messages/play',
        '/api/home/config', '/api/home/cities/search', '/api/home/state', '/api/home/weather', '/api/home/weather/detail', '/api/home/alarms',
        '/api/home/photos', '/api/home/photos/prefetch', '/api/home/photos/favorite', '/api/home/photos/hide', '/api/home/photos/settings',
    ):
        app.router.add_route('OPTIONS', path, preflight)
    return app


if __name__ == '__main__':
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO, format='%(levelname)s home: %(message)s')
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    web.run_app(make_app(), host='127.0.0.1', port=PORT, access_log=None, print=None, shutdown_timeout=5.0)
