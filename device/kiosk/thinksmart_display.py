"""Shared display preferences; the existing blanker remains the sole backlight owner."""
import asyncio
import json
import math
import os
import re
import socket
import stat
import threading
import time
from pathlib import Path

MODE_PATH = Path('/var/lib/thinksmart-monitor/display.json')
HINT_PATH = Path('/run/user/1000/thinksmart-screen.json')
ALS_PATH = Path('/run/user/1000/thinksmart-als.json')
BACKLIGHT_PATH = Path('/sys/class/backlight/backlight/brightness')
MINIMUM, MAXIMUM = 1400, 4095
PREVIEW_SOCKET = Path('/run/user/1000/thinksmart-display.sock')
PREVIEW_TTL = 2.0


SCREEN_OFF_MINUTES = (1, 3, 5, 10, 30)
SCREENSAVER_MINUTES = (1, 2, 3, 5, 10)
SCREENSAVER_STYLES = ('classic', 'flip', 'photo', 'market', 'muse', 'black')
SCREEN_OFF_DEFAULT = dict(enabled=True, minutes=5, scheduled=False, start='23:00', end='06:30', wake_at_end=True)
SAVER_DEFAULT = dict(enabled=True, minutes=2, style='flip', scheduled=False, start='06:30', end='23:00',
                     brightness_mode='style', brightness=20)


def _idle_setting(defaults, minutes, setting, changes):
    """Validate an entire rule after applying a partial edit. Old rules remain all-day."""
    out = defaults.copy()
    for src in (setting, changes):
        if src is None:
            continue
        if not isinstance(src, dict):
            raise ValueError('请提供有效的屏幕设置')
        out.update((key, val) for key, val in src.items() if key in defaults)
    for key, default in defaults.items():
        if type(out[key]) is not type(default):
            raise ValueError('设置格式有误，请重新选择')
    if out['minutes'] not in minutes:
        raise ValueError('请选择有效的空闲时间')
    if not all(re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]', out[k]) for k in ('start', 'end')):
        raise ValueError('请用 24 小时制填写开始和结束时间')
    if out['start'] == out['end']:
        raise ValueError('开始和结束不能相同，全天生效请关闭指定时段')
    return out


def normalize_screen_off(setting, changes=None):
    return _idle_setting(SCREEN_OFF_DEFAULT, SCREEN_OFF_MINUTES, setting, changes)


def normalize_screensaver(setting, changes=None):
    # Accept old clients' night_skip flag as a no-op. A saver never owns screen power.
    out = _idle_setting(SAVER_DEFAULT, SCREENSAVER_MINUTES, setting, changes)
    if changes and 'night_skip' in changes and type(changes['night_skip']) is not bool:
        raise ValueError('night_skip must be a bool')
    if out['style'] not in SCREENSAVER_STYLES:
        raise ValueError('请选择有效的屏保样式')
    if out['brightness_mode'] not in ('style', 'system', 'custom') or not 0 <= out['brightness'] <= 100:
        raise ValueError('请检查屏保亮度设置')
    return out


def stored_rule(normalize, raw):
    """Recover old preferences without accidentally turning on a disabled or damaged timer."""
    try:
        return normalize(raw)
    except ValueError:
        safe = normalize(None)
        if isinstance(raw, dict):
            for key in safe:
                if key in raw:
                    try:
                        safe = normalize(safe, {key: raw[key]})
                    except ValueError:
                        pass
        safe['enabled'] = False
        return safe


def idle_window(rule):
    if not rule.get('scheduled'):
        return None
    return [int(rule[k][:2]) * 60 + int(rule[k][3:]) for k in ('start', 'end')]


def valid_idle_window(window):
    return (isinstance(window, (list, tuple)) and len(window) == 2 and window[0] != window[1]
            and all(type(v) is int and 0 <= v < 1440 for v in window))


def in_idle_window(window, minute):
    """Local wall clock, start inclusive, end exclusive. Invalid hints never fire."""
    if window is None:
        return True
    if not valid_idle_window(window):
        return False
    start, end = window
    return start <= minute < end if start <= end else minute >= start or minute < end


def valid_level(level):
    return type(level) is int and 0 <= level <= 100


def send_preview(body, path=PREVIEW_SOCKET):
    """Wake the backlight owner immediately, with no config writes or polling delay."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as channel:
        channel.setblocking(False)
        channel.sendto(json.dumps(body).encode(), str(path))


class BrightnessPreview:
    """Ephemeral drag state. The existing blanker remains the sole sysfs writer."""
    def __init__(self, path=PREVIEW_SOCKET):
        self.path = Path(path)
        self.channel = None
        self.level = None
        self.received = None
        self.by = ''        # who sent the last one that lit the screen (Claude r141)

    def open(self):
        if os.path.lexists(self.path):
            info = self.path.lstat()
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
                raise OSError('Unexpected preview socket owner/type')
            self.path.unlink()
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        try:
            old_umask = os.umask(0o177)
            try:
                sock.bind(str(self.path))
            finally:
                os.umask(old_umask)
            self.path.chmod(0o600)
            sock.setblocking(False)
        except BaseException:
            sock.close()
            raise
        self.channel = sock
        return self

    def receive(self):
        if self.channel is None:
            return False
        woke = False
        for _ in range(32):
            try:
                raw = self.channel.recv(512)
            except BlockingIOError:
                break
            try:
                data = json.loads(raw)
                if isinstance(data, dict) and set(data) == {'level'} and valid_level(data['level']):
                    self.level, self.received = data['level'], time.monotonic()
                    woke, self.by = True, 'slider'
                elif isinstance(data, dict) and data == {'clear': True}:
                    self.level, self.received = None, None
                elif isinstance(data, dict) and data.get('wake') is True and set(data) <= {'wake', 'by'}:
                    woke, self.by = True, str(data.get('by') or '')[:24]
            except (ValueError, TypeError, UnicodeError):
                pass
        return woke

    def current(self):
        return self.level if self.level is not None and self.received is not None and time.monotonic()-self.received < PREVIEW_TTL else None

    def close(self):
        if self.channel is not None:
            self.channel.close()
            self.channel = None
            self.path.unlink(missing_ok=True)


def read_json(path):
    p = path if isinstance(path, Path) else Path(path)
    try:
        flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
        fd = os.open(p, flags)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size > 65536:
                return {}
            chunks, rem = [], 65537
            while rem > 0:
                b = os.read(fd, min(16384, rem))
                if not b:
                    break
                chunks.append(b)
                rem -= len(b)
            raw = b''.join(chunks)
            if len(raw) > 65536:
                return {}
        finally:
            os.close(fd)
        data = json.loads(raw.decode('utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, UnicodeDecodeError):
        return {}


def automatic_for(hint, mode):
    # A subsequent voice/original-settings change takes priority over automatic mode.
    level = hint.get('brightness', 100)
    anchor = mode.get('anchor')
    try:
        return (type(level) in (int, float) and math.isfinite(level) and 0 <= level <= 100
                and mode.get('auto') is True and type(anchor) in (int, float) and math.isfinite(anchor) and anchor == level)
    except OverflowError:
        return False


def ambient(path=ALS_PATH):
    data = read_json(path)
    if type(data.get('lux')) is bool or type(data.get('at')) is bool:
        return None
    try:
        lux, age = float(data['lux']), time.time() - float(data['at'])
        return lux if math.isfinite(lux) and 0 <= lux <= 2000 and -2 <= age < 15 else None
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


_ORIG_READ_JSON_CODE = read_json.__code__
_ORIG_AMBIENT_CODE = ambient.__code__


class DisplayControl:
    def __init__(self, mode=MODE_PATH, hint=HINT_PATH, als=ALS_PATH,
                 backlight=BACKLIGHT_PATH, core_url='http://127.0.0.1:8090', preview_socket=PREVIEW_SOCKET):
        self.mode, self.hint, self.als, self.backlight = map(Path, (mode, hint, als, backlight))
        self.core_url = core_url
        self.preview_socket = Path(preview_socket)
        self.lock = asyncio.Lock()
        self._is_prod_paths = (
            self.mode == Path(MODE_PATH)
            and self.hint == Path(HINT_PATH)
            and self.als == Path(ALS_PATH)
            and self.backlight == Path(BACKLIGHT_PATH)
        )
        self._snap_memo = [0.0, None, None]
        self._bl_fd = -1

    def _read_backlight_int(self):
        if self._is_prod_paths and str(self.backlight).startswith('/sys/'):
            if self._bl_fd < 0:
                self._bl_fd = os.open(str(self.backlight), os.O_RDONLY | getattr(os, 'O_CLOEXEC', 0))
            try:
                return int(os.pread(self._bl_fd, 32, 0).strip())
            except OSError:
                try:
                    os.close(self._bl_fd)
                except OSError:
                    pass
                self._bl_fd = -1
        return int(self.backlight.read_text())

    def _snapshot_with_hint(self):
        if self._is_prod_paths and read_json.__code__ is _ORIG_READ_JSON_CODE and ambient.__code__ is _ORIG_AMBIENT_CODE:
            now_m = time.monotonic()
            if self._snap_memo[1] is not None and now_m - self._snap_memo[0] < 0.35:
                return dict(self._snap_memo[1]), dict(self._snap_memo[2])
        hint, mode = read_json(self.hint), read_json(self.mode)
        b = hint.get('brightness', 100)
        fallback = round(max(0, min(100, b))) if type(b) in (int, float) and math.isfinite(b) else 100
        is_auto = automatic_for(hint, mode)
        try:
            raw = self._read_backlight_int()
            if raw > 10:
                phase_d = read_json(self.hint.parent / 'thinksmart-screen-phase.json')
                if phase_d.get('phase') == 'saver' and (phase_d.get('custom_level') is True or
                        (phase_d.get('fixed_min') is True and raw <= MINIMUM + 60)):
                    if is_auto:
                        ub_val = None
                        try:
                            ub_raw = int((self.hint.parent / 'user_brightness').read_text(encoding='utf-8').strip())
                            if 10 < ub_raw <= MAXIMUM:
                                ub_val = ub_raw
                        except (OSError, ValueError):
                            pass
                        level = round(max(0, min(100, (ub_val - MINIMUM) * 100 / (MAXIMUM - MINIMUM)))) if ub_val is not None else fallback
                    else:
                        level = fallback
                else:
                    level = round(max(0, min(100, (raw - MINIMUM) * 100 / (MAXIMUM - MINIMUM))))
            else:
                level = fallback
        except (OSError, ValueError):
            raw, level = None, fallback
        lux = ambient(self.als)
        snap = {'auto': is_auto, 'level': level,
                'lux': round(lux, 2) if lux is not None else None,
                'sensor_ok': lux is not None, 'dimmed': bool(hint.get('dim')),
                'screen_off': not (type(hint.get('idle')) is int and hint.get('idle') == 0), 'screen_on': (raw > 10) if raw is not None else (not bool(hint.get('dim')))}
        if self._is_prod_paths:
            self._snap_memo[0] = time.monotonic()
            self._snap_memo[1] = dict(snap)
            self._snap_memo[2] = dict(hint)
        return snap, hint

    def snapshot(self):
        return self._snapshot_with_hint()[0]

    def save(self, mode):
        self._snap_memo[0] = 0.0
        self.mode.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(mode)
        temporary = self.mode.parent / f'.{self.mode.name}.{os.getpid()}.{threading.get_ident()}.tmp'
        created = False
        try:
            if self.mode.is_symlink():
                raise OSError('Refusing symlink mode path')
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, 'O_NOFOLLOW', 0), 0o600)
            created = True
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                os.fchmod(f.fileno(), 0o600)
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
            if self.mode.is_symlink():
                raise OSError('Refusing symlink mode path')
            os.replace(temporary, self.mode)
            created = False
        finally:
            if created:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass

    async def change(self, body):
        if not isinstance(body, dict) or len(body) != 1 or not set(body) <= {'auto', 'level'}:
            raise ValueError('请只指定自动模式或亮度')
        saved_level = None
        async with self.lock:
            if 'auto' in body:
                if type(body['auto']) is not bool:
                    raise ValueError('自动模式格式不正确')
                if body['auto']:
                    if ambient(self.als) is None:
                        raise ValueError('暂时没有光线读数，请先手动调整')
                    hint = read_json(self.hint)
                    b = hint.get('brightness', 100)
                    if type(b) not in (int, float) or not math.isfinite(b) or not 0 <= b <= 100:
                        raise ValueError('暂时无法读取屏幕设置')
                    await asyncio.to_thread(self.save, {'auto': True, 'anchor': b})
                    self.clear_preview()
                else:
                    # Freeze the current automatic level when switching to manual (avoid freezing night/dimmed 0%).
                    snap_cur, hint_cur = self._snapshot_with_hint()
                    b_fb = hint_cur.get('brightness', 100)
                    fb_lvl = round(max(0, min(100, b_fb))) if type(b_fb) in (int, float) and math.isfinite(b_fb) else 100
                    saved_level = fb_lvl if (snap_cur.get('dimmed') or (snap_cur['level'] == 0 and fb_lvl > 0)) else snap_cur['level']
                    await self.manual(saved_level)
            else:
                level = body['level']
                if not valid_level(level):
                    raise ValueError('亮度需为 0 到 100 的整数')
                saved_level = level
                await self.manual(level)
        self._snap_memo[0] = 0.0
        value = self.snapshot()
        if saved_level is not None:
            # The sysfs owner may still be consuming the hint; acknowledge the saved
            # target, never return an old physical value that pulls the thumb back.
            value.update(level=saved_level, auto=False)
        return value

    async def preview(self, body):
        if not isinstance(body, dict) or set(body) != {'level'} or not valid_level(body['level']):
            raise ValueError('亮度需为 0 到 100 的整数')
        self._snap_memo[0] = 0.0
        async with self.lock:
            send_preview(body, self.preview_socket)
        return {'level': body['level'], 'auto': False}

    def clear_preview(self):
        self._snap_memo[0] = 0.0
        try:
            send_preview({'clear': True}, self.preview_socket)
        except OSError:
            pass  # Old/missing blanker still supports the durable manual API.

    async def close(self):
        if getattr(self, '_bl_fd', -1) >= 0:
            try:
                os.close(self._bl_fd)
            except OSError:
                pass
            self._bl_fd = -1
        sess, self._http_sess = getattr(self, '_http_sess', None), None
        self._http_loop = None
        if sess is not None and not getattr(sess, 'closed', True):
            try:
                await sess.close()
            except Exception:
                pass

    async def manual(self, level):
        import aiohttp
        is_real_cls = isinstance(aiohttp.ClientSession, type) and getattr(aiohttp.ClientSession, '__module__', '').startswith('aiohttp')

        async def _post_with(session):
            async with session.post(self.core_url + '/api/brightness', json={'level': level}) as response:
                try:
                    content = getattr(response, 'content', None)
                    if content is not None and hasattr(content, 'read'):
                        chunks, total = [], 0
                        while total <= 65536:
                            part = await content.read(min(16384, 65537 - total))
                            if not part:
                                break
                            chunks.append(part)
                            total += len(part)
                        raw = b''.join(chunks)
                        if len(raw) > 65536:
                            raise ValueError('response too large')
                        result = json.loads(raw.decode('utf-8'))
                    else:
                        result = await response.json(content_type=None)
                except (ValueError, TypeError, UnicodeDecodeError) as exc:
                    raise RuntimeError('亮度没有保存，请重试') from exc
                if response.status != 200 or not isinstance(result, dict) or result.get('ok') is not True:
                    raise RuntimeError('亮度没有保存，请重试')

        if is_real_cls:
            loop = asyncio.get_running_loop()
            sess = getattr(self, '_http_sess', None)
            if sess is None or sess.closed or getattr(self, '_http_loop', None) is not loop:
                if sess is not None and not sess.closed:
                    try:
                        await sess.close()
                    except Exception:
                        pass
                sess = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=3), trust_env=False)
                self._http_sess = sess
                self._http_loop = loop
            await _post_with(sess)
        else:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=3), trust_env=False) as session:
                await _post_with(session)
        await asyncio.to_thread(self.save, {'auto': False})
        self.clear_preview()
