#!/usr/bin/env python3
import errno
import glob
import json
import math
import os
import re
import select
import signal
import socket
import stat
import struct
import subprocess
import threading
import time
from pathlib import Path

ACCEL_DIR = Path('/sys/bus/iio/devices/iio:device0')
ACCEL_X = ACCEL_DIR / 'in_accel_x_raw'
ACCEL_Y = ACCEL_DIR / 'in_accel_y_raw'
ACCEL_Z = ACCEL_DIR / 'in_accel_z_raw'
I2C_ACCEL_DRIVER = Path('/sys/bus/i2c/drivers/bmc150_accel_i2c')
I2C_TOUCH_DEV = '2-0038'
I2C_DEVICES_ROOT = Path('/sys/bus/i2c/devices')
TOUCH_EVENT = '/dev/input/event1'
ACCEL_DELTA_THRESHOLD = 40
POLL_SECONDS = 0.2
IDLE_ON_SECONDS = 1.5
FROZEN_CHECK_ON_TICKS = 8
FROZEN_MIN_SECONDS = 36.0
FROZEN_CONFIRM_SAMPLES = 16
FROZEN_CONFIRM_SLEEP_S = 0.012
RECOVER_COOLDOWN_SECONDS = 60.0
TOUCH_QUIET_FOR_POWERCYCLE_S = 5.0
WAKE_COOLDOWN_SECONDS = 2.0
OFF_TOUCH_GRACE_SECONDS = 0.7
# idle-blanker blanks to 10; anything at or below this counts as a blanked screen
BLANKED_BRIGHTNESS_MAX = 10
MAX_BRIGHTNESS = 4095
MIRROR_FLAG_PATH = Path('/run/user/1000/uxplay-mirroring-active')
INTERCOM_FLAG_PATH = Path('/run/user/1000/intercom-call-active')
USER_BRIGHTNESS_PATH = Path('/run/user/1000/user_brightness')
LEGACY_USER_BRIGHTNESS_PATH = Path('/tmp/user_brightness')
HINT_PATH = Path('/run/user/1000/thinksmart-screen.json')
MODE_PATH = Path('/var/lib/thinksmart-monitor/display.json')
ALS_PATH = Path('/run/user/1000/thinksmart-als.json')
AUTO_CURVE = ((0.1, 0), (0.35, 25), (1.0, 45), (4.0, 70), (15.0, 100))
_DEFAULT_RUNTIME_DIR = Path('/run/user/1000')
NIGHT_FROM, NIGHT_TO = (0, 0), (6, 30)
NIGHT_LEVEL = 1400
NIGHT_VIEW_PATH = Path('/run/user/1000/thinksmart-night-view')
SUNRISE_PATH = Path('/run/user/1000/thinksmart-sunrise.json')
NIGHT_TEST = False
SLEEP_DIM_BRIGHTNESS = 1600
PROC_ROOT = Path('/proc')
BACKLIGHT_SYSFS = Path('/sys/class/backlight/backlight/brightness')
DRM_DPMS_PATH = Path('/sys/class/drm/card0-DSI-1/dpms')

last_wake = None
last_accel = None
_last_touch_mono = 0.0
_health_state = {
    'val': None,
    'since': 0.0,
    'count': 0,
    'last_recover': 0.0,
    'fail_streak': 0,
    'last_frozen_val': None,
    'touch_reopen': False,
}


def log(msg: str) -> None:
    print(f'[screen-wake] {msg}', flush=True)


def _num(v) -> bool:
    return type(v) in (int, float) and math.isfinite(v)


def _read_small_text(p: Path) -> str:
    fd = os.open(p, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(f'Refusing non-regular path: {p}')
        chunks = []
        total = 0
        while True:
            buf = os.read(fd, 4096)
            if not buf:
                break
            total += len(buf)
            if total > 16384:
                raise OSError(f'File too large: {p}')
            chunks.append(buf)
        return b''.join(chunks).decode('utf-8')
    finally:
        os.close(fd)


_INPUT_EVENT_STRUCT = struct.Struct('qqHHi')
_EV_KEY = 1
_BTN_TOUCH = 330


def _extract_touch_down(chunk: bytes, carry: bytes = b'') -> tuple[bool, bytes]:
    """Decode 24-byte Linux input_event frames; return (has_btn_touch_down, leftover)."""
    buf = carry + chunk
    sz = _INPUT_EVENT_STRUCT.size
    n_full = (len(buf) // sz) * sz
    pressed = False
    for off in range(0, n_full, sz):
        _, _, ev_type, ev_code, ev_val = _INPUT_EVENT_STRUCT.unpack_from(buf, off)
        if ev_type == _EV_KEY and ev_code == _BTN_TOUCH and ev_val == 1:
            pressed = True
    rem = buf[n_full:]
    if len(rem) >= sz:
        rem = b''
    return pressed, rem


def _sunrise_active(now=None) -> bool:
    ts = time.time() if now is None else now
    try:
        sr = json.loads(_read_small_text(SUNRISE_PATH))
        if isinstance(sr, dict) and 'stopped' not in sr:
            st, ramp, hold = sr.get('start'), sr.get('ramp'), sr.get('hold')
            if (_num(st) and _num(ramp) and _num(hold)
                    and 0 < ramp <= 3600 and 0 <= hold <= 7200
                    and st <= ts < st + ramp + hold):
                return True
    except Exception:
        pass
    return False


def should_wake_night_low(now=None) -> bool:
    if HINT_PATH.parent != _DEFAULT_RUNTIME_DIR and not NIGHT_TEST:
        return False
    ts = time.time() if now is None else now
    if _sunrise_active(ts):
        return False
    try:
        nv = json.loads(_read_small_text(NIGHT_VIEW_PATH))
        if isinstance(nv, dict) and _num(nv.get('until')) and ts < nv['until']:
            return True
    except Exception:
        pass
    lt = time.localtime(ts)
    hm = (lt.tm_hour, lt.tm_min)
    return NIGHT_FROM <= hm < NIGHT_TO if NIGHT_FROM <= NIGHT_TO else (hm >= NIGHT_FROM or hm < NIGHT_TO)


def read_wake_brightness(now=None) -> int:
    if should_wake_night_low(now):
        return NIGHT_LEVEL
    hint, mode = {}, {}
    try:
        h = json.loads(_read_small_text(HINT_PATH))
        if isinstance(h, dict):
            hint = h
    except Exception:
        pass
    try:
        m = json.loads(_read_small_text(MODE_PATH))
        if isinstance(m, dict):
            mode = m
    except Exception:
        pass
    b = hint.get('brightness')
    valid_b = type(b) in (int, float) and math.isfinite(b) and 0 <= b <= 100
    anchor_b = b if valid_b else 100
    anchor = mode.get('anchor')
    is_auto = mode.get('auto') is True and type(anchor) in (int, float) and anchor == anchor_b
    val = None
    if is_auto and mode and MODE_PATH.is_file():
        try:
            als_d = json.loads(_read_small_text(ALS_PATH))
            ref_ts = time.time() if now is None else now
            if isinstance(als_d, dict) and _num(als_d.get('lux')) and _num(als_d.get('at')) and 0.0 <= float(als_d['lux']) <= 2000.0 and -2.0 <= ref_ts - als_d['at'] <= 15.0:
                lux = max(0.0, float(als_d['lux']))
                pct = float(AUTO_CURVE[-1][1])
                if lux <= AUTO_CURVE[0][0]:
                    pct = float(AUTO_CURVE[0][1])
                else:
                    for x0, x1 in zip(AUTO_CURVE, AUTO_CURVE[1:]):
                        if x0[0] <= lux <= x1[0]:
                            t = (math.log10(lux) - math.log10(x0[0])) / (math.log10(x1[0]) - math.log10(x0[0]))
                            pct = x0[1] + (x1[1] - x0[1]) * t
                            break
                val = 1400 + round((MAX_BRIGHTNESS - 1400) * max(0.0, min(100.0, pct)) / 100.0)
        except Exception:
            pass
    if not is_auto and valid_b:
        val = 1400 + round((MAX_BRIGHTNESS - 1400) * max(0, min(100, b)) / 100)
    if val is None:
        for p in (USER_BRIGHTNESS_PATH, LEGACY_USER_BRIGHTNESS_PATH):
            try:
                v = int(_read_small_text(p).strip())
                if BLANKED_BRIGHTNESS_MAX < v <= MAX_BRIGHTNESS:
                    val = v
                    break
            except Exception:
                pass
    if val is None:
        val = MAX_BRIGHTNESS
    if hint.get('dim'):
        val = min(SLEEP_DIM_BRIGHTNESS, val)
    return val


def resume_webkit_if_idle() -> None:
    if MIRROR_FLAG_PATH.exists() or INTERCOM_FLAG_PATH.exists():
        return
    try:
        entries = os.scandir(PROC_ROOT)
    except Exception:
        return
    with entries:
        for entry in entries:
            if not entry.name.isdigit():
                continue
            try:
                pid = int(entry.name)
                if entry.stat(follow_symlinks=False).st_uid != 1000:
                    continue
                with open(os.path.join(entry.path, 'cmdline'), 'rb') as f:
                    parts = f.read(512).split(b'\x00')
                argv0 = parts[0]
                is_web = argv0 == b'WebKitWebProcess' or argv0.endswith(b'/WebKitWebProcess')
                is_net = argv0 == b'WebKitNetworkProcess' or argv0.endswith(b'/WebKitNetworkProcess')
                is_kiosk = any(p == b'/usr/local/bin/thinksmart-kiosk.py' or p.endswith(b'/thinksmart-kiosk.py') for p in parts[:4])
                if not (is_web or is_net or is_kiosk):
                    continue
                with open(os.path.join(entry.path, 'stat'), 'r', encoding='utf-8', errors='ignore') as f:
                    state = f.read(256).rsplit(')', 1)[1].split(None, 1)[0]
                if state in ('T', 't'):
                    os.kill(pid, signal.SIGCONT)
            except Exception:
                pass


def write_brightness(val: int) -> bool:
    # Write brightness directly from root -- fast path, no process spawn.
    if BACKLIGHT_SYSFS.is_symlink():
        log('refusing symlink backlight path')
        return False
    try:
        if BACKLIGHT_SYSFS.exists():
            BACKLIGHT_SYSFS.write_text(f'{val}\n')
            return True
        wrote = False
        for p in Path('/sys/class/backlight').glob('*/brightness'):
            if p.is_symlink():
                continue
            p.write_text(f'{val}\n')
            wrote = True
        return wrote
    except Exception:
        if BACKLIGHT_SYSFS.is_symlink():
            return False
        try:
            r = subprocess.run(
                ['tee', str(BACKLIGHT_SYSFS)],
                input=f'{val}\n', text=True,
                capture_output=True, timeout=2
            )
            return r.returncode == 0
        except Exception:
            return False


def drm_state() -> str:
    try:
        return DRM_DPMS_PATH.read_text().strip()
    except Exception:
        return 'unknown'


def read_brightness():
    try:
        return int(BACKLIGHT_SYSFS.read_text().strip())
    except Exception:
        return None


def screen_is_off() -> bool:
    brightness = read_brightness()
    if brightness is not None:
        return brightness <= BLANKED_BRIGHTNESS_MAX
    return drm_state() == 'Off'


def wake_display(reason: str) -> bool:
    global last_wake, last_accel
    if not screen_is_off():
        return False
    now = time.monotonic()
    if last_wake is not None and now - last_wake < WAKE_COOLDOWN_SECONDS:
        return False

    sunrise_on = _sunrise_active()
    if sunrise_on:
        wake_val = None
        ok_bl = True
    else:
        wake_val = read_wake_brightness()
        ok_bl = write_brightness(wake_val)
    resume_webkit_if_idle()
    if ok_bl:
        last_wake = now
        last_accel = None
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as ch:
                ch.setblocking(False)
                by = 'touch' if reason == 'touch' else 'motion'
                ch.sendto(json.dumps({'wake': True, 'by': by}).encode(), str(HINT_PATH.parent / 'thinksmart-display.sock'))
        except OSError:
            pass
    bl_desc = 'sunrise' if sunrise_on else f'{"ok" if ok_bl else "fail"} ({wake_val})'
    log(f'wake ({reason}): bl={bl_desc} drm={drm_state()}')
    return ok_bl


_RESOLVED_ACCEL = None


def _resolve_accel_dir():
    global _RESOLVED_ACCEL
    if _RESOLVED_ACCEL is not None and (_RESOLVED_ACCEL / 'in_accel_x_raw').exists():
        return _RESOLVED_ACCEL
    if (ACCEL_DIR / 'in_accel_x_raw').exists():
        _RESOLVED_ACCEL = ACCEL_DIR
        return ACCEL_DIR
    for cand_s in sorted(glob.glob('/sys/bus/iio/devices/iio:device*')):
        cand = Path(cand_s)
        if all((cand / f'in_accel_{ax}_raw').exists() for ax in ('x', 'y', 'z')):
            _RESOLVED_ACCEL = cand
            return cand
    return None


def read_accel():
    global _RESOLVED_ACCEL
    ad = _resolve_accel_dir()
    if ad is None:
        return None
    try:
        x = int((ad / 'in_accel_x_raw').read_text().strip())
        y = int((ad / 'in_accel_y_raw').read_text().strip())
        z = int((ad / 'in_accel_z_raw').read_text().strip())
        return (x, y, z)
    except Exception:
        _RESOLVED_ACCEL = None
        return None


def motion_detected(curr, prev):
    dx = abs(curr[0] - prev[0])
    dy = abs(curr[1] - prev[1])
    dz = abs(curr[2] - prev[2])
    return max(dx, dy, dz) >= ACCEL_DELTA_THRESHOLD, (dx, dy, dz)


def _i2c_dev_name_for_iio(ad: Path):
    """Resolve the I2C bus device name (e.g. '0-0018') owning the IIO accel device."""
    try:
        resolved = Path(os.path.realpath(str(ad)))
    except OSError:
        resolved = ad
    for cand in (resolved, *resolved.parents):
        if re.fullmatch(r'\d+-[0-9a-fA-F]{4}', cand.name):
            return cand.name
    return None


def pin_accel_power_on(ad: Path) -> bool:
    """Keep BMA253 runtime PM active ('on') so 2s autosuspend thrashing never latches its ADC."""
    if ad is None:
        return False
    dev_name = _i2c_dev_name_for_iio(ad)
    cands = [ad.parent / 'power' / 'control']
    if dev_name:
        cands.append(I2C_DEVICES_ROOT / dev_name / 'power' / 'control')
    for ctrl_p in cands:
        try:
            if ctrl_p.is_symlink() or not ctrl_p.exists():
                continue
            if ctrl_p.read_text(encoding='utf-8', errors='ignore').strip() != 'on':
                ctrl_p.write_text('on\n')
            return True
        except OSError:
            continue
    return False


def recover_frozen_accel(ad: Path, sleep_fn=time.sleep, frozen_val=None) -> bool:
    """Clear a BMA253 hardware ADC latchup: try driver rebind first, then power-cycle shared LDO10 (3.3V)."""
    global _RESOLVED_ACCEL
    if ad is None:
        return False
    dev_name = _i2c_dev_name_for_iio(ad)
    if not dev_name:
        return False
    unbind_p = I2C_ACCEL_DRIVER / 'unbind'
    bind_p = I2C_ACCEL_DRIVER / 'bind'
    if not (I2C_ACCEL_DRIVER / dev_name).exists() or not unbind_p.exists() or not bind_p.exists():
        return False
    try:
        unbind_p.write_text(dev_name + '\n')
        sleep_fn(0.05)
        bind_p.write_text(dev_name + '\n')
        _RESOLVED_ACCEL = None
    except OSError as e:
        log(f'failed to recover accelerometer {dev_name}: {e}')
        return False

    new_ad = _resolve_accel_dir()
    if new_ad is not None:
        pin_accel_power_on(new_ad)

    # When BMA253's analog front-end latches up, soft-reset / single-driver rebind leaves VDD=3.3V
    # energized because touchscreen 2-0038 shares PM8953 regulator l10. Escalate to a brief 350ms
    # co-unbind of 0-0018 + 2-0038 (dropping l10 num_users 2->0 -> 0V POR) when Stage 1 stays frozen.
    touch_drv = I2C_ACCEL_DRIVER.parent / 'edt_ft5x06'
    if (
        frozen_val is not None
        and (touch_drv / I2C_TOUCH_DEV).exists()
        and (touch_drv / 'unbind').exists()
        and (touch_drv / 'bind').exists()
    ):
        still_frozen = True
        for _ in range(8):
            sleep_fn(0.015)
            if read_accel() != frozen_val:
                still_frozen = False
                break
        touch_quiet = _last_touch_mono <= 0.0 or (time.monotonic() - _last_touch_mono) >= TOUCH_QUIET_FOR_POWERCYCLE_S
        if still_frozen and touch_quiet and not INTERCOM_FLAG_PATH.exists():
            t_unbind = touch_drv / 'unbind'
            t_bind = touch_drv / 'bind'
            unbound_accel = False
            unbound_touch = False
            _close_active_touch_fd()
            try:
                unbind_p.write_text(dev_name + '\n')
                unbound_accel = True
                t_unbind.write_text(I2C_TOUCH_DEV + '\n')
                unbound_touch = True
                sleep_fn(0.35)
            except OSError as e:
                log(f'l10 power-cycle unbind error for {dev_name}: {e}')
            finally:
                if unbound_touch:
                    try:
                        t_bind.write_text(I2C_TOUCH_DEV + '\n')
                        _health_state['touch_reopen'] = True
                    except OSError as e:
                        log(f'failed to rebind touch {I2C_TOUCH_DEV}: {e}')
                if unbound_accel:
                    try:
                        bind_p.write_text(dev_name + '\n')
                    except OSError as e:
                        log(f'failed to rebind accelerometer {dev_name} after power-cycle: {e}')
                _RESOLVED_ACCEL = None
            sleep_fn(0.08)
            new_ad = _resolve_accel_dir()
            if new_ad is not None:
                pin_accel_power_on(new_ad)
            log(f'recovered frozen accelerometer {dev_name} via shared LDO10 power-cycle')
            return True

    log(f'recovered frozen accelerometer {dev_name} via driver rebind')
    return True


def check_accel_health(curr, now_mono: float, sleep_fn=time.sleep) -> bool:
    """Detect when BMA253 outputs bit-identical samples continuously across burst reads & recover."""
    if curr is None:
        return False
    if _health_state['val'] != curr:
        if _health_state['val'] is not None:
            _health_state['fail_streak'] = 0
        _health_state['val'] = curr
        _health_state['since'] = now_mono
        _health_state['count'] = 1
        return False
    _health_state['count'] += 1
    if _health_state['count'] < 4:
        return False
    if now_mono - _health_state['since'] < FROZEN_MIN_SECONDS:
        return False
    streak = int(_health_state.get('fail_streak', 0) or 0)
    eff_cooldown = RECOVER_COOLDOWN_SECONDS * (2 ** min(streak, 5))
    if _health_state['last_recover'] and now_mono - _health_state['last_recover'] < eff_cooldown:
        return False
    for _ in range(FROZEN_CONFIRM_SAMPLES):
        sleep_fn(FROZEN_CONFIRM_SLEEP_S)
        curr2 = read_accel()
        if curr2 != curr:
            _health_state['val'] = curr2
            _health_state['since'] = now_mono
            _health_state['count'] = 1
            _health_state['fail_streak'] = 0
            return False
    _health_state['last_recover'] = now_mono
    prev_frozen = _health_state.get('last_frozen_val')
    ad = _resolve_accel_dir()
    if recover_frozen_accel(ad, sleep_fn=sleep_fn, frozen_val=curr):
        after = read_accel()
        if after == curr and prev_frozen == curr:
            _health_state['fail_streak'] = min(6, streak + 1)
        elif after != curr:
            _health_state['fail_streak'] = 0
        _health_state['last_frozen_val'] = curr
        _health_state['val'] = None
        _health_state['since'] = now_mono
        _health_state['count'] = 0
        return True
    return False


_active_touch_fd = None


def _close_active_touch_fd() -> None:
    global _active_touch_fd
    fd = _active_touch_fd
    _active_touch_fd = None
    if fd is not None:
        try:
            os.close(fd)
        except Exception:
            pass


def _resolve_touch_event() -> str:
    if TOUCH_EVENT != '/dev/input/event1' and os.path.exists(TOUCH_EVENT):
        return TOUCH_EVENT
    for ev_dir in sorted(glob.glob('/sys/bus/i2c/devices/2-0038/input/input*/event*')):
        cand = f'/dev/input/{Path(ev_dir).name}'
        if os.path.exists(cand):
            return cand
    for name_p in sorted(glob.glob('/sys/class/input/event*/device/name')):
        try:
            nm = Path(name_p).read_text(encoding='utf-8', errors='ignore').strip().lower()
            if any(k in nm for k in ('himax', 'touchscreen', 'ft5x06', 'ft8', 'focaltech', 'edt')) or nm == 'ts':
                ev_name = Path(name_p).parent.parent.name
                cand = f'/dev/input/{ev_name}'
                if os.path.exists(cand):
                    return cand
        except OSError:
            pass
    return TOUCH_EVENT


def main() -> int:
    ad0 = _resolve_accel_dir()
    if ad0 is None:
        log('accelerometer path missing at startup; touch-to-wake active, will retry accel probe')
    else:
        pin_accel_power_on(ad0)

    log('starting as root service (zero I2C poll while screen is on)')

    stop_event = threading.Event()
    for _sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(_sig, lambda *_: stop_event.set())

    touch_fd = None
    last_touch_open = None
    prev_off = False
    off_since = 0.0
    touch_carry = b''
    on_ticks = 0

    global last_accel, _last_touch_mono, _active_touch_fd
    last_accel = None

    try:
        while not stop_event.is_set():
            if touch_fd is not None and _active_touch_fd is None:
                touch_fd = None
                last_touch_open = None
            if _health_state.get('touch_reopen'):
                _health_state['touch_reopen'] = False
                if touch_fd is not None:
                    try:
                        os.close(touch_fd)
                    except Exception:
                        pass
                    touch_fd = None
                _active_touch_fd = None
                last_touch_open = None
            if touch_fd is None and (last_touch_open is None or time.monotonic() - last_touch_open >= 5.0):
                last_touch_open = time.monotonic()
                try:
                    ev_path = _resolve_touch_event()
                    touch_fd = os.open(ev_path, os.O_RDONLY | os.O_NONBLOCK)
                    _active_touch_fd = touch_fd
                    log(f'touch input opened ({ev_path})')
                except Exception as e:
                    log(f'cannot open touch device: {e}')
                    touch_fd = None
                    _active_touch_fd = None

            off = screen_is_off()
            entered_off = off and not prev_off
            prev_off = off
            if entered_off:
                off_since = time.monotonic()
                touch_carry = b''
            elif not off:
                off_since = 0.0
                touch_carry = b''
            had_touch = False
            if touch_fd is not None and off:
                try:
                    ready, _, _ = select.select([touch_fd], [], [], 0 if entered_off else POLL_SECONDS)
                    if ready:
                        got_touch = False
                        while True:
                            try:
                                chunk = os.read(touch_fd, 4096)
                                if not chunk:
                                    raise OSError(errno.ENODEV, 'touch device EOF')
                                if not entered_off:
                                    pressed, touch_carry = _extract_touch_down(chunk, touch_carry)
                                    if pressed:
                                        got_touch = True
                            except BlockingIOError:
                                break
                            except OSError as e:
                                if e.errno not in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EINTR):
                                    raise
                                break
                        if entered_off:
                            touch_carry = b''
                        elif got_touch:
                            _last_touch_mono = time.monotonic()
                        if not entered_off:
                            had_touch = True
                            if off and got_touch and (time.monotonic() - off_since) >= OFF_TOUCH_GRACE_SECONDS and wake_display('touch'):
                                continue
                except Exception as e:
                    log(f'touch read error: {e}')
                    try:
                        os.close(touch_fd)
                    except Exception:
                        pass
                    touch_fd = None
                    _active_touch_fd = None

            if not off:
                if touch_fd is not None:
                    try:
                        ready_on, _, _ = select.select([touch_fd], [], [], 0)
                        if ready_on:
                            got_on_touch = False
                            while True:
                                try:
                                    if not os.read(touch_fd, 4096):
                                        raise OSError(errno.ENODEV, 'touch device EOF')
                                    got_on_touch = True
                                except BlockingIOError:
                                    break
                                except OSError as e:
                                    if e.errno not in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EINTR):
                                        raise
                                    break
                            if got_on_touch:
                                _last_touch_mono = time.monotonic()
                    except Exception as e:
                        log(f'touch read error (awake): {e}')
                        try:
                            os.close(touch_fd)
                        except Exception:
                            pass
                        touch_fd = None
                        _active_touch_fd = None
                last_accel = None
                on_ticks += 1
                if on_ticks >= FROZEN_CHECK_ON_TICKS:
                    on_ticks = 0
                    if check_accel_health(read_accel(), time.monotonic()):
                        _health_state['val'] = None
                stop_event.wait(IDLE_ON_SECONDS)
                continue

            on_ticks = 0
            curr = read_accel()
            if check_accel_health(curr, time.monotonic()):
                curr = read_accel()
                if curr is not None:
                    last_accel = curr
            if curr is not None and last_accel is not None:
                moved, deltas = motion_detected(curr, last_accel)
                if moved:
                    wake_display(f'accel d={deltas}')
            if curr is not None:
                last_accel = curr

            if touch_fd is None or had_touch:
                stop_event.wait(POLL_SECONDS)
    finally:
        _active_touch_fd = None
        if touch_fd is not None:
            try:
                os.close(touch_fd)
            except Exception:
                pass


if __name__ == '__main__':
    try:   # 2026-12-12 Claude：设置里换了时区，按 time.localtime() 算的夜间时段跟着变，不用重启
        import thinksmart_tz
        thinksmart_tz.follow_system_timezone()
    except Exception:
        pass
    raise SystemExit(main())
