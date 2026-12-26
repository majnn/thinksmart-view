"""Countdowns, alarms and reminders, all kept and rung on the device (the user's plan, 2026-11-03).

The model only understands what was said and calls a device tool (mcp.py) with the intent: a
duration, or a clock time with a date, a repeat rule, what it is about. The time point is worked out
here and given back for the model to repeat. (No local parsing of the words: rules miss phrasings and
set wrong alarms.)

One kind of entry for all three; the kind only decides what is shown and what happens when it is due.
Each keeps its next time ("at"), an optional snooze time hung on it, what it is about and a repeat
rule. One scheduler (app.py) rings whatever is due first. A one-off entry stays (without a next time)
for SNOOZE_WINDOW after it rang, so "再睡 10 分钟" can still find it, then goes; a repeating one gets
its next time written back.

A time-zone switch keeps clock times (the user's call, 2026-12-12: "国内设置 7 点，换成多伦多就是多伦多
7 点响"): a repeating entry rings at its clock time on the new clock, and so does a one-off set by
clock time, which keeps its date and clock time ("wall"); if the switch took the clock past it, it
rings the next time the clock shows that time. Countdowns ("20 分钟后") and snoozes stay that many
minutes away.

The device has no clock battery: until the system clock is synchronised nothing is judged due
(clock_synced). Due longer ago than LATE when first seen means the device was off (or the client
down): under CATCH_UP it rings once, saying which one was missed; older is only noted as missed.

Saved on every change (create, delete, snooze, rung) with a temporary file, fsync and rename: the
device is often unplugged without shutting down, and a file written in place has come back as zeros.
"""
import calendar
import datetime
import json
import logging
import math
import os
import pathlib
import re
import sys
import threading
import time
from zoneinfo import ZoneInfo

for _tz_dir in (
    '/usr/local/bin',
    str(pathlib.Path(__file__).resolve().parents[2] / 'system' / 'bin'),
):
    if os.path.isdir(_tz_dir) and _tz_dir not in sys.path:
        sys.path.append(_tz_dir)   # 放最后：/usr/local/bin 里那一堆 .py 不该挡在别的模块前面

try:
    import thinksmart_tz as _tz_mod
except ImportError:
    _tz_mod = None

import numpy as np

from . import opus, plugins as _plugins, workdays
from .audio import OUT_RATE

log = logging.getLogger(__name__)

DIR = pathlib.Path.home() / '.local' / 'share' / 'thinksmart-client' / 'alarms'
TIMESYNC = pathlib.Path('/run/systemd/timesync/synchronized')   # systemd-timesyncd, removed at every boot
_DEFAULT_TIMESYNC = TIMESYNC
_SYNC_MEMO = [0.0, False]
_INIT_LOCAL_TZ = _tz_mod.get_local_tz() if _tz_mod is not None else ZoneInfo('Asia/Shanghai')
LOCAL_TZ = _INIT_LOCAL_TZ


def _local_tz():
    if LOCAL_TZ is not _INIT_LOCAL_TZ:
        return LOCAL_TZ
    return _tz_mod.get_local_tz() if _tz_mod is not None else LOCAL_TZ


def _tz_key(tz=None):
    tz_obj = _local_tz() if tz is None else tz
    if _tz_mod is not None:
        return _tz_mod.tz_key(tz_obj)
    return getattr(tz_obj, 'key', None) or str(tz_obj)


def _is_china_tz(tz=None):
    tz_obj = _local_tz() if tz is None else tz
    if _tz_mod is not None:
        return _tz_mod.is_china_timezone(tz_obj)
    return _tz_key(tz_obj) in ('Asia/Shanghai', 'Asia/Chongqing', 'Asia/Harbin', 'Asia/Urumqi', 'Asia/Kashgar', 'PRC')


def _local_dt(ts):
    return datetime.datetime.fromtimestamp(ts, tz=_local_tz())


def _make_local_dt(day, h, m, tz):
    cand = datetime.datetime(day.year, day.month, day.day, h, m, fold=0, tzinfo=tz)
    try:
        return cand.astimezone(datetime.timezone.utc).astimezone(tz)
    except (AttributeError, TypeError, ValueError, OverflowError):
        return cand


def _finite_num(val, name='数值'):
    if isinstance(val, bool):
        raise ValueError(f'{name}不能是布尔值')
    try:
        f = float(val)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f'{name}必须是数字') from None
    if not math.isfinite(f):
        raise ValueError(f'{name}不能是无穷大或 NaN')
    return f


def _valid_ts(val):
    return val is None or (isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val))

KINDS = {'timer': '倒计时', 'alarm': '闹钟', 'reminder': '提醒'}
REPEATS = ('daily', 'workdays', 'weekly', 'monthly')
MAX_ITEMS = 100
MAX_MISSED = 20
MISSED_DAYS = 7
LATE = 60                 # seconds: due longer ago than this when seen means it was missed
CATCH_UP = 3600           # missed by less than this (device off): ring once on start, saying so
RING_SECONDS = 600        # an alarm or countdown nobody stops: give up after 10 minutes, noted as missed
REMINDER_SECONDS = 180    # a reminder: chime + its words over and over for 3 minutes, then noted as missed
REMINDER_PAUSE = 5        # seconds between those rounds
SNOOZE_WINDOW = 900       # "再睡" finds an entry ringing or rung this recently
SNOOZE_MINUTES = 10
MED_PREFIX = '吃药提醒 · '   # the medicine reminders the home service keeps here
MED_AGAIN = 600           # a medicine reminder nobody stopped rings once more after this long
MAX_AHEAD = 366 * 86400   # nothing further ahead than a year
TIME = re.compile(r'^([01]?\d|2[0-3]):([0-5]\d)$')
WALL = re.compile(r'^(\d{4}-\d{2}-\d{2})T((?:[01]\d|2[0-3]):[0-5]\d)$')   # a one-off's date and clock time
WEEKDAY = '一二三四五六日'


def clock_synced():
    """The system clock has been set from the network since this boot. Only read, never set."""
    if TIMESYNC is _DEFAULT_TIMESYNC:
        now_m = time.monotonic()
        ttl = 30.0 if _SYNC_MEMO[1] else 2.0
        if _SYNC_MEMO[0] > 0.0 and (now_m - _SYNC_MEMO[0]) < ttl:
            return _SYNC_MEMO[1]
        val = TIMESYNC.exists() if TIMESYNC.parent.exists() else True
        _SYNC_MEMO[0] = now_m
        _SYNC_MEMO[1] = val
        return val
    if TIMESYNC.parent.exists():
        return TIMESYNC.exists()
    return True   # no timesyncd (a desktop under test, another time daemon): trust the clock


def write_atomic(path, data):
    """Replace path with data so that a power cut leaves either the old file or the new one."""
    if path.is_symlink():
        raise OSError(f'refusing to overwrite symlink: {path}')
    path.parent.mkdir(parents=True, exist_ok=True)
    import tempfile
    fd, tmp_s = tempfile.mkstemp(dir=str(path.parent), prefix=f'.{path.name}.', suffix='.tmp')
    tmp = pathlib.Path(tmp_s)
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if path.is_symlink():
            raise OSError(f'refusing to overwrite symlink: {path}')
        os.replace(tmp, path)
        tmp = None
    finally:
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
    try:
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)   # the rename itself
        finally:
            os.close(fd)
    except OSError:
        pass


# ---- repeat rules and time points ----

def _strict_int(v, err_msg):
    if isinstance(v, bool):
        raise ValueError(err_msg)
    if isinstance(v, int):
        return v
    if isinstance(v, float):
        if not v.is_integer():
            raise ValueError(err_msg)
        return int(v)
    if isinstance(v, str):
        s = v.strip()
        if s and (s.isdigit() or (s[0] in '+-' and s[1:].isdigit())):
            return int(s)
    raise ValueError(err_msg)


def normalize_repeat(rule):
    """None, or {'type': 'daily'|'workdays'} / {'type': 'weekly', 'days': [1-7]} / {'type': 'monthly', 'day': 1-31}.
    'workdays' goes by the national holiday schedule (workdays.py). Raises ValueError."""
    if rule is None or rule == '' or rule == {}:
        return None
    if isinstance(rule, str):
        s = rule.strip()
        if not s:
            return None
        rule = {'type': s}
    elif not isinstance(rule, dict):
        raise ValueError(f'不认识的循环方式：{rule}')
    kind = rule.get('type')
    if isinstance(kind, str):
        kind = kind.strip()
    if kind in ('daily', 'workdays'):
        return {'type': kind}
    if kind == 'weekly':
        raw_days = rule.get('days')
        if not isinstance(raw_days, (list, tuple, set)) or not raw_days:
            raise ValueError('每周循环要说是周几（1 是周一，7 是周日）')
        days = sorted({_strict_int(d, '每周循环要说是周几（1 是周一，7 是周日）') for d in raw_days})
        if not days or any(d < 1 or d > 7 for d in days):
            raise ValueError('每周循环要说是周几（1 是周一，7 是周日）')
        return {'type': 'weekly', 'days': days}
    if kind == 'monthly':
        raw_day = rule.get('day')
        if raw_day is None or raw_day == '':
            raise ValueError('每月循环要说是几号（1 到 31）')
        day = _strict_int(raw_day, '每月循环要说是几号（1 到 31）')
        if not 1 <= day <= 31:
            raise ValueError('每月循环要说是几号（1 到 31）')
        return {'type': 'monthly', 'day': day}
    raise ValueError(f'不认识的循环方式：{kind}')


def parse_time(hhmm):
    m = TIME.match(str(hhmm or '').strip())
    if not m:
        raise ValueError('时间要是 24 小时制的 HH:MM，比如 07:00、19:30')
    return int(m.group(1)), int(m.group(2))


def _on_day(rule, date, tz=None):
    kind = rule['type']
    if kind == 'daily':
        return True
    if kind == 'workdays':
        return workdays.is_workday(date, china_schedule=_is_china_tz(tz))
    if kind == 'weekly':
        return date.isoweekday() in rule['days']
    return False


def next_time(rule, hhmm, after):
    """The first time after `after` (a datetime) that the rule rings at hhmm. A monthly day the month
    doesn't have (31st, 29th of February) rings on that month's last day; 工作日 can skip a whole
    holiday (春节 9 days and the weekend beside it)."""
    h, m = parse_time(hhmm)
    tz = after.tzinfo or _local_tz()
    after_ts = after.timestamp()
    if rule['type'] == 'monthly':
        year, month = after.year, after.month
        for _ in range(14):
            day = min(rule['day'], calendar.monthrange(year, month)[1])
            t = _make_local_dt(datetime.date(year, month, day), h, m, tz)
            if t.timestamp() > after_ts:
                return t
            year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    else:
        for i in range(32):
            date = after.date() + datetime.timedelta(days=i)
            t = _make_local_dt(date, h, m, tz)
            if t.timestamp() > after_ts and _on_day(rule, date, tz=tz):
                return t
    raise ValueError('算不出下一次的时间')


def wall_of(at, hhmm):
    """The "wall" of a one-off set by clock time: its date on the device's clock and the clock time asked for."""
    h, m = parse_time(hhmm)
    return f'{_local_dt(at).date().isoformat()}T{h:02d}:{m:02d}'


def wall_at(wall, now, tz=None):
    """When a one-off set by clock time rings on the device's clock as it is now: its date and clock
    time there; if that has gone by already (a time-zone switch took the clock past it), the next time
    the clock shows that time. None if `wall` is not one."""
    m = WALL.match(str(wall or ''))
    if not m:
        return None
    tz = _local_tz() if tz is None else tz
    try:
        day = datetime.date.fromisoformat(m.group(1))
        h, mi = parse_time(m.group(2))
        t = _make_local_dt(day, h, mi, tz).timestamp()
        if t <= now:
            t = next_time({'type': 'daily'}, m.group(2), datetime.datetime.fromtimestamp(now, tz=tz)).timestamp()
    except (ValueError, OverflowError):
        return None
    return t


def plan(now, hours=None, minutes=None, seconds=None, time=None, date=None, days_from_today=None, repeat=None):
    """The first time point (epoch seconds) for what the model passed. now: epoch seconds.
    Raises ValueError with a sentence for the model."""
    now_dt = _local_dt(now)
    relative = [v for v in (hours, minutes, seconds) if v is not None]
    if relative:
        if time is not None or repeat:
            raise ValueError('相对时长（多久以后）和钟点、循环不能同时用')
        h_v = _finite_num(hours, '小时') if hours is not None else 0.0
        m_v = _finite_num(minutes, '分钟') if minutes is not None else 0.0
        s_v = _finite_num(seconds, '秒') if seconds is not None else 0.0
        total = h_v * 3600 + m_v * 60 + s_v
        if not math.isfinite(total) or total < 1:
            raise ValueError('时长要大于 0')
        at = now + total
        if not math.isfinite(at):
            raise ValueError('最多只能设一年以内的')
    elif time is not None:
        h, m = parse_time(time)
        if repeat:
            if date is not None or days_from_today is not None:
                raise ValueError('循环的闹钟不用传日期')
            return next_time(repeat, time, now_dt).timestamp()
        if date is not None:
            try:
                day = datetime.date.fromisoformat(str(date))
            except ValueError:
                raise ValueError('日期要是 YYYY-MM-DD') from None
        elif days_from_today is not None:
            if isinstance(days_from_today, bool):
                raise ValueError('天数必须是整数')
            try:
                d_off = int(days_from_today)
                day = now_dt.date() + datetime.timedelta(days=d_off)
            except (TypeError, ValueError, OverflowError):
                raise ValueError('最多只能设一年以内的') from None
        else:
            tz = _local_tz()
            day = now_dt.date()
            if _make_local_dt(day, h, m, tz).timestamp() <= now:
                day += datetime.timedelta(days=1)   # "7 点叫我" said after 7: tomorrow's
        try:
            tz = _local_tz()
            at = _make_local_dt(day, h, m, tz).timestamp()
        except (ValueError, OverflowError):
            raise ValueError('最多只能设一年以内的') from None
        if at <= now:
            raise ValueError(f'{day.month}月{day.day}日 {h:02d}:{m:02d} 已经过去了')
    else:
        raise ValueError('要么传多久以后（hours/minutes/seconds），要么传钟点 time')
    if at - now > MAX_AHEAD:
        raise ValueError('最多只能设一年以内的')
    return at


# ---- words for the page and the model ----

def describe_repeat(rule):
    if not rule:
        return ''
    kind = rule['type']
    if kind == 'daily':
        return '每天'
    if kind == 'workdays':
        return '工作日（放假不响，调休上班照响）' if _is_china_tz() else '工作日（周一至周五）'
    if kind == 'weekly':
        return '每周' + '、'.join(WEEKDAY[d - 1] for d in rule['days'])
    return f"每月 {rule['day']} 号" + ('（没有这一天的月份在最后一天）' if rule['day'] > 28 else '')


def describe_when(at, now):
    t, today = _local_dt(at), _local_dt(now).date()
    days = (t.date() - today).days
    day = {0: '今天', 1: '明天', 2: '后天'}.get(days)
    full = f'{t.month}月{t.day}日 星期{WEEKDAY[t.weekday()]}'
    return f'{day}（{full}）{t:%H:%M}' if day else f'{full} {t:%H:%M}'


def describe_in(at, now):
    s = max(0, round(at - now))
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    parts = [f'{d} 天'] * bool(d) + [f'{h} 小时'] * bool(h) + [f'{m} 分钟'] * bool(m)
    if not parts or (not d and not h and m < 5 and s):
        parts.append(f'{s} 秒')
    return ' '.join(parts) + '后'


def due(item):
    a, s = item.get('at'), item.get('snooze')
    if a is None:
        return s
    return a if s is None or a <= s else s


def rings_again(item):
    """A medicine reminder that rang for the first time and was not stopped (`again`: when that was)."""
    return str(item.get('label') or '').startswith(MED_PREFIX) and not item.get('again')


# ---- the entries ----

class Alarms:
    def __init__(self, directory=None, clock=time.time):
        self._lock = threading.RLock()
        self.dir = pathlib.Path(directory or DIR)
        self.path = self.dir / 'alarms.json'
        self.clock = clock
        self.items = []
        self.missed = []
        self.next_id = 1
        self._file_sig = None
        self._unreadable = False
        self._rev = 0
        self._tz_name = _tz_key(_local_tz())
        self._loaded_tz = None
        self.load()
        self.recompute_for_timezone(self.clock())

    def _stat_sig(self):
        try:
            st = os.lstat(self.path)
            return (st.st_ino, st.st_mtime_ns, st.st_size)
        except FileNotFoundError:
            return None
        except OSError:
            return 'err'

    def _sync_external(self):
        with self._lock:
            sig = self._stat_sig()
            if sig != self._file_sig and sig != 'err':
                self.load()
            self.recompute_for_timezone(self.clock())

    def recompute_for_timezone(self, now=None, *, force=False):
        with self._lock:
            if not force and self.clock is time.time and not clock_synced():
                return False
            cur_tz = _tz_key(_local_tz())
            saved_tz = getattr(self, '_loaded_tz', None)
            if not force and cur_tz == getattr(self, '_tz_name', cur_tz) and (not saved_tz or saved_tz == cur_tz):
                return False
            now = self.clock() if now is None else now
            now_dt = _local_dt(now)
            now_ts = now_dt.timestamp()
            changed = False
            for item in self.items:
                if item.get('repeat') and item.get('time') and item.get('at') is not None:
                    after_ts = max(now_ts, float(item.get('rang') or 0.0))
                    try:
                        new_at = next_time(item['repeat'], item['time'], _local_dt(after_ts)).timestamp()
                    except ValueError:
                        continue
                    if new_at != item['at']:
                        item['at'] = new_at
                        changed = True
                elif not item.get('repeat') and item.get('wall') and item.get('at') is not None and item['at'] > now_ts:
                    # a one-off set by clock time: the same date and clock time on the new clock (one already
                    # due is left to take_due, which rings it late or notes it as missed)
                    new_at = wall_at(item['wall'], now_ts)
                    if new_at is not None and new_at != item['at']:
                        item['at'] = new_at
                        changed = True
            self._tz_name = cur_tz
            self._loaded_tz = cur_tz
            if changed:
                self.save()
                log.info('alarms recomputed for timezone %s', cur_tz)
            elif saved_tz and saved_tz != cur_tz and self.path.exists():
                self.save()
            return changed

    @staticmethod
    def _clean_loaded_item(i):
        if not (isinstance(i, dict) and i.get('kind') in KINDS
                and isinstance(i.get('id'), int) and not isinstance(i.get('id'), bool) and i['id'] >= 1
                and _valid_ts(i.get('at')) and _valid_ts(i.get('snooze'))):
            return None
        try:
            rep = normalize_repeat(i.get('repeat'))
            tm = i.get('time')
            if rep:
                parse_time(tm)
                tm = str(tm).strip()
            else:
                tm = None
        except ValueError:
            return None
        wall = i.get('wall')
        if rep or not isinstance(wall, str) or not WALL.match(wall):
            wall = None
        else:
            try:
                datetime.date.fromisoformat(wall[:10])
            except ValueError:
                wall = None
        rang_raw = i.get('rang')
        rang = float(rang_raw) if (rang_raw is not None and _valid_ts(rang_raw)) else None
        cr_raw = i.get('created')
        created = float(cr_raw) if (cr_raw is not None and _valid_ts(cr_raw)) else 0.0
        return {
            'id': i['id'],
            'kind': i['kind'],
            'label': str(i.get('label') or '').strip()[:60],
            'say': str(i.get('say') or '').strip()[:200],
            'repeat': rep,
            'time': tm,
            'wall': wall,
            'at': float(i['at']) if i.get('at') is not None else None,
            'snooze': float(i['snooze']) if i.get('snooze') is not None else None,
            'rang': rang,
            'created': created,
            'clip': bool(i['clip']) if i.get('clip') is not None else None,
            **({'again': float(i['again'])} if i.get('again') is not None and _valid_ts(i['again']) else {}),
        }

    def load(self):
        with self._lock:
            try:
                if self.path.is_symlink():
                    raise OSError('refusing symlink alarms.json')
                data = json.loads(self.path.read_text(encoding='utf-8'))
                if not isinstance(data, dict):
                    raise TypeError('alarms root must be a JSON object')
                prev_by_id = {
                    x['id']: x
                    for x in getattr(self, 'items', ())
                    if isinstance(x, dict) and 'id' in x
                }
                cleaned = []
                for raw_i in (data.get('items') or []):
                    ci = self._clean_loaded_item(raw_i)
                    if ci is not None:
                        prev = prev_by_id.get(ci['id'])
                        if prev is not None and (prev.get('say'), prev.get('label'), prev.get('created')) != (ci.get('say'), ci.get('label'), ci.get('created')):
                            self._drop_clip(ci)
                            if (prev.get('say'), prev.get('label')) != (ci.get('say'), ci.get('label')):
                                ci['clip'] = None
                        if ci.get('clip') and not self.clip_path(ci).is_file():
                            ci['clip'] = None
                        cleaned.append(ci)
                self.items = cleaned
                self.missed = [
                    {
                        'kind': m.get('kind') if m.get('kind') in KINDS else 'alarm',
                        'label': str(m.get('label') or '')[:60],
                        'at': float(m['at']) if (m.get('at') is not None and _valid_ts(m.get('at'))) else float(m['noted']),
                        'why': str(m.get('why') or 'off')[:20],
                        'noted': float(m['noted']),
                    }
                    for m in (data.get('missed') or [])
                    if isinstance(m, dict) and _valid_ts(m.get('noted')) and (m.get('noted') or 0) > 0
                ]
                raw_nid = data.get('next_id')
                if isinstance(raw_nid, bool):
                    raise TypeError('next_id cannot be bool')
                self.next_id = max([int(raw_nid or 1), 1] + [i['id'] + 1 for i in self.items])
                self._unreadable = False
                self._file_sig = self._stat_sig()
                self._loaded_tz = str(data.get('timezone') or '').strip() or None
                self._rev = getattr(self, '_rev', 0) + 1
            except FileNotFoundError:
                self.items = []
                self.missed = []
                self.next_id = 1
                self._unreadable = False
                self._file_sig = None
                self._loaded_tz = None
                self._rev = getattr(self, '_rev', 0) + 1
            except (ValueError, TypeError, AttributeError, UnicodeDecodeError, OverflowError):
                # can't happen with write_atomic, unless the storage itself broke: keep it for a look
                log.error('%s is unreadable, starting with no alarms (kept as .bad)', self.path)
                self.items = []
                self.missed = []
                self.next_id = 1
                self._unreadable = False
                try:
                    if not self.path.is_symlink():
                        os.replace(self.path, self.path.with_name('alarms.json.bad'))
                except OSError:
                    pass
                self._file_sig = self._stat_sig()
                self._rev = getattr(self, '_rev', 0) + 1
            except OSError as e:
                log.error('cannot read %s (%s); keeping in-memory state without overwriting disk', self.path, e)
                self._unreadable = True

    def save(self):
        with self._lock:
            if getattr(self, '_unreadable', False) and self._stat_sig() == 'err':
                return
            cur_tz = _tz_key(_local_tz())
            self._tz_name = cur_tz
            self._loaded_tz = cur_tz
            data = {'version': 1, 'timezone': cur_tz, 'next_id': self.next_id, 'items': self.items, 'missed': self.missed}
            write_atomic(self.path, json.dumps(data, ensure_ascii=False, indent=1, allow_nan=False).encode('utf-8'))
            self._unreadable = False
            self._file_sig = self._stat_sig()
            self._rev = getattr(self, '_rev', 0) + 1

    def clip_path(self, item):
        return self.dir / 'clips' / f"{item['id']}.wav"

    def missed_snapshot(self):
        with self._lock:
            return [dict(m) for m in self.missed]

    def due_times(self):
        with self._lock:
            return [d for item in self.items if (d := due(item)) is not None]

    def counts(self):
        with self._lock:
            return (len(self.items), len(self.missed))

    def get(self, item_id):
        with self._lock:
            self._sync_external()
            return next((i for i in self.items if i['id'] == item_id), None)

    def active(self):
        """Entries that will ring, soonest first."""
        with self._lock:
            self._sync_external()
            return [dict(i) for i in sorted((i for i in self.items if due(i) is not None), key=due)]

    def scheduled_alarms(self, day_offset=None):
        """Return the first pending occurrence of each alarm, optionally on one local date."""
        with self._lock:
            active = self.active()
            if self._unreadable:
                return None
            now = _local_dt(self.clock())
            if day_offset is None:
                return [{'kind': 'alarm', 'label': i['label'], 'at': due(i)}
                        for i in active if i['kind'] == 'alarm']
            day = now.date() + datetime.timedelta(days=day_offset)
            tz = _local_tz()
            start = _make_local_dt(day, 0, 0, tz)
            after = _local_dt(start.timestamp() - 0.001)
            start_ts, now_ts = start.timestamp(), now.timestamp()
            upcoming = []
            for item in active:
                if item['kind'] != 'alarm':
                    continue
                at = item.get('at')
                if at is not None and at < start_ts and item.get('repeat'):
                    at = next_time(item['repeat'], item['time'], after).timestamp()
                times = (t for t in (at, item.get('snooze'))
                         if t is not None and t >= now_ts and _local_dt(t).date() == day)
                when = min(times, default=None)
                if when is not None:
                    upcoming.append({'kind': 'alarm', 'label': item['label'], 'at': when})
            return sorted(upcoming, key=lambda row: row['at'])

    def create(self, kind, label='', say='', repeat=None, **when):
        if kind not in KINDS:
            raise ValueError('kind 只能是 timer、alarm 或 reminder')
        with self._lock:
            if len(self.active()) >= MAX_ITEMS:
                raise ValueError(f'最多同时 {MAX_ITEMS} 条，先删掉一些')
            now = self.clock()
            repeat = normalize_repeat(repeat)
            at = plan(now, repeat=repeat, **when)
            req_time = f'{parse_time(when["time"])[0]:02d}:{parse_time(when["time"])[1]:02d}' if (repeat and when.get('time') is not None) else None
            twin = self._same_entry(kind, label, say, repeat, at, req_time, when)
            if twin is not None:
                return {**twin, 'existing': True}
            item = {'id': self.next_id, 'kind': kind, 'label': str(label or '').strip()[:60],
                    'say': str(say or '').strip()[:200], 'repeat': repeat,
                    'time': (req_time or _local_dt(at).strftime('%H:%M')) if repeat else None,
                    'wall': wall_of(at, when['time']) if (not repeat and when.get('time') is not None) else None,
                    'at': at, 'snooze': None, 'rang': None, 'created': now, 'clip': None}
            self.next_id += 1
            self.items.append(item)
            self.save()
            log.info('alarm %d set: %s %s at %s %s', item['id'], kind, item['label'],
                     _local_dt(at), describe_repeat(repeat))
            return dict(item)

    def update(self, item_id, label=None, say=None, **change):
        """Change an entry in place, its id stays: another time, repeat rule (repeat=None: once), label
        or words. What is not mentioned stays: the rule, the day of a one-off, the clock time when only
        the rule changes."""
        with self._lock:
            item = self.get(item_id)
            if item is None:
                raise ValueError('这一条已经没有了')
            if item['label'].startswith(MED_PREFIX):
                raise ValueError('吃药提醒要到吃药提醒里改')
            now = self.clock()
            when = {k: v for k, v in change.items() if k != 'repeat' and v is not None}
            if when or 'repeat' in change:
                rule = normalize_repeat(change['repeat']) if 'repeat' in change else item['repeat']
                wall = str(item.get('wall') or '')
                if not {'time', 'hours', 'minutes', 'seconds'} & when.keys():
                    when['time'] = item['time'] or wall[11:] or _local_dt(due(item) or now).strftime('%H:%M')
                at = None
                if not rule and wall and 'time' in when and not {'date', 'days_from_today'} & when.keys():
                    try:
                        at = plan(now, date=wall[:10], **when)
                    except ValueError:
                        pass   # that day's time has gone by: the next time the clock shows it
                at = plan(now, repeat=rule, **when) if at is None else at
                hm = '%02d:%02d' % parse_time(when['time']) if 'time' in when else None
                item.update(repeat=rule, time=hm if rule else None, wall=wall_of(at, hm) if (hm and not rule) else None,
                            at=at, snooze=None, rang=None)
                item.pop('again', None)
            text = (item['label'], item['say'])
            if label is not None:
                item['label'] = str(label).strip()[:60]
            if say is not None:
                item['say'] = str(say).strip()[:200]
            if (item['label'], item['say']) != text:
                self._drop_clip(item)
                item['clip'] = None
            self.save()
            log.info('alarm %d changed: %s %s', item['id'], _local_dt(due(item) or now), describe_repeat(item['repeat']))
            return dict(item)

    def _same_entry(self, kind, label, say, repeat, at, req_time, when):
        """The very same alarm or reminder is set already (tapped or said twice): two of them would ring as
        one, and deleting one would leave the other to ring. Countdowns are never the same, and the
        medicine reminders are kept apart by the home service."""
        label, say = str(label or '').strip()[:60], str(say or '').strip()[:200]
        if kind == 'timer' or when.get('time') is None or label.startswith(MED_PREFIX):
            return None
        for i in self.items:
            if (i['kind'], i['label'], i['say'], i['repeat']) == (kind, label, say, repeat) and due(i) is not None:
                if (i['time'] == req_time) if repeat else (i.get('wall') and i['at'] == at):
                    return dict(i)
        return None

    def remove(self, item_id):
        with self._lock:
            item = self.get(item_id)
            if item is None:
                return None
            self.items.remove(item)
            self._drop_clip(item)
            self.save()
            log.info('alarm %d deleted', item_id)
            return item

    def skip(self, item_id, until=None, now=None):
        """A medicine dose was ticked off: this entry does not ring again before `until` (epoch), its
        snooze included; a repeating one goes on after that, a one-off is done. until None: the tick
        was taken back, a repeating entry rings at its next clock time again. None: no such entry."""
        with self._lock:
            item = self.get(item_id)
            if item is None:
                return None
            now = self.clock() if now is None else now
            rule, before = item.get('repeat'), (item.get('at'), item.get('snooze'))
            if until is None:
                if rule:
                    item['at'] = next_time(rule, item['time'], _local_dt(now)).timestamp()
            else:
                until = min(_finite_num(until, '时间'), now + 2 * 86400)
                if item.get('snooze') is not None and item['snooze'] < until:
                    item['snooze'] = None
                if item.get('at') is not None and item['at'] < until:
                    item['at'] = next_time(rule, item['time'], _local_dt(max(until, now))).timestamp() if rule else None
            item.pop('again', None)
            if until is not None:   # it was taken after all: no longer something that was missed
                hm = item.get('time') or str(item.get('wall') or '')[11:]
                left = [m for m in self.missed if not (m['label'] == item['label'] and m['at'] >= until - 86400
                                                       and _local_dt(m['at']).strftime('%H:%M') == hm)]
                if len(left) != len(self.missed):
                    self.missed, before = left, None
            if (item.get('at'), item.get('snooze')) != before:
                self._purge(now)
                self.save()
                log.info('alarm %s %s', item_id, 'back at its next time' if until is None else 'skipped: already taken')
            return dict(item)

    def _drop_clip(self, item):
        try:
            self.clip_path(item).unlink()
        except FileNotFoundError:
            pass
        except OSError as e:
            log.warning('cannot delete %s: %s', self.clip_path(item), e)

    def set_clip(self, item_id, wav):
        """The spoken reminder, synthesised by the hub when it was set (None: that failed)."""
        with self._lock:
            item = self.get(item_id)
            if item is None:
                return False   # deleted meanwhile
            if wav:
                write_atomic(self.clip_path(item), wav)
            item['clip'] = bool(wav)
            self.save()
            return True

    def take_due(self, now, ringing=()):
        """What to ring now (besides what is `ringing` already): (entries, notes); notes are the
        "错过了 7:00 的闹钟" ones (missed while off by under CATCH_UP). Missed by more: noted, and
        moved on to their next time."""
        with self._lock:
            self._sync_external()
            ringing_ids = {r.get('id') for r in (ringing or ()) if isinstance(r, dict) and r.get('id') is not None}
            ring, notes, changed = [], [], False
            for item in list(self.items):
                t = due(item)
                if t is None or t > now or item.get('id') in ringing_ids or item in ringing:
                    continue
                lbl = str(item.get('label') or '')
                want_pid = 'checkins' if lbl.startswith(('吃药提醒 · ', '[吃药提醒]')) else 'alarms'
                if not _plugins.is_plugin_enabled(want_pid):
                    self._advance(item, now, now)
                    changed = True
                    continue
                late = now - t
                if late <= LATE:
                    ring.append(dict(item))
                elif late <= CATCH_UP:
                    ring.append(dict(item))
                    notes.append(f"错过了 {_local_dt(t):%H:%M} 的{KINDS[item['kind']]}")
                else:
                    self._note_missed(item, t, 'off', now)
                    self._advance(item, now, now)
                    changed = True
            if changed:
                self._purge(now)
                self.save()
            return ring, notes

    def _advance(self, item, fired_before, now):
        """After ringing (or being missed): clear what fired; a repeating entry gets its next time."""
        item.pop('again', None)
        if item.get('snooze') is not None and item['snooze'] <= fired_before:
            item['snooze'] = None
        if item.get('at') is not None and item['at'] <= fired_before:
            item['at'] = (next_time(item['repeat'], item['time'], _local_dt(now)).timestamp()
                          if item['repeat'] else None)

    def finish(self, items, started, answered, now=None, fired=None):
        """A ring is over: stopped by the user (answered) or given up on after RING_SECONDS. fired:
        item id -> when it began ringing, for those that joined the ring after `started` (what came
        due up to that moment is what rang)."""
        with self._lock:
            self._sync_external()
            now = self.clock() if now is None else now
            fired = fired or {}
            by_id = {x.get('id'): x for x in self.items if isinstance(x, dict) and x.get('id') is not None}
            for item in items:
                live = by_id.get(item.get('id')) if isinstance(item, dict) else None
                if live is None:
                    continue   # deleted while it rang
                # nobody stopped a medicine reminder: once more in ten minutes before it counts as missed
                first, was = live.get('again'), due(live) or due(item) or started
                again = not answered and rings_again(live)
                if not answered and not again:
                    self._note_missed(live, first or was, 'unanswered', now)
                self._advance(live, max(started, fired.get(live['id'], started)), now)
                live['rang'] = now
                if again:
                    live['again'], live['snooze'] = was, now + MED_AGAIN
                if live is not item:
                    item['at'] = live.get('at')
                    item['snooze'] = live.get('snooze')
                    item['rang'] = now
            self._purge(now)
            self.save()

    def snooze(self, minutes, now=None, ringing=()):
        """Hang a new ring time on the entry ringing now or rung within SNOOZE_WINDOW (the latest);
        None when there is none."""
        if isinstance(minutes, bool) or not isinstance(minutes, int) or not 1 <= minutes <= 60:
            raise ValueError('延后时间要在 1 到 60 分钟之间')
        with self._lock:
            self._sync_external()
            now = self.clock() if now is None else now
            by_id = {x.get('id'): x for x in self.items if isinstance(x, dict) and x.get('id') is not None}
            found_ring = []
            for r in (ringing or ()):
                live = by_id.get(r.get('id')) if isinstance(r, dict) else None
                if live is not None and live not in found_ring:
                    found_ring.append(live)
            found = found_ring or sorted(
                (i for i in self.items if i.get('rang') and now - i['rang'] <= SNOOZE_WINDOW), key=lambda i: i['rang'])[-1:]
            for item in found:
                item['snooze'] = now + minutes * 60
            if found:
                self.save()
                log.info('snoozed %s for %d min', [i['id'] for i in found], minutes)
            return [dict(item) for item in found]

    def _note_missed(self, item, at, why, now):
        self.missed.append({'kind': item['kind'], 'label': item['label'], 'at': at, 'why': why, 'noted': now})
        self._rev = getattr(self, '_rev', 0) + 1

    def _purge(self, now):
        changed = False
        for item in list(self.items):
            if due(item) is None and not (item.get('rang') and now - item['rang'] <= SNOOZE_WINDOW):
                self.items.remove(item)
                self._drop_clip(item)
                changed = True
        new_missed = [m for m in self.missed if now - m['noted'] <= MISSED_DAYS * 86400][-MAX_MISSED:]
        if len(new_missed) != len(self.missed):
            changed = True
        self.missed = new_missed
        if changed:
            self._rev = getattr(self, '_rev', 0) + 1

    def tidy(self, now=None):
        """Drop what has run out (rung one-offs past the snooze window, old missed notes)."""
        with self._lock:
            self._sync_external()
            now = self.clock() if now is None else now
            before = (len(self.items), len(self.missed))
            self._purge(now)
            if (len(self.items), len(self.missed)) != before:
                self.save()

    def refresh(self, now=None):
        """工作日 entries not due yet get their next day by the holiday table again: it may have been
        updated since they were set. True when one moved. (Not before what already rang or was set:
        the clock may have been put back a little.)"""
        with self._lock:
            self._sync_external()
            now = self.clock() if now is None else now
            moved = False
            for item in self.items:
                if (item.get('repeat') or {}).get('type') != 'workdays' or (item.get('at') or 0) <= now:
                    continue
                after = max(now, item.get('rang') or 0, item.get('created') or 0)
                try:
                    at = next_time(item['repeat'], item.get('time'), _local_dt(after)).timestamp()
                except ValueError:
                    continue
                if at != item['at']:
                    log.info('alarm %s moved to %s by the holiday table', item['id'], _local_dt(at))
                    item['at'] = at
                    moved = True
            if moved:
                self.save()
            return moved

    def clear_missed(self):
        with self._lock:
            self._sync_external()
            self.missed = []
            self.save()

    def view(self, item, now=None):
        """An entry as the page and the model see it."""
        with self._lock:
            now = self.clock() if now is None else now
            t = due(item)
            return {'id': item['id'], 'kind': item['kind'], 'type': KINDS[item['kind']], 'label': item['label'],
                    'at': t, 'when': describe_when(t, now) if t else '', 'in': describe_in(t, now) if t else '',
                    'repeat': describe_repeat(item['repeat']), 'snoozed': item.get('snooze') is not None,
                    'time': item['time'] or str(item.get('wall') or '')[11:], 'rule': item['repeat'],
                    'spoken': item.get('clip')}


# ---- ring tones ----
# Four short piano pieces (originals) rendered from the Salamander Grand Piano samples (CC BY 3.0,
# Alexander Holm) by tools/ringtone/, which the user picked from 14 on 2026-11-04, and the marimba
# made here like the wake chime. Reminders ring with a short piano chord instead (reminder_chime).

SOUNDS = pathlib.Path(__file__).resolve().parent.parent / 'web' / 'sounds'
TONES = {'coffee': '咖啡时光', 'morning': '晨曦', 'bright': '元气早晨', 'hop': '阳光小跳跃', 'marimba': '清晨木琴'}
FILE_TONES = {'coffee': 'alarm-coffee.ogg', 'morning': 'alarm-morning-light.ogg', 'bright': 'alarm-bright-start.ogg',
              'hop': 'alarm-sunny-hop.ogg'}
DEFAULT_TONE = 'coffee'
CHIME_SPEECH_AT = 1.4   # seconds into the reminder chime its words begin, over the chord's ring
TONE_GAP = 1.2      # silence after each phrase: room for the wake word to be heard


def _env(n, attack=0.004):
    t = np.arange(n) / OUT_RATE
    return t, np.minimum(1, t / attack)


def _bar(f, dur=0.6):
    t, a = _env(int(OUT_RATE * dur), 0.0015)
    return a * (np.sin(2 * np.pi * f * t) * np.exp(-6 * t) + 0.35 * np.sin(2 * np.pi * 4 * f * t) * np.exp(-26 * t)
                + 0.1 * np.sin(2 * np.pi * 9.9 * f * t) * np.exp(-40 * t))


def _place(parts, total):
    out = np.zeros(int(OUT_RATE * total))
    for at, x in parts:
        start = int(OUT_RATE * at)
        out[start:start + len(x)] += x[:len(out) - start]
    return out


def tone(name, peak=0.6):
    """One phrase of the ring tone, then TONE_GAP of silence, as 48 kHz stereo float32. Not cached: the
    piano piece is ~10 MB as float32, held only while it rings."""
    if name in FILE_TONES:
        try:
            x = load_sound(SOUNDS / FILE_TONES[name])
            return np.concatenate([x, np.zeros((int(OUT_RATE * TONE_GAP), 2), np.float32)])
        except (OSError, EOFError, ValueError, KeyError, IndexError, RuntimeError) as e:   # missing or broken: still ring
            log.error('ring tone %s unreadable (%s): the marimba instead', name, e)
    C6, E6, G6, C7 = 1046.5, 1318.5, 1568.0, 2093.0
    notes = [C6, E6, G6, C7, G6, E6, C6, G6]
    x = _place([(0.13 * i, _bar(f)) for i, f in enumerate(notes)], 1.6)
    x = np.concatenate([x * peak / np.max(np.abs(x)), np.zeros(int(OUT_RATE * TONE_GAP))]).astype(np.float32)
    return np.repeat(x[:, None], 2, axis=1)


def load_sound(path):
    """A tone file: Ogg Opus at 64 kbit/s (a tenth of the WAV it was made from, so each client update
    downloads ~0.7 MB of tones instead of ~3.2), as 48 kHz stereo float32."""
    x = opus.read_ogg(path)
    return np.repeat(x[:, None], 2, axis=1)


def reminder_chime():
    """A reminder's chime: a rolled piano chord (~3 s with its ring), its words start CHIME_SPEECH_AT in."""
    try:
        return load_sound(SOUNDS / 'alarm-chime.ogg')
    except (OSError, EOFError, ValueError, KeyError, IndexError, RuntimeError) as e:
        log.error('reminder chime unreadable (%s): the marimba instead', e)
        return tone('marimba')
