#!/usr/bin/env python3
"""
Input-idle screen blanker + ALS auto-brightness for CD-18781Y.
- Evaluates screen-off and screensaver independently against local time and last input.
- Suspends WebKitWebProcess CPU rendering while the screen is blanked (dropping idle CPU
  from ~90% to ~0%) and immediately resumes it on any wake event (touch, motion, proximity,
  voice wake word, AirPlay mirroring, Intercom video call, or service shutdown).
- While screen is on: adjusts brightness from ALS every ALS_INTERVAL seconds
- 2026-11-12: lit in the night (00:00-06:30) or on the sleep night view -> the lowest level; 温柔叫醒: from the
  screen's own level up to 50%, back to normal afterwards; a touch stops it (and the birds)
"""

import ctypes
import errno
import os
import stat
import sys
import time
import glob
import math
import select
import signal
import struct
import logging
import subprocess
import json
import statistics
import socket
from pathlib import Path
from thinksmart_display import MODE_PATH, PREVIEW_SOCKET, automatic_for, read_json, ambient, BrightnessPreview, in_idle_window, valid_idle_window

IDLE_TIMEOUT     = 1800     # seconds before blanking
POLL_INTERVAL    = 0.2      # a wake word must light the screen before the chime ends
RUNTIME_DIR      = Path(os.environ.get("XDG_RUNTIME_DIR", "/run/user/1000"))
HINT_PATH        = RUNTIME_DIR / "thinksmart-screen.json"
PHASE_SOCKET     = RUNTIME_DIR / "thinksmart-screen-phase.sock"
MIRROR_FLAG_PATH = RUNTIME_DIR / "uxplay-mirroring-active"
INTERCOM_FLAG_PATH = RUNTIME_DIR / "intercom-call-active"
USER_BRIGHTNESS_PATH = RUNTIME_DIR / "user_brightness"
LEGACY_USER_BRIGHTNESS_PATH = Path("/tmp/user_brightness")
BACKLIGHT_PATH   = "/sys/class/backlight/backlight/brightness"
MAX_BRIGHTNESS   = 4095
MIN_BRIGHTNESS   = 2000     # readable automatic floor; WLED goes dark below ~1200
BLANK_BRIGHTNESS = 10
PHYSICAL_BLANK_BRIGHTNESS = 0   # hardware WLED cutoff (MOD_EN=0), used for automatic power-off
DIM_BRIGHTNESS   = 1600     # sleep hours (WLED goes dark below ~1200)
MANUAL_MIN       = 1400     # the user's 0% (hint "brightness"); thinksmart-client mirrors it
NIGHT_FROM, NIGHT_TO = (0, 0), (6, 30)   # 11-12: the night, every day
NIGHT_LEVEL      = MANUAL_MIN   # a screen lit in the night / on the sleep night view starts here
NIGHT_VIEW_PATH  = RUNTIME_DIR / "thinksmart-night-view"     # {"until": epoch}: the music service's night view is up
SUNRISE_PATH     = RUNTIME_DIR / "thinksmart-sunrise.json"   # {"start", "ramp", "hold"}: 温柔叫醒
FLAG_RECHECK     = 1.0      # seconds between looks at those two files
NIGHT_TEST       = False    # the regression suites can switch the night rules on with their own paths
ALS_PATH         = "/tmp/als_lux"
ALS_INTERVAL     = 3.0     # seconds between ALS adjustments
ALS_WAKE_COOL    = 4.0      # seconds after wake before ALS kicks in
RENDER_RECHECK   = 2.0      # catch a renderer replaced while the screen is blank
CLOCK_PULSE_SECONDS = 1.5   # brief quiet unpause at each minute boundary so the clock updates while blanked
# Existing style brightness remains the default. Screen power belongs to the idle rule.
SAVER_FIXED_MIN_STYLES = ("classic", "flip", "muse", "black")
SAVER_NIGHT_FROM, SAVER_NIGHT_TO = (23, 0), (6, 30)
BLANK_PAINT_GRACE_SEC = 0.55
SAVER_TOUCH_DEFER_SEC = 0.70
SAVER_PREVIEW_GRACE_SEC = 0.65
SAVER_KEEP_GRACE_SEC = 0.80
_TOUCH_EVENT_RDEVS = set()
_EXTRA_SELECT_FDS = []
PROC_ROOT       = Path("/proc")
INPUT_DEVICES_PATH = Path("/proc/bus/input/devices")
ALS_DEADBAND     = 65      # only adjust if target differs by this much
# Automatic brightness as (sensor lux, panel %) anchors, interpolated on a log scale; the panel %
# maps to the backlight exactly like the user's manual level (0% = 1400 ... 100% = 4095).
# The VCNL4200 sits behind the dark bezel and reads far below true room light: on 2026-11-05
# the user lowered the dark-room floor to 0% (0.1 lux); on 2026-12-09 the user noted ordinary
# daytime indoor light (~4.0 lux, previously pegged at 100%) is too bright and ~70% feels right,
# leaving headroom up to 15.0 lux -> 100%.
AUTO_CURVE       = ((0.1, 0), (0.35, 25), (1.0, 45), (4.0, 70), (15.0, 100))
_AUTO_CURVE_LOG  = tuple(
    (x0, y0, x1, y1, math.log10(x0), math.log10(x1) - math.log10(x0))
    for (x0, y0), (x1, y1) in zip(AUTO_CURVE, AUTO_CURVE[1:])
)
ALS_STEP_UP      = 500     # brighten fast when the lights come on
ALS_STEP_DOWN    = 160     # dim gently when it gets dark
ALS_HOLD         = 60      # smoothed-target changes smaller than this (~2%) are ignored
ALS_SNAP         = 150     # within this distance, go straight to the target
ALS_MEDIAN       = 3       # a change must last through this many readings (3 s apart)


logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    handlers=[logging.StreamHandler(sys.stdout)]
)
logger = logging.getLogger(__name__)


def _read_small_text(path, max_bytes=16384):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(str(path), flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, "not a regular file")
        chunks = []
        rem = max_bytes + 1
        while rem > 0:
            chunk = os.read(fd, min(4096, rem))
            if not chunk:
                break
            chunks.append(chunk)
            rem -= len(chunk)
        data = b"".join(chunks)
        if len(data) > max_bytes:
            raise ValueError("file too large")
        return data.decode("utf-8", errors="replace")
    finally:
        os.close(fd)


_LAST_PHASE_STATE = None


def write_screen_phase_state(phase, style=None, *, level="style", scheduled=False, preview=False,
                             idle_since=None, activity_seq=0):
    """Write lightweight tmpfs phase state so display readers know when classic/flip holds fixed 0% (MANUAL_MIN)."""
    global _LAST_PHASE_STATE
    st_str = style if style in ("classic", "flip", "photo", "market", "muse", "black") else ""
    fixed_min = phase == "saver" and level == "style" and st_str in SAVER_FIXED_MIN_STYLES
    payload = {"phase": phase, "style": st_str, "fixed_min": fixed_min}
    if phase == "saver" and preview:
        payload["preview"] = True
    if phase == "saver" and type(level) is int:
        payload["custom_level"] = True
    if phase == "blank" and scheduled:
        payload["scheduled"] = True
    if idle_since is not None and (scheduled or (phase == "saver" and not preview)):
        payload.update(idle_since=idle_since, activity_seq=activity_seq or 0)
    path = HINT_PATH.parent / "thinksmart-screen-phase.json"
    if _LAST_PHASE_STATE == (str(path), payload) and path.exists():
        return
    tmp = HINT_PATH.parent / f".thinksmart-screen-phase.json.{os.getpid()}.tmp"
    try:
        if path.is_symlink():
            return
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o644)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(payload) + "\n")
        os.replace(tmp, path)
        _LAST_PHASE_STATE = (str(path), payload)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def read_user_brightness() -> int:
    for p in (USER_BRIGHTNESS_PATH, LEGACY_USER_BRIGHTNESS_PATH):
        try:
            val = int(_read_small_text(p, 64).strip())
            if BLANK_BRIGHTNESS < val <= MAX_BRIGHTNESS:
                return val
        except Exception:
            pass
    return MAX_BRIGHTNESS


def write_user_brightness(val: int):
    if USER_BRIGHTNESS_PATH == RUNTIME_DIR / "user_brightness" and HINT_PATH.parent != RUNTIME_DIR:
        return
    try:
        if USER_BRIGHTNESS_PATH.is_symlink():
            return
        tmp = USER_BRIGHTNESS_PATH.with_suffix(".tmp")
        if tmp.is_symlink():
            return
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(tmp), flags, 0o644)
        try:
            os.write(fd, f"{int(val)}\n".encode("ascii"))
        finally:
            os.close(fd)
        os.replace(tmp, USER_BRIGHTNESS_PATH)
    except Exception:
        pass


_BLANK_PAUSE_MEMO = [0.0, ()]


def set_blank_render_paused(paused: bool, quiet: bool = False):
    """Pause WebKitWebProcess when screen is dark; resume when waking (unless AirPlay/Intercom owns screen)."""
    if not paused and (MIRROR_FLAG_PATH.exists() or INTERCOM_FLAG_PATH.exists()):
        return
    if not paused:
        _BLANK_PAUSE_MEMO[0] = 0.0
        _BLANK_PAUSE_MEMO[1] = ()
    sig = signal.SIGSTOP if paused else signal.SIGCONT
    my_pid = os.getpid()
    my_uid = os.getuid()
    now_m = time.monotonic()
    if paused and PROC_ROOT == Path("/proc") and _BLANK_PAUSE_MEMO[1] and (now_m - _BLANK_PAUSE_MEMO[0]) < 30.0:
        all_still_paused = True
        for cpid in _BLANK_PAUSE_MEMO[1]:
            try:
                pdir = f"/proc/{cpid}"
                if os.stat(pdir, follow_symlinks=False).st_uid != my_uid:
                    all_still_paused = False
                    break
                with open(f"{pdir}/stat", "r", encoding="utf-8", errors="ignore") as sf:
                    st_ch = sf.read(256).rsplit(")", 1)[1].split(None, 1)[0]
                if st_ch not in ("T", "t"):
                    all_still_paused = False
                    break
            except (OSError, IndexError):
                all_still_paused = False
                break
        if all_still_paused:
            return
    signaled = []
    web_pids = []
    try:
        it = os.scandir(PROC_ROOT)
    except OSError:
        return
    with it:
        for entry in it:
            if not entry.name.isdigit():
                continue
            try:
                pid = int(entry.name)
                if pid == my_pid or entry.stat(follow_symlinks=False).st_uid != my_uid:
                    continue
                with open(os.path.join(entry.path, "cmdline"), "rb") as f:
                    raw_cmd = f.read(512)
                parts = raw_cmd.split(b"\x00")
                argv0 = parts[0]
                is_web = argv0 == b"WebKitWebProcess" or argv0.endswith(b"/WebKitWebProcess")
                is_net = argv0 == b"WebKitNetworkProcess" or argv0.endswith(b"/WebKitNetworkProcess")
                is_kiosk = any(p == b"/usr/local/bin/thinksmart-kiosk.py" or p.endswith(b"/thinksmart-kiosk.py") for p in parts[:4])
                if paused:
                    if not is_web:
                        continue
                    web_pids.append(pid)
                elif not (is_web or is_net or is_kiosk):
                    continue
                with open(os.path.join(entry.path, "stat"), "r", encoding="utf-8", errors="ignore") as f:
                    state = f.read(256).rsplit(")", 1)[1].split(None, 1)[0]
                # No repeated signals/logs for renderers already in the desired state.
                if paused and state in ("T", "t", "Z", "X"):
                    continue
                if not paused and state not in ("T", "t"):
                    continue
                os.kill(pid, sig)
                signaled.append(pid)
            except (OSError, ValueError, IndexError):
                pass
    if paused and PROC_ROOT == Path("/proc") and web_pids:
        _BLANK_PAUSE_MEMO[0] = now_m
        _BLANK_PAUSE_MEMO[1] = tuple(web_pids)
    if signaled and not quiet:
        logger.info(f"WebKitWebProcess {signaled} -> {'PAUSED (blank)' if paused else 'RESUMED (awake)'}")


# 2026-12-26 Claude（r141）：屏幕什么时候亮、什么时候灭、是谁弄的，一次记一行；后台「屏幕与声音」里的「亮屏记录」看的就是它。
SCREEN_LOG_MAX = 48 * 1024


def note_screen(state, by=""):
    """state: on / saver / off, or kept: it should be dark by now and something keeps it on."""
    real = HINT_PATH.parent == RUNTIME_DIR and RUNTIME_DIR.parent == Path("/run/user")
    path = (MODE_PATH if real else HINT_PATH).parent / "screen-log.jsonl"      # a test's own folder otherwise
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            os.write(fd, (json.dumps({"t": int(time.time()), "s": state, "by": str(by)[:24]}, separators=(",", ":")) + "\n").encode())
            full = os.fstat(fd).st_size > SCREEN_LOG_MAX
        finally:
            os.close(fd)
        if full:      # keep the newer half
            newer = path.read_bytes()[-SCREEN_LOG_MAX // 2:]
            tmp = path.with_name(".screen-log.tmp")
            tmp.write_bytes(newer[newer.find(b"\n") + 1:])
            tmp.chmod(0o600)
            tmp.replace(path)
    except OSError:
        pass


def _night_rules():
    return HINT_PATH.parent == RUNTIME_DIR or NIGHT_TEST


def in_night(now=None):
    """00:00-06:30 (NIGHT_FROM-NIGHT_TO), every day."""
    if not _night_rules():
        return False
    lt = time.localtime(time.time() if now is None else now)
    hm = (lt.tm_hour, lt.tm_min)
    return NIGHT_FROM <= hm < NIGHT_TO if NIGHT_FROM <= NIGHT_TO else (hm >= NIGHT_FROM or hm < NIGHT_TO)


def in_saver_night(now=None):
    """Night palette only. Does not control either timer."""
    if not _night_rules():
        return False
    lt = time.localtime(time.time() if now is None else now)
    hm = (lt.tm_hour, lt.tm_min)
    return SAVER_NIGHT_FROM <= hm < SAVER_NIGHT_TO if SAVER_NIGHT_FROM <= SAVER_NIGHT_TO else (hm >= SAVER_NIGHT_FROM or hm < SAVER_NIGHT_TO)


def _resolve_phase_socket():
    if HINT_PATH.parent != RUNTIME_DIR:
        return HINT_PATH.parent / "thinksmart-screen-phase.sock"
    if PHASE_SOCKET.parent != RUNTIME_DIR:
        return RUNTIME_DIR / "thinksmart-screen-phase.sock"
    return PHASE_SOCKET


def notify_screen_phase(phase, night=False, reason="", sock_path=None) -> bool:
    p = Path(sock_path) if sock_path is not None else _resolve_phase_socket()
    try:
        st = os.lstat(str(p))
        if not stat.S_ISSOCK(st.st_mode) or st.st_uid != os.getuid():
            return False
        payload = json.dumps(
            {"phase": str(phase), "night": bool(night), "reason": str(reason or "")},
            separators=(",", ":"),
        ).encode("utf-8")
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.setblocking(False)
            s.sendto(payload, str(p))
        return True
    except OSError:
        return False


_FLAG_JSON_MEMO = {}


def _read_flag_json(path):
    p_str = str(path)
    try:
        st = os.lstat(p_str)
        if not stat.S_ISREG(st.st_mode):
            _FLAG_JSON_MEMO.pop(p_str, None)
            return None
        sig = (st.st_ino, st.st_mtime_ns, st.st_size)
    except OSError:
        _FLAG_JSON_MEMO[p_str] = (None, None)
        return None
    hit = _FLAG_JSON_MEMO.get(p_str)
    if hit is not None and hit[0] == sig:
        return dict(hit[1]) if isinstance(hit[1], dict) else None
    try:
        data = json.loads(_read_small_text(path, 16384))
        val = data if isinstance(data, dict) else None
    except (OSError, ValueError):
        val = None
    if len(_FLAG_JSON_MEMO) > 16:
        _FLAG_JSON_MEMO.clear()
    _FLAG_JSON_MEMO[p_str] = (sig, dict(val) if isinstance(val, dict) else None)
    return val


def _num(v):
    return type(v) in (int, float) and math.isfinite(v)


def read_night_view(now=None):
    """The sleep page's night view is up (an old flag past its "until" counts as gone)."""
    if not _night_rules():
        return False
    data = _read_flag_json(NIGHT_VIEW_PATH)
    until = data.get("until") if data else None
    return _num(until) and (time.time() if now is None else now) < until


def kiosk_recycle_active(now=None, flag_path=None):
    """Temporary unpause window while kiosk recycles an overgrown renderer during blanked night hours."""
    p = HINT_PATH.parent / "thinksmart-kiosk-recycle" if flag_path is None else Path(flag_path)
    data = _read_flag_json(p)
    until = data.get("until") if data else None
    cur = time.time() if now is None else now
    return _num(until) and cur < until <= cur + 60.0


def read_sunrise(now=None):
    """温柔叫醒 while it is due: {"start", "ramp", "hold", "max", "stopped"} (epoch seconds / seconds / panel %), else None."""
    if not _night_rules():
        return None
    data = _read_flag_json(SUNRISE_PATH)
    if not data:
        return None
    start, ramp, hold = data.get("start"), data.get("ramp"), data.get("hold")
    if not (_num(start) and _num(ramp) and _num(hold)) or not (0 < ramp <= 3600 and 0 <= hold <= 7200):
        return None
    mx = data.get("max")
    mx = float(mx) if _num(mx) and 0 <= mx <= 100 else 50.0
    now = time.time() if now is None else now
    if not (start <= now < start + ramp + hold):
        return None
    return {"start": float(start), "ramp": float(ramp), "hold": float(hold), "max": mx, "stopped": "stopped" in data}


def sunrise_mark_stopped(start):
    """A touch: the music service stops the birds when it sees this."""
    data = _read_flag_json(SUNRISE_PATH)
    if not data or data.get("start") != start or "stopped" in data:
        return
    data["stopped"] = int(time.time())
    try:
        if SUNRISE_PATH.is_symlink():
            return
        tmp = SUNRISE_PATH.with_name("." + SUNRISE_PATH.name + ".blk")
        if tmp.is_symlink():
            return
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(tmp), flags, 0o644)
        try:
            os.write(fd, json.dumps(data).encode("utf-8"))
        finally:
            os.close(fd)
        os.replace(tmp, SUNRISE_PATH)
    except OSError:
        pass


def sunrise_level(sr, now=None):
    """From the screen's own level ("from") up to "to" over the ramp, slow at first like the dawn."""
    now = time.time() if now is None else now
    x = max(0.0, min(1.0, (now - sr["start"]) / sr["ramp"]))
    return round(sr["from"] + (sr["to"] - sr["from"]) * x * x)


def lux_to_level(lux):
    """Panel percentage for a sensor reading (AUTO_CURVE, log-interpolated)."""
    lux = max(0.0, float(lux))
    if lux <= AUTO_CURVE[0][0]:
        return float(AUTO_CURVE[0][1])
    if lux >= AUTO_CURVE[-1][0]:
        return float(AUTO_CURVE[-1][1])
    for x0, y0, x1, y1, log_x0, log_span in _AUTO_CURVE_LOG:
        if x0 <= lux <= x1:
            t = (math.log10(lux) - log_x0) / log_span
            return y0 + (y1 - y0) * t
    return float(AUTO_CURVE[-1][1])


def lux_to_brightness(lux):
    return manual_brightness(lux_to_level(lux))


def next_brightness(current, target):
    """One adjustment step toward target: fast up, gentle down, nothing inside the deadband."""
    diff = target - current
    if abs(diff) < ALS_HOLD:
        return current
    if abs(diff) <= ALS_SNAP:
        return target
    step = min(ALS_STEP_UP, diff * 0.5) if diff > 0 else max(-ALS_STEP_DOWN, diff * 0.4)
    return round(current + step)


class AmbientFilter:
    """Median of the last ALS_MEDIAN readings (a passing shadow or flash is ignored), then a
    log-domain average that follows brighter light quickly and darker light slowly."""
    def __init__(self):
        self.samples, self.value, self.at = [], None, None

    def add(self, lux, now):
        if self.at is None or now - self.at > 30:     # stale: was manual / screen off; start over
            self.samples, self.value = [], None
        self.at = now
        self.samples = (self.samples + [max(0.0, float(lux))])[-ALS_MEDIAN:]
        m = math.log10(statistics.median(self.samples) + 0.02)
        if self.value is None:
            self.value = m
        else:
            self.value += (0.6 if m > self.value else 0.3) * (m - self.value)
        return max(0.0, 10 ** self.value - 0.02)


def manual_brightness(percent):
    """The user's 0-100 as a backlight level, or None (automatic) for anything else."""
    if isinstance(percent, bool) or not isinstance(percent, (int, float)) or not math.isfinite(percent):
        return None
    return MANUAL_MIN + round((MAX_BRIGHTNESS - MANUAL_MIN) * max(0, min(100, percent)) / 100)


def read_als():
    return ambient()


_BACKLIGHT_FD = {'path': None, 'fd': None}


def get_brightness():
    if BACKLIGHT_PATH == "/sys/class/backlight/backlight/brightness":
        fd = _BACKLIGHT_FD.get('fd') if _BACKLIGHT_FD.get('path') == BACKLIGHT_PATH else None
        try:
            if fd is None:
                old_fd = _BACKLIGHT_FD.get('fd')
                if old_fd is not None:
                    try:
                        os.close(old_fd)
                    except OSError:
                        pass
                fd = os.open(BACKLIGHT_PATH, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0))
                _BACKLIGHT_FD['path'] = BACKLIGHT_PATH
                _BACKLIGHT_FD['fd'] = fd
            return int(os.pread(fd, 32, 0).strip())
        except Exception:
            old_fd = _BACKLIGHT_FD.get('fd')
            _BACKLIGHT_FD['fd'] = None
            _BACKLIGHT_FD['path'] = None
            if old_fd is not None:
                try:
                    os.close(old_fd)
                except OSError:
                    pass
    try:
        return int(_read_small_text(BACKLIGHT_PATH, 64).strip())
    except Exception:
        return None


def set_brightness(val):
    if BACKLIGHT_PATH == "/sys/class/backlight/backlight/brightness" and HINT_PATH.parent != RUNTIME_DIR:
        return True
    try:
        bp = Path(BACKLIGHT_PATH)
        if bp.is_symlink():
            logger.warning("Refusing symlink backlight path")
            return False
        bp.write_text(str(val) + "\n")
        return True
    except PermissionError:
        try:
            r = subprocess.run(["sudo", "-n", "tee", BACKLIGHT_PATH],
                               input=str(val) + "\n", text=True,
                               capture_output=True, timeout=2)
            return r.returncode == 0
        except Exception as e:
            logger.warning(f"set_brightness({val}) sudo fallback failed: {e}")
            return False
    except Exception as e:
        logger.warning(f"set_brightness({val}) failed: {e}")
        return False


def write_power_level(level, *, interactive):
    # A one-shot command cannot safely be replayed on a future tick. Allow
    # one short retry for a fast sysfs failure, never repeat a slow timeout.
    if not interactive:
        return set_brightness(level)
    started = time.monotonic()
    if set_brightness(level):
        return True
    if time.monotonic() - started >= 0.1:
        return False
    time.sleep(0.02)
    return set_brightness(level)


def read_hint(last_sig):
    """The voice client's hint, if it changed since last_sig: (sig, hint dict or None)."""
    try:
        st = HINT_PATH.stat()
        sig = (st.st_ino, st.st_mtime_ns, st.st_size)
    except FileNotFoundError:
        return None, None
    except OSError:
        return last_sig, None
    if sig == last_sig:
        return last_sig, None
    try:
        data = json.loads(_read_small_text(HINT_PATH, 16384))
        return sig, (data if isinstance(data, dict) else None)
    except Exception:
        return last_sig, None


def read_mode(last_sig, last_mode):
    """Cached read of MODE_PATH; avoids opening/parsing eMMC JSON on every 200ms poll tick."""
    try:
        st = MODE_PATH.stat()
        sig = (st.st_ino, st.st_mtime_ns, st.st_size)
    except FileNotFoundError:
        return None, {}
    except OSError:
        return last_sig, last_mode
    if sig == last_sig:
        return last_sig, last_mode
    try:
        data = json.loads(_read_small_text(MODE_PATH, 65536))
        return sig, (data if isinstance(data, dict) else {})
    except Exception:
        return last_sig, last_mode


_TOUCH_NAME_HINTS = ("ft5x06", "touchscreen", "touch", "goodix", "gt9", "focaltech", "edt-ft")


def _refresh_touch_rdevs():
    _TOUCH_EVENT_RDEVS.clear()
    try:
        blocks = Path(INPUT_DEVICES_PATH).read_text(encoding="utf-8", errors="ignore").split("\n\n")
    except OSError:
        return
    for block in blocks:
        low = block.lower()
        is_touch = any(k in low for k in _TOUCH_NAME_HINTS)
        if not is_touch:
            for line in block.splitlines():
                s = line.strip()
                if s.startswith("B: PROP="):
                    try:
                        prop_val = int(s.split("=", 1)[1].strip().split()[0], 16)
                        if prop_val & 2:
                            is_touch = True
                            break
                    except (ValueError, IndexError):
                        pass
        if not is_touch:
            continue
        for line in block.splitlines():
            s = line.strip()
            if not s.startswith("H:"):
                continue
            handlers_part = s.split("=", 1)[1] if "=" in s else s[2:]
            for word in handlers_part.split():
                if word.startswith("event") and word[5:].isdigit():
                    try:
                        st = os.stat(f"/dev/input/{word}")
                        if stat.S_ISCHR(st.st_mode):
                            _TOUCH_EVENT_RDEVS.add(st.st_rdev)
                    except OSError:
                        pass


def open_input_devices():
    _refresh_touch_rdevs()
    fds = []
    for path in glob.glob("/dev/input/event*"):
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
            fds.append(fd)
        except Exception:
            pass
    return fds


def rescan_input_devices(existing_fds):
    _refresh_touch_rdevs()
    open_rdevs = set()
    for fd in existing_fds:
        try:
            open_rdevs.add(os.fstat(fd).st_rdev)
        except OSError:
            pass
    added = []
    for path in glob.glob("/dev/input/event*"):
        try:
            st = os.stat(path)
            if not stat.S_ISCHR(st.st_mode) or st.st_rdev in open_rdevs:
                continue
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
            added.append(fd)
            open_rdevs.add(st.st_rdev)
        except Exception:
            pass
    return added


def _open_runtime_inotify(*dirs):
    try:
        libc = ctypes.CDLL(None)
        ifd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if ifd < 0:
            return None
        mask = 0x00000008 | 0x00000080 | 0x00000100 | 0x00000200
        added = 0
        for d in dirs:
            if d and os.path.isdir(d):
                wd = libc.inotify_add_watch(ifd, os.fsencode(d), mask)
                if wd >= 0:
                    added += 1
        if added > 0:
            return ifd
        os.close(ifd)
    except Exception:
        pass
    return None


def drain(fds, timeout=0, preview=None):
    wake_fd = preview.channel.fileno() if (preview is not None and preview.channel is not None) else None
    extra = [fd for fd in _EXTRA_SELECT_FDS if fd not in fds and fd != wake_fd]
    watched = list(fds) + ([wake_fd] if wake_fd is not None else []) + extra
    if not watched:
        time.sleep(timeout)
        return False
    ready, _, _ = select.select(watched, [], [], timeout)
    had_ev = False
    drain.dev_event = False
    drain.touch_event = False
    drain.non_touch_event = False
    drain.fs_event = False
    drain.dev_lost = False
    for fd in ready:
        if fd == wake_fd:
            if preview.receive():
                had_ev = True
                drain.non_touch_event = True
        elif fd in extra:
            while True:
                try:
                    ev_buf = os.read(fd, 4096)
                    if not ev_buf:
                        break
                    als_only = False
                    if len(ev_buf) >= 16:
                        off = 0
                        ok_parse = True
                        saw_any = False
                        while off + 16 <= len(ev_buf):
                            _, _, _, nlen = struct.unpack_from('iIII', ev_buf, off)
                            off += 16
                            if off + nlen > len(ev_buf):
                                ok_parse = False
                                break
                            nm = ev_buf[off:off + nlen].rstrip(b'\x00')
                            off += nlen
                            saw_any = True
                            if (nm not in (b'thinksmart-als.json', b'user_brightness', b'user_brightness.tmp', b'thinksmart-screen-phase.json', b'screen-log.jsonl')
                                    and not nm.startswith(b'.thinksmart-als.json.')
                                    and not nm.startswith(b'.thinksmart-screen-phase.json.')):
                                ok_parse = False
                                break
                        als_only = ok_parse and saw_any and off == len(ev_buf)
                    if not als_only:
                        drain.fs_event = True
                except OSError as e:
                    if e.errno not in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EINTR):
                        try:
                            _EXTRA_SELECT_FDS.remove(fd)
                        except ValueError:
                            pass
                        try:
                            os.close(fd)
                        except OSError:
                            pass
                    break
        else:
            while True:
                try:
                    data = os.read(fd, 4096)
                    if not data:
                        drain.dev_lost = True
                        if fd in fds:
                            fds.remove(fd)
                        try:
                            os.close(fd)
                        except OSError:
                            pass
                        break
                    had_ev = True
                    drain.dev_event = True
                    try:
                        if _TOUCH_EVENT_RDEVS and os.fstat(fd).st_rdev in _TOUCH_EVENT_RDEVS:
                            drain.touch_event = True
                        else:
                            drain.non_touch_event = True
                    except OSError:
                        drain.non_touch_event = True
                except OSError as e:
                    if e.errno not in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EINTR):
                        drain.dev_lost = True
                        if fd in fds:
                            fds.remove(fd)
                        try:
                            os.close(fd)
                        except OSError:
                            pass
                    break
    return had_ev


def _run(preview=None):
    logger.info(f"Idle blanker started -- timeout={IDLE_TIMEOUT}s, ALS interval={ALS_INTERVAL}s")
    fds = open_input_devices()
    logger.info(f"Watching {len(fds)} input device(s) ({len(_TOUCH_EVENT_RDEVS)} touchscreen)")
    ifd = _open_runtime_inotify(RUNTIME_DIR, MODE_PATH.parent) if HINT_PATH.parent == RUNTIME_DIR else None
    if ifd is not None:
        _EXTRA_SELECT_FDS.append(ifd)
    try:
        _run_loop(fds, preview)
    finally:
        if ifd is not None:
            try:
                _EXTRA_SELECT_FDS.remove(ifd)
            except ValueError:
                pass
            try:
                os.close(ifd)
            except OSError:
                pass
        for fd in fds:
            try:
                os.close(fd)
            except OSError:
                pass


def _run_loop(fds, preview=None):

    cur_init_bl = get_brightness()
    last_input    = time.monotonic()
    last_render_check = None
    last_logged_als = None
    last_als      = None
    last_wake     = None
    blanked       = bool(cur_init_bl is not None and cur_init_bl <= BLANK_BRIGHTNESS)
    physical_blank = bool(cur_init_bl is not None and cur_init_bl <= PHYSICAL_BLANK_BRIGHTNESS)
    last_blank_clock_min = int(time.time() // 60)
    clock_pulse_until    = None
    target_brightness = read_user_brightness()
    last_written_ub = None
    als_filter    = AmbientFilter()
    hint_mtime    = None
    hint_seq      = None
    init_hint     = read_json(HINT_PATH)
    last_blank_seq = init_hint.get("blank_seq") if isinstance(init_hint, dict) and type(init_hint.get("blank_seq")) is int else None
    last_saver_preview_seq = init_hint.get("saver_preview_seq") if isinstance(init_hint, dict) and type(init_hint.get("saver_preview_seq")) is int else None
    last_saver_keep_seq = init_hint.get("saver_keep_seq") if isinstance(init_hint, dict) and type(init_hint.get("saver_keep_seq")) is int else None
    if blanked and isinstance(init_hint, dict) and not init_hint.get("client_hold", init_hint.get("hold")):
        # Ignore a pre-restart wake, even if the old aggregate hold still
        # included a call. Active calls use their own live markers below.
        hint_seq = init_hint.get("seq")
    mode_sig      = None
    mode_data     = {}
    hold          = False          # a voice conversation is going: never blank
    ui_hold       = False          # UI focus/CoWrite/QR hold: prevent idle auto-saver/auto-blank
    dim           = False          # the voice client's sleep hours
    preview_level = None
    client_level  = 100
    manual        = None           # the user's backlight level (hint "brightness"), None: auto
    idle_timeout  = IDLE_TIMEOUT   # the user's screen-off (hint "idle"), 0: never
    timeout       = IDLE_TIMEOUT   # shortened after a conversation, back to normal on touch
    saver_suspended = False        # full-screen photos keep their own brightness, not a power hold
    saver_after   = 0              # seconds before displaying the screensaver, 0: off
    idle_window = saver_window = None
    wake_at_end = False
    saver_level = "style"
    # Remember our own scheduled blanks over a service update. Never claim a manual/external blank.
    prev_phase = read_json(HINT_PATH.parent / "thinksmart-screen-phase.json")
    scheduled_blank = blanked and prev_phase.get("phase") == "blank" and prev_phase.get("scheduled") is True
    # This file lives in /run. A monotonic timestamp is valid across a service
    # restart, never across boots. Do not restore a preview or a superseded timer.
    was_saver = prev_phase.get("phase") == "saver"
    since = prev_phase.get("idle_since")
    resume_idle = ((scheduled_blank or (was_saver and not blanked and cur_init_bl is not None))
                   and "idle_window" in init_hint and not prev_phase.get("preview")
                   and not init_hint.get("client_hold", init_hint.get("hold"))
                   and type(since) in (float, int) and 0 <= since <= last_input
                   and type(prev_phase.get("activity_seq")) is int
                   and prev_phase["activity_seq"] == init_hint.get("seq", 0))
    if resume_idle:
        last_input, hint_seq = since, prev_phase["activity_seq"]
    wake_retry_at, wake_retry_delay = 0.0, 1.0
    new_rules = False
    saver_style   = "flip"
    saver_preview_style = ""
    saver_active  = was_saver and resume_idle
    saver_is_preview = False
    saver_notified_night = None
    saver_touch_wake_at = None
    saver_touch_ignore_until = 0.0
    night_view    = False          # evaluated on first tick so pre-existing night-view applies NIGHT_LEVEL
    night_hold    = bool(not blanked and (read_night_view() or in_night()) and read_sunrise() is None)
    sunrise       = None           # 温柔叫醒 in progress
    sunrise_seen  = None           # start of the last one handled
    sunrise_lvl   = None
    last_flags    = None
    back          = None           # after the wake-up: a short fade back to the user's own level
    hint_by       = ""             # who lit or holds the screen through the voice client's hint, and which page holds it
    ui_by         = ""
    quiet_from    = last_input     # the last touch, wake or call; a hold keeps moving last_input, never this one
    kept          = False          # "kept" is written once per quiet stretch
    note_screen("off" if blanked else "saver" if saver_active else "on", "start")

    if blanked and not (MIRROR_FLAG_PATH.exists() or INTERCOM_FLAG_PATH.exists()):
        set_blank_render_paused(True)
    elif not blanked:
        set_blank_render_paused(False)
        if night_hold and not saver_active and cur_init_bl != NIGHT_LEVEL:
            set_brightness(NIGHT_LEVEL)
            target_brightness = NIGHT_LEVEL
    if not saver_active:
        write_screen_phase_state("blank" if blanked else "awake", saver_style, scheduled=scheduled_blank,
                                 idle_since=last_input if resume_idle else None, activity_seq=hint_seq)

    def awake_brightness():
        return NIGHT_LEVEL if night_hold else normal_brightness()

    def _active_saver_style():
        return saver_preview_style if (saver_is_preview and saver_preview_style) else saver_style

    def saver_follows_system():
        return saver_level == "system" or (saver_level == "style" and _active_saver_style() not in SAVER_FIXED_MIN_STYLES)

    def _dim_for_saver(bl):
        if saver_follows_system():
            return bl
        return manual_brightness(saver_level) if type(saver_level) is int else MANUAL_MIN

    def saver_brightness():
        return _dim_for_saver(awake_brightness())

    def lit(by):
        nonlocal quiet_from, kept
        quiet_from, kept = time.monotonic(), False
        note_screen("on", by)

    def input_by():
        """Which input it was: the glass, a key, or a program over the socket."""
        if getattr(drain, "touch_event", False):
            return "touch"
        if getattr(drain, "dev_event", False):
            return "key"
        return (preview.by if preview is not None else "") or "page"

    # The phase socket is nonblocking. If the client is restarting or the
    # socket is full, resend only the latest state, never an old user action.
    phase_retry = level_retry = blank_retry = None

    def publish_phase(phase, night, reason, delay=1.0):
        nonlocal phase_retry
        if notify_screen_phase(phase, night=night, reason=reason):
            phase_retry = None
            return True
        phase_retry = (time.monotonic() + delay, phase, night, reason, min(30.0, delay * 2))
        return False

    if was_saver and not saver_active:
        publish_phase("blank" if blanked else "awake", night=night_hold, reason="restart")

    def save_saver_phase():
        write_screen_phase_state("saver", _active_saver_style(), level=saver_level, preview=saver_is_preview,
                                 idle_since=last_input if new_rules else None, activity_seq=hint_seq)

    def apply_lit_level(level, delay=1.0):
        nonlocal level_retry
        level_retry = None if set_brightness(level) else (
            time.monotonic() + delay, level, min(30.0, delay * 2))

    def enter_saver(why, reason="idle", *, ready_bl=None):
        nonlocal saver_active, saver_is_preview, saver_notified_night, saver_touch_wake_at, saver_touch_ignore_until, target_brightness
        nonlocal blanked, physical_blank, scheduled_blank, clock_pulse_until
        if blanked and reason != "preview":
            return False
        saver_is_preview = (reason == "preview")
        sv_bl = saver_brightness() if ready_bl is None else ready_bl
        if blanked:
            # A one-shot preview must not consume the scheduled morning
            # wake or turn a failed manual preview into a delayed wake.
            if not set_brightness(sv_bl):
                saver_is_preview = False
                publish_phase("blank", night=bool(night_hold or in_saver_night()), reason="preview_failed")
                return False
            ready_bl = sv_bl
            clock_pulse_until = None
            physical_blank = scheduled_blank = blanked = False
            set_blank_render_paused(False)
        saver_active = True
        now_s = time.monotonic()
        saver_touch_wake_at = None
        saver_touch_ignore_until = (now_s + SAVER_PREVIEW_GRACE_SEC) if reason == "preview" else 0.0
        logger.info(f"{why} -- entering screensaver (style={_active_saver_style()}, bl={sv_bl})")
        save_saver_phase()
        if ready_bl is None:
            apply_lit_level(sv_bl)
        target_brightness = sv_bl
        saver_notified_night = bool(night_hold or in_saver_night())
        publish_phase("saver", night=saver_notified_night, reason=reason)
        note_screen("saver", reason)
        return True

    def exit_saver(why, restore_bl=True, by=""):
        nonlocal saver_active, saver_is_preview, saver_notified_night, saver_touch_wake_at, saver_touch_ignore_until, target_brightness, last_wake
        saver_touch_wake_at = None
        saver_touch_ignore_until = 0.0
        saver_is_preview = False
        saver_notified_night = None
        if not saver_active:
            return
        logger.info(f"{why} -- exiting screensaver")
        saver_active = False
        write_screen_phase_state("awake", saver_style)
        publish_phase("awake", night=night_hold, reason=why)
        lit(by)
        if restore_bl and not blanked:
            awake_bl = awake_brightness()
            apply_lit_level(awake_bl)
            target_brightness = awake_bl
            last_wake = None if switched_to_auto else time.monotonic()

    def enter_blank(why, night=False, reason="idle", physical=False, *, interactive=False):
        nonlocal scheduled_blank, wake_retry_at, wake_retry_delay
        nonlocal blanked, physical_blank, saver_active, saver_is_preview, saver_touch_wake_at, saver_touch_ignore_until, last_blank_clock_min, clock_pulse_until
        target_bl = PHYSICAL_BLANK_BRIGHTNESS if physical else BLANK_BRIGHTNESS
        logger.info(f"{why} -- blanking screen" + (" (physical backlight off)" if physical else ""))
        if write_power_level(target_bl, interactive=interactive):
            cur_sty = _active_saver_style()
            blanked = True
            physical_blank = bool(physical)
            saver_active = False
            saver_is_preview = False
            saver_touch_wake_at = None
            saver_touch_ignore_until = (time.monotonic() + SAVER_PREVIEW_GRACE_SEC) if reason == "preview" else 0.0
            last_blank_clock_min = int(time.time() // 60)
            note_screen("off", reason)
            scheduled_blank = reason == "idle" and idle_window is not None
            wake_retry_at, wake_retry_delay = 0.0, 1.0
            write_screen_phase_state("blank", cur_sty, scheduled=scheduled_blank,
                                     idle_since=last_input, activity_seq=hint_seq)
            notified = publish_phase("blank", night=bool(night), reason=reason)
            if notified:
                clock_pulse_until = time.monotonic() + BLANK_PAINT_GRACE_SEC
            else:
                clock_pulse_until = None
                set_blank_render_paused(True)
            return True
        return False

    def normal_brightness():
        if manual is not None:
            level = manual
        else:
            level = None
            if MODE_PATH.is_file() and automatic_for({'brightness': client_level}, mode_data):
                if als_filter.value is not None and als_filter.at is not None and (time.monotonic() - als_filter.at) <= 30.0:
                    lux = max(0.0, 10 ** als_filter.value - 0.02)
                else:
                    lux = read_als()
                if lux is not None:
                    level = lux_to_brightness(lux)
            if level is None:
                level = read_user_brightness()
        return min(DIM_BRIGHTNESS, level) if dim and preview_level is None else level

    def handle_signal(sig, frame):
        sys.exit(0)

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    switched_to_auto = False
    last_rescan = time.monotonic()
    last_logged_hold_to = None
    prev_overlay_active = False

    def wake(why, by="", *, into_saver=False, interactive=False):
        nonlocal scheduled_blank, wake_retry_at, wake_retry_delay
        nonlocal blanked, physical_blank, saver_active, saver_is_preview, saver_touch_wake_at, saver_touch_ignore_until, last_wake, target_brightness, night_hold, clock_pulse_until
        night_hold = bool(night_view or in_night())
        # A failed write must not turn a scheduled blank into an external
        # one, or resume rendering and advertise a wake on a dark display.
        awake_bl = saver_brightness() if into_saver else awake_brightness()
        if not write_power_level(awake_bl, interactive=interactive):
            if blanked and (hold or not interactive):
                wake_retry_at = time.monotonic() + wake_retry_delay
                wake_retry_delay = min(30.0, wake_retry_delay * 2)
            if blanked and interactive:
                publish_phase("blank", night=night_hold, reason="wake_failed")
            return False
        wake_retry_at, wake_retry_delay = 0.0, 1.0
        logger.info(f"{why} -- restoring brightness" + (" (night: lowest)" if night_hold else ""))
        last_wake = None if switched_to_auto else time.monotonic()
        clock_pulse_until = None
        physical_blank = False
        saver_active = False
        saver_is_preview = False
        saver_touch_wake_at = None
        saver_touch_ignore_until = 0.0
        set_blank_render_paused(False)
        scheduled_blank = False
        if into_saver:
            blanked = False
            lit(by)
            enter_saver(why, ready_bl=awake_bl)
            return True
        write_screen_phase_state("awake", saver_style)
        target_brightness = awake_bl
        blanked = False
        publish_phase("awake", night=night_hold, reason=why)
        lit(by)
        return True

    def _tick():
        nonlocal wake_retry_at, wake_retry_delay, level_retry, blank_retry
        nonlocal switched_to_auto, last_rescan, last_logged_hold_to, preview_level, mode_sig, mode_data, hint_mtime, hint_seq, last_blank_seq, last_saver_preview_seq, last_saver_keep_seq
        nonlocal client_level, dim, manual, night_hold, last_als, last_wake, idle_timeout, timeout, last_input, hold, ui_hold
        nonlocal idle_window, saver_window, wake_at_end, scheduled_blank, new_rules, saver_level, saver_suspended
        nonlocal saver_after, saver_style, saver_preview_style, saver_active, saver_is_preview, saver_notified_night, saver_touch_wake_at, saver_touch_ignore_until
        nonlocal last_flags, night_view, target_brightness, sunrise_seen, sunrise, sunrise_lvl, back
        nonlocal blanked, last_render_check, last_logged_als, last_written_ub, prev_overlay_active
        nonlocal last_blank_clock_min, clock_pulse_until, physical_blank
        nonlocal hint_by, ui_by, quiet_from, kept
        switched_to_auto = False
        now_r = time.monotonic()
        if now_r - last_rescan >= (0.5 if getattr(drain, 'dev_lost', False) else 10.0):
            last_rescan = now_r
            drain.dev_lost = False
            if not fds:
                new_fds = open_input_devices()
            else:
                new_fds = rescan_input_devices(fds)
            if new_fds:
                fds.extend(new_fds)
                logger.info(f"Re-opened {len(new_fds)} input device(s)")
        had_preview = preview_level is not None
        if _EXTRA_SELECT_FDS:
            if back is not None:
                poll_wait = 0.2
            elif sunrise is not None or had_preview:
                poll_wait = 0.5
            elif blanked:
                poll_wait = RENDER_RECHECK
                if clock_pulse_until is not None:
                    poll_wait = max(0.05, min(poll_wait, clock_pulse_until - time.monotonic()))
                elif not physical_blank:
                    cur_wall = time.time()
                    if int(cur_wall // 60) != last_blank_clock_min:
                        poll_wait = 0.05
                    else:
                        rem_min = 60.0 - (cur_wall % 60.0) + 0.1
                        if rem_min < poll_wait:
                            poll_wait = max(0.05, rem_min)
            else:
                ov_on = MIRROR_FLAG_PATH.exists() or INTERCOM_FLAG_PATH.exists()
                if hold or ov_on or (ui_hold and not saver_active):
                    rem_blank = 15.0
                else:
                    rems = []
                    idle_elapsed = time.monotonic() - last_input
                    if saver_active:
                        if saver_touch_wake_at is not None:
                            rems.append(max(0.05, saver_touch_wake_at - time.monotonic()))
                    local = time.localtime(time.time())
                    minute = local.tm_hour * 60 + local.tm_min
                    if blank_retry is None and not saver_active and saver_after and not (night_view or saver_suspended) and in_idle_window(saver_window, minute):
                        rems.append(max(0.25, saver_after - idle_elapsed))
                    if idle_timeout and in_idle_window(idle_window, minute):
                        wait = blank_retry[0] - time.monotonic() if blank_retry else timeout - idle_elapsed
                        rems.append(max(0.25, wait))
                    rem_blank = min(rems) if rems else 15.0
                if not dim and manual is None and not night_view:
                    poll_wait = min(ALS_INTERVAL, rem_blank)
                else:
                    poll_wait = min(5.0, rem_blank)
        else:
            poll_wait = POLL_INTERVAL
        if idle_window is not None or saver_window is not None:
            # Re-evaluate at the next minute boundary, even with manual brightness or paused rendering.
            poll_wait = min(poll_wait, 60.01 - time.time() % 60)
        if blanked and wake_retry_at > time.monotonic():
            poll_wait = min(poll_wait, max(0.05, wake_retry_at - time.monotonic()))
        for retry in (phase_retry, level_retry):
            if retry is not None:
                poll_wait = min(poll_wait, max(0.05, retry[0] - time.monotonic()))
        had_input = drain(fds, poll_wait, preview)
        preview_level = preview.current() if preview is not None else None

        prev_mode_sig = mode_sig
        had_mode = (prev_mode_sig is not None)
        mode_sig, mode_data = read_mode(mode_sig, mode_data)
        mode_explicitly_saved = (had_mode and mode_sig != prev_mode_sig)
        had_hint = (hint_mtime is not None)
        hint_mtime, hint = read_hint(hint_mtime)
        entered_preview_this_tick = False
        manual_failed = False
        longer_delay = False
        if hint is not None:
            hint_by, ui_by = (str(hint.get(k) or "")[:24] for k in ("why", "ui_why"))
            b = hint.get("brightness", 100)
            client_level = b if (not isinstance(b, bool) and isinstance(b, (int, float)) and math.isfinite(b) and 0 <= b <= 100) else 100
            new_dim = bool(hint.get("dim"))
            new_manual = (manual_brightness(preview_level) if preview_level is not None else
                          None if automatic_for({'brightness': client_level}, mode_data) else manual_brightness(client_level))
            if (new_dim, new_manual) != (dim, manual):
                if sunrise is not None and new_manual != manual:
                    sunrise_mark_stopped(sunrise["start"])
                    sunrise = sunrise_lvl = None
                if had_hint or preview_level is not None:
                    night_hold = False
                back = None
                dim_changed = new_dim != dim
                dim, manual = new_dim, new_manual
                logger.info(f"Voice client: dim={dim} brightness={manual or 'auto'}")
                if manual is None:
                    last_als = None    # back to auto: follow the light sensor right away
                    last_wake = None
                    switched_to_auto = True
                if not blanked and (had_hint or not saver_active) and (manual is not None or (dim_changed and (dim or read_als() is None))):
                    want_bl = saver_brightness() if saver_active else awake_brightness()
                    target_brightness = want_bl
                    if get_brightness() != want_bl:
                        set_brightness(want_bl)
            new_idle = hint.get("idle", IDLE_TIMEOUT)
            if isinstance(new_idle, bool) or not isinstance(new_idle, int) or new_idle < 0:
                new_idle = IDLE_TIMEOUT
            if new_idle != idle_timeout:
                idle_timeout = timeout = new_idle
                logger.info(f"Voice client: screen-off after {idle_timeout}s" if idle_timeout else "Voice client: screen-off never")
            raw_sv_after = hint.get("saver_after", 0)
            new_sv_after = 0 if (isinstance(raw_sv_after, bool) or not isinstance(raw_sv_after, int) or raw_sv_after < 0) else raw_sv_after
            new_rules = "idle_window" in hint
            idle_window = hint.get("idle_window")
            saver_window = hint.get("saver_window")
            wake_at_end = hint.get("wake_at_end") is True
            old_eff_style, old_level = _active_saver_style(), saver_level
            longer_delay = had_hint and new_sv_after > saver_after
            saver_after = new_sv_after
            saver_suspended = hint.get("saver_suspended") is True
            raw_sv_style = hint.get("saver_style")
            styles = ("classic", "flip", "photo", "market", "muse", "black")
            saver_style = raw_sv_style if raw_sv_style in styles else "flip"
            raw_sv_pstyle = hint.get("saver_preview_style")
            saver_preview_style = raw_sv_pstyle if raw_sv_pstyle in styles else ""
            level = hint.get("saver_level")
            saver_level = level if level == "system" or (type(level) is int and 0 <= level <= 100) else "style"
            if saver_active and not blanked and (not had_hint or (_active_saver_style(), saver_level) != (old_eff_style, old_level)):
                target_brightness = saver_brightness()
                save_saver_phase()
                if get_brightness() != target_brightness:
                    apply_lit_level(target_brightness)
            b_seq = hint.get("blank_seq")
            blank_req = (type(b_seq) is int and b_seq > (last_blank_seq or 0))
            if blank_req:
                last_blank_seq = b_seq
            sv_pseq = hint.get("saver_preview_seq")
            sv_preview_req = (type(sv_pseq) is int and sv_pseq > (last_saver_preview_seq or 0))
            if sv_preview_req:
                last_saver_preview_seq = sv_pseq
            sv_kseq = hint.get("saver_keep_seq")
            sv_keep_req = (type(sv_kseq) is int and sv_kseq > (last_saver_keep_seq or 0))
            if sv_keep_req:
                last_saver_keep_seq = sv_kseq
                if saver_active and not blanked:
                    saver_touch_wake_at = None
                    now_k = time.monotonic()
                    last_input = now_k
                    save_saver_phase()
                    saver_touch_ignore_until = now_k + SAVER_KEEP_GRACE_SEC
            new_seq = hint.get("seq")
            # A single hint may include several commands written between
            # polls. Consume all new sequences, act on just the newest one.
            is_wake_seq = type(new_seq) is int and new_seq > 0 and new_seq != hint_seq
            if is_wake_seq:
                hint_seq = new_seq
            if new_rules:  # legacy hints have independent, non-comparable counters
                latest = max(new_seq if is_wake_seq else 0, b_seq if blank_req else 0,
                             sv_pseq if sv_preview_req else 0)
                blank_req = blank_req and b_seq == latest
                sv_preview_req = sv_preview_req and sv_pseq == latest
                is_wake_seq = is_wake_seq and not sv_preview_req
            sv_preview_req = sv_preview_req and not blank_req
            is_wake_seq = is_wake_seq and not blank_req
            # The call and mirroring services also set the legacy aggregate "hold".
            # Their live markers below own their holds. Do not let a stale marker
            # snapshot hold forever or a hangup cancel an ongoing alarm.
            prev_hold, prev_ui_hold = hold, ui_hold
            hold = bool(hint.get("client_hold", hint.get("hold")))
            ui_hold = bool(hint.get("ui_hold"))
            if hold != prev_hold:
                wake_retry_at, wake_retry_delay = 0.0, 1.0
            if is_wake_seq:
                last_input = quiet_from = time.monotonic()
                kept = False
                after = hint.get("after")
                timeout = (idle_timeout if hold or not idle_timeout or isinstance(after, bool)
                           or not isinstance(after, int) or after <= 0 else after)
                if (hold, timeout) != last_logged_hold_to:
                    last_logged_hold_to = (hold, timeout)
                    logger.info(f"Voice client: hold={hold} timeout={timeout}s")
                cur_vbl = get_brightness()
                if blanked or (cur_vbl is not None and cur_vbl <= BLANK_BRIGHTNESS):
                    wake("Voice client", hint_by, interactive=True)
                elif saver_active:
                    exit_saver("Voice client", restore_bl=True, by=hint_by)
            else:
                if ((prev_hold and not hold) or (prev_ui_hold and not ui_hold)) and not blanked and not blank_req:
                    last_input = time.monotonic()
                    after = hint.get("after")
                    timeout = (idle_timeout if not idle_timeout or isinstance(after, bool)
                               or not isinstance(after, int) or after <= 0 else after)
                    if (hold, timeout) != last_logged_hold_to:
                        last_logged_hold_to = (hold, timeout)
                        logger.info(f"Voice client: hold={hold} timeout={timeout}s")
            if sv_preview_req and (hold or sunrise is not None or MIRROR_FLAG_PATH.exists() or INTERCOM_FLAG_PATH.exists()):
                # The page may already be showing an optimistic preview.
                # A live alarm, sunrise or call owns the screen.
                publish_phase("blank" if blanked else "awake", night=night_hold, reason="preview_blocked")
            elif sv_preview_req:
                if blanked:
                    night_hold = bool(night_view or in_night())
                if enter_saver("Screensaver preview requested", reason="preview"):
                    last_input = quiet_from = time.monotonic()
                    kept = False
                    entered_preview_this_tick = True
            if blank_req and not hold and sunrise is None and not (MIRROR_FLAG_PATH.exists() or INTERCOM_FLAG_PATH.exists()):
                if blanked and scheduled_blank:
                    scheduled_blank = False
                    write_screen_phase_state("blank", saver_style)
                cur_bbl = get_brightness() if blanked else None
                if not (blanked and (cur_bbl is None or cur_bbl <= BLANK_BRIGHTNESS)):
                    manual_failed = not enter_blank("Voice client requested immediate screen-off",
                                                    night=bool(night_hold or in_saver_night()),
                                                    reason="voice", physical=new_rules, interactive=True)

        # The separate brightness panel can change mode without touching voice hints.
        auto_mode = automatic_for({'brightness': client_level}, mode_data)
        desired_manual = (manual_brightness(preview_level) if preview_level is not None else
                          None if auto_mode else manual_brightness(client_level))
        if desired_manual != manual or (had_preview and preview_level is None) or (dim and not had_preview and preview_level is not None) or (night_hold and mode_explicitly_saved):
            if sunrise is not None and (desired_manual != manual or preview_level is not None or mode_explicitly_saved):
                sunrise_mark_stopped(sunrise["start"])
                sunrise = sunrise_lvl = None
            if had_mode or preview_level is not None or had_preview:
                night_hold = False
            back = None
            manual = desired_manual
            last_als = None
            if manual is None:
                last_wake = None
                switched_to_auto = True
            if (manual is not None or dim or ((had_preview or mode_explicitly_saved) and read_als() is None)) and not blanked:
                want_bl = saver_brightness() if saver_active else awake_brightness()
                target_brightness = want_bl
                if get_brightness() != want_bl:
                    set_brightness(want_bl)

        now = time.monotonic()
        if last_flags is None or getattr(drain, 'fs_event', False) or now - last_flags >= FLAG_RECHECK:
            last_flags = now
            nv = read_night_view()
            if nv != night_view:
                night_view = nv
                logger.info("Night view " + ("up: lowest brightness" if nv else "gone"))
                if nv and saver_active and not blanked:
                    exit_saver("Night view opened", restore_bl=False, by="page")
                if not blanked and sunrise is None:
                    back = None
                    night_hold = bool(nv or (night_hold and in_night()))
                    target_brightness = saver_brightness() if saver_active else awake_brightness()
                    set_brightness(target_brightness)
            elif night_hold and not night_view and not in_night() and not blanked and sunrise is None:
                night_hold = False
                back = None
                logger.info("Daytime reached -- clearing night_hold")
                target_brightness = saver_brightness() if saver_active else awake_brightness()
                set_brightness(target_brightness)
            sr = read_sunrise()
            if sr is not None and sr["start"] != sunrise_seen and not sr["stopped"]:
                if saver_active and not blanked:
                    exit_saver("Sunrise started", restore_bl=False, by="sunrise")
                cur = get_brightness()
                start_lvl = cur if (not blanked and cur is not None and cur > BLANK_BRIGHTNESS) else (NIGHT_LEVEL if in_night() else normal_brightness())
                sr["from"] = start_lvl
                sr["to"] = max(start_lvl, manual_brightness(sr["max"]))
                sunrise_seen, sunrise, sunrise_lvl, back = sr["start"], sr, None, None
                logger.info(f"Sunrise (温柔叫醒): {start_lvl} -> {sr['to']} over {int(sr['ramp'])}s")
                night_hold = False
                if blanked:   # wake at the screen's own level, then brighten
                    clock_pulse_until = None
                    saver_active = False
                    saver_is_preview = False
                    saver_touch_wake_at = None
                    saver_touch_ignore_until = 0.0
                    set_blank_render_paused(False)
                    write_screen_phase_state("awake", saver_style)
                    sunrise_lvl = target_brightness = start_lvl
                    set_brightness(sunrise_lvl)
                    blanked = False
                    physical_blank = scheduled_blank = False
                    last_wake = now
                    publish_phase("awake", night=False, reason="sunrise")
                    lit("sunrise")
                last_input = now
                timeout = idle_timeout
            elif sunrise is not None and sr is not None and sr["start"] == sunrise["start"] and sr["stopped"]:
                sunrise["stopped"] = True   # the music service ended it (the switch, music, an alarm)
        if had_input:
            last_input = quiet_from = now
            kept = False
            timeout = idle_timeout
            cur_ibl = get_brightness()
            if blanked or (cur_ibl is not None and cur_ibl <= BLANK_BRIGHTNESS):
                if blanked and (entered_preview_this_tick or now < saver_touch_ignore_until) and not getattr(drain, "non_touch_event", False):
                    pass
                else:
                    wake("Input detected", input_by(), interactive=True)
                    now = time.monotonic()
            elif saver_active:
                if entered_preview_this_tick and not getattr(drain, "non_touch_event", False):
                    pass
                elif getattr(drain, "non_touch_event", True) or not getattr(drain, "touch_event", False):
                    exit_saver("Input detected", restore_bl=True, by=input_by())
                    now = time.monotonic()
                elif now < saver_touch_ignore_until:
                    pass
                elif saver_touch_wake_at is None:
                    saver_touch_wake_at = now + SAVER_TOUCH_DEFER_SEC
        if saver_active and saver_touch_wake_at is not None and now >= saver_touch_wake_at:
            exit_saver("Touch detected", restore_bl=True, by="touch")
            now = time.monotonic()
        if sunrise is not None:
            wall = time.time()
            touched = had_input and sunrise_lvl is not None and getattr(drain, "dev_event", True)
            if touched or sunrise.get("stopped") or wall >= sunrise["start"] + sunrise["ramp"] + sunrise["hold"]:
                if touched:
                    sunrise_mark_stopped(sunrise["start"])   # the birds stop too
                cur = get_brightness()
                if (manual is not None or dim) and cur is not None and cur > BLANK_BRIGHTNESS and not blanked:
                    back = {"from": cur, "to": normal_brightness(), "at": now}   # the user's own level again
                elif cur is not None and cur > BLANK_BRIGHTNESS:
                    target_brightness = cur   # automatic: the light sensor takes over after its usual pause
                last_wake = now
                logger.info("Sunrise over (" + ("touch" if touched else ("stopped" if sunrise.get("stopped") else "time")) + ")")
                sunrise = None
            elif not blanked:
                lvl = sunrise_level(sunrise, wall)
                cur_bl = get_brightness()
                if sunrise_lvl is None or abs(lvl - sunrise_lvl) >= 12 or (cur_bl is not None and cur_bl <= BLANK_BRIGHTNESS):
                    set_brightness(lvl)
                    sunrise_lvl = lvl
                last_input = now   # no idle blank while it brightens

        idle_secs  = now - last_input
        brightness = get_brightness()

        # External restore (e.g. proximity / motion daemon)
        if blanked and brightness is not None and brightness > BLANK_BRIGHTNESS:
            logger.info("Screen restored externally -- resetting idle timer")
            clock_pulse_until = None
            saver_active = False
            saver_is_preview = False
            saver_touch_wake_at = None
            saver_touch_ignore_until = 0.0
            set_blank_render_paused(False)
            write_screen_phase_state("awake", saver_style)
            now        = time.monotonic()
            last_input = now
            last_wake  = None if switched_to_auto else now
            timeout    = idle_timeout
            night_hold = bool(night_view or in_night())
            awake_bl   = awake_brightness()
            set_brightness(awake_bl)
            target_brightness = awake_bl
            brightness = awake_bl
            idle_secs = 0
            blanked   = False
            physical_blank = False
            publish_phase("awake", night=night_hold, reason="external")
            lit("outside")

        if back is not None:
            if blanked or sunrise is not None:
                back = None
            else:
                x = min(1.0, (now - back["at"]) / 3.0)
                lvl = round(back["from"] + (back["to"] - back["from"]) * x)
                set_brightness(lvl)
                target_brightness = lvl
                if x >= 1.0:
                    back = None

        overlay_active = MIRROR_FLAG_PATH.exists() or INTERCOM_FLAG_PATH.exists()
        overlay_by = "airplay" if MIRROR_FLAG_PATH.exists() else "call"
        # A hold is a live requirement, even when its initial wake or hint
        # write failed. Recheck the current hold before every retry.
        if overlay_active != prev_overlay_active and not hold:
            wake_retry_at, wake_retry_delay = 0.0, 1.0
        if blanked and (hold or overlay_active) and now >= wake_retry_at:
            why, by = ("AirPlay/Intercom Active", overlay_by) if overlay_active else ("Active hold", hint_by)
            if wake(why, by):
                brightness = target_brightness
                now = last_input = time.monotonic()
                idle_secs = 0
        if overlay_active:
            last_input = now
            timeout    = idle_timeout
            idle_secs = 0
            if saver_active:
                exit_saver("AirPlay/Intercom Active", restore_bl=True, by=overlay_by)
                brightness = target_brightness
                now = time.monotonic()
        elif prev_overlay_active and not blanked:
            # The last poll can predate the hangup by several seconds.
            last_input, idle_secs, timeout = now, 0.0, idle_timeout
            set_blank_render_paused(False)
        prev_overlay_active = overlay_active

        if not blanked and sunrise is None and (hold or overlay_active) and brightness is not None and brightness <= BLANK_BRIGHTNESS:
            logger.info("Restoring backlight while held/overlay active")
            awake_bl = awake_brightness()
            set_brightness(awake_bl)
            target_brightness = awake_bl
            brightness = awake_bl

        if not blanked and not hold and sunrise is None and not overlay_active and brightness is not None and brightness <= BLANK_BRIGHTNESS:
            logger.info("Screen blanked externally -- pausing renderer")
            blanked = True
            physical_blank = (brightness <= PHYSICAL_BLANK_BRIGHTNESS)
            saver_active = False
            saver_is_preview = False
            saver_touch_wake_at = None
            saver_touch_ignore_until = 0.0
            last_blank_clock_min = int(time.time() // 60)
            scheduled_blank = False
            note_screen("off", "outside")
            write_screen_phase_state("blank", _active_saver_style())
            notified_ext = publish_phase("blank", night=bool(night_hold or in_saver_night()), reason="external")
            if notified_ext:
                clock_pulse_until = time.monotonic() + BLANK_PAINT_GRACE_SEC
            else:
                clock_pulse_until = None
                set_blank_render_paused(True)

        # Wall time selects the two rules. Monotonic elapsed time is shared, including
        # time already spent idle before a window opens. Neither transition is input.
        local = time.localtime(time.time())
        minute = local.tm_hour * 60 + local.tm_min
        saver_allowed = saver_after > 0 and not (night_view or saver_suspended) and in_idle_window(saver_window, minute)
        if longer_delay and idle_secs < saver_after:
            # An extended delay can retract an automatic saver. Swipes and
            # previews may refresh last_input and must stay on screen.
            saver_allowed = False
        off_allowed = idle_timeout > 0 and in_idle_window(idle_window, minute)
        if (blanked and scheduled_blank and new_rules and not off_allowed and not overlay_active and not hold
                and (idle_window is None or valid_idle_window(idle_window))):
            if wake_at_end and idle_window is not None and idle_timeout > 0:
                if now >= wake_retry_at:
                    into_saver = saver_allowed and idle_secs >= saver_after and not (hold or ui_hold)
                    if wake("End of screen-off window", "schedule", into_saver=into_saver):
                        brightness = target_brightness
            else:
                scheduled_blank = False
                write_screen_phase_state("blank", saver_style)

        if blanked and not overlay_active:
            # An upgrade or an external blank can leave the old dim clock at 10.
            # Retire its clock pulses without reclassifying a manual blank as scheduled.
            if (new_rules and brightness is not None and PHYSICAL_BLANK_BRIGHTNESS < brightness <= BLANK_BRIGHTNESS
                    and not hold and sunrise is None):
                physical_blank = set_brightness(PHYSICAL_BLANK_BRIGHTNESS)
            cur_min = int(time.time() // 60)
            recycle_on = kiosk_recycle_active()
            if recycle_on:
                clock_pulse_until = None
                last_blank_clock_min = cur_min
            if not recycle_on and clock_pulse_until is not None:
                if now >= clock_pulse_until:
                    clock_pulse_until = None
                    last_render_check = now
                    set_blank_render_paused(True, quiet=True)
            elif not recycle_on and cur_min != last_blank_clock_min:
                last_blank_clock_min = cur_min
                if not physical_blank:      # else the clock is old for a moment when the screen comes back
                    clock_pulse_until = now + CLOCK_PULSE_SECONDS
                    set_blank_render_paused(False, quiet=True)
                    notify_screen_phase("blank", night=bool(night_hold or in_saver_night()), reason="clock_tick")
            elif last_render_check is None or now - last_render_check >= RENDER_RECHECK:
                last_render_check = now
                set_blank_render_paused(not kiosk_recycle_active())

        if not blanked:
            # ALS auto-brightness while screen is on (not in the sleep hours or at the user's level)
            if (not dim and manual is None and sunrise is None and not night_view
                    and (last_als is None or now - last_als >= ALS_INTERVAL) and (last_wake is None or now - last_wake >= ALS_WAKE_COOL)):
                last_als = now
                lux = read_als()
                if lux is not None:
                    smooth = als_filter.add(lux, now)
                    lvl = lux_to_level(smooth)
                    new_target_full = manual_brightness(lvl)
                    new_target = _dim_for_saver(new_target_full) if saver_active else new_target_full
                    current = brightness if (brightness is not None and brightness > BLANK_BRIGHTNESS) else target_brightness
                    saver_tracks_system = not saver_active or saver_follows_system()
                    stepped = next_brightness(current, new_target) if saver_tracks_system else new_target
                    if stepped != current:
                        if stepped > NIGHT_LEVEL + ALS_HOLD:
                            night_hold = False
                        target_brightness = stepped
                        if target_brightness == new_target and (last_logged_als is None or abs(target_brightness - last_logged_als) >= 80):
                            last_logged_als = target_brightness
                            logger.info(f"ALS: {lux:.2f} lux (smoothed {smooth:.2f}) -> {lvl:.0f}% "
                                        f"(target {new_target}, now {target_brightness})")
                        if brightness is not None and brightness > BLANK_BRIGHTNESS:
                            set_brightness(target_brightness)
                            if saver_tracks_system:
                                write_user_brightness(new_target_full)
                                last_written_ub = new_target_full
                    elif saver_tracks_system and brightness is not None and brightness > BLANK_BRIGHTNESS and last_written_ub != current:
                        target_brightness = current
                        write_user_brightness(current)
                        last_written_ub = current

            # Blank / screensaver on idle (never during a voice conversation, active Tutor/Dictation speech, AirPlay mirroring, Intercom call, or sunrise)
            tutor_speaking = False
            try:
                ts_sp = HINT_PATH.parent / "thinksmart-tutor-speaking"
                st_sp = ts_sp.lstat()
                if stat.S_ISREG(st_sp.st_mode):
                    sp_sig = (st_sp.st_ino, st_sp.st_mtime_ns, st_sp.st_size)
                    sp_memo = getattr(_run_loop, '_tutor_sp_memo', None)
                    if sp_memo and sp_memo[0] == sp_sig:
                        sp_until = sp_memo[1]
                    else:
                        sp_until = float(ts_sp.read_text(encoding="utf-8").strip() or 0)
                        _run_loop._tutor_sp_memo = (sp_sig, sp_until)
                    tutor_speaking = sp_until > time.time()
            except Exception:
                tutor_speaking = False
            if tutor_speaking:
                last_input = time.monotonic()
                idle_secs = 0.0
                if saver_active:
                    exit_saver("Tutor speaking", restore_bl=True, by="study")
            if ui_hold:
                last_input = time.monotonic()
                idle_secs = 0.0
                if saver_active and not saver_is_preview:
                    exit_saver("UI hold active", restore_bl=True, by=ui_by or "page")
            if saver_active and (hold or overlay_active):
                exit_saver("Conversation active", restore_bl=True, by=overlay_by if overlay_active else hint_by)
            if not kept and off_allowed and now - quiet_from >= idle_timeout and not saver_active:
                keeper = (overlay_by if overlay_active else hint_by if hold else (ui_by or "page") if ui_hold
                          else "study" if tutor_speaking else "")
                if keeper:
                    kept = True
                    note_screen("kept", keeper)
            free = not (hold or ui_hold or overlay_active or tutor_speaking or sunrise is not None)
            if free and off_allowed and idle_secs >= timeout:
                # Retry only while automatic power-off is already due. A manual
                # request at this same deadline still forbids a morning wake.
                due, delay, source = blank_retry or (0.0, 1.0, "idle")
                if manual_failed:
                    blank_retry = (now + 1.0, 2.0, "voice")
                elif now >= due:
                    if enter_blank(f"Idle for {idle_secs:.1f}s", night=bool(night_view or night_hold or in_saver_night()),
                                   reason=source, physical=new_rules):
                        blank_retry = None
                    else:
                        blank_retry = (time.monotonic() + delay, min(30.0, delay * 2), source)
            else:
                blank_retry = None
                if free and saver_active and not saver_is_preview and not saver_allowed:
                    exit_saver("Screensaver inactive", by="schedule" if saver_after else "page")
                elif free and not saver_active and saver_allowed and idle_secs >= saver_after:
                    enter_saver(f"Idle for {idle_secs:.1f}s", reason="idle")
            if saver_active and not blanked and sunrise is None:
                cur_sv_night = bool(night_hold or in_saver_night())
                if saver_notified_night is None:
                    publish_phase("saver", night=cur_sv_night, reason="restart")
                elif cur_sv_night != saver_notified_night:
                    publish_phase("saver", night=cur_sv_night, reason="preview" if saver_is_preview else "night_shift")
                saver_notified_night = cur_sv_night

        else:
            blank_retry = None

        # Process after input and deadlines. A later change (especially
        # manual power-off) always supersedes a failed brightness write.
        if level_retry is not None:
            due, level, delay = level_retry
            if blanked or sunrise is not None or back is not None or level != target_brightness:
                level_retry = None
            elif now >= due:
                apply_lit_level(level, delay)
        if phase_retry is not None and now >= phase_retry[0]:
            publish_phase(*phase_retry[1:])

    try:
        while True:
            _tick()
    except (SystemExit, KeyboardInterrupt):
        keep_blank_f = HINT_PATH.parent / ".blanker-restarting"
        keep_blank = False
        try:
            if keep_blank_f.is_file() and not keep_blank_f.is_symlink():
                keep_blank = True
                keep_blank_f.unlink(missing_ok=True)
        except OSError:
            pass
        if blanked and keep_blank:
            logger.info("Signal (restart) -- keeping screen blanked")
        elif keep_blank and new_rules and saver_active and not saver_is_preview:
            save_saver_phase()
            logger.info("Signal (restart) -- preserving automatic screensaver")
        else:
            logger.info("Signal -- restoring brightness and exiting")
            set_blank_render_paused(False)
            write_screen_phase_state("awake", saver_style)
            if blanked or saver_active:
                set_brightness(awake_brightness())
                notify_screen_phase("awake", night=night_hold, reason="shutdown")
        raise


def run():
    sock_path = PREVIEW_SOCKET if HINT_PATH.parent == RUNTIME_DIR else (HINT_PATH.parent / "thinksmart-display.sock")
    preview = BrightnessPreview(sock_path)
    try:
        preview.open()
    except OSError as exc:
        logger.warning("Brightness preview unavailable: %s", type(exc).__name__)
        preview.close()
        preview = None
    try:
        _run(preview)
    finally:
        if preview is not None:
            preview.close()


if __name__ == "__main__":
    try:   # 2026-12-12 Claude：设置里换了时区，按 time.localtime() 算的夜间时段跟着变，不用重启
        import thinksmart_tz
        thinksmart_tz.follow_system_timezone()
    except Exception:
        pass
    run()
