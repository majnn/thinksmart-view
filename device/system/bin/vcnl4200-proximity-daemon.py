#!/usr/bin/env python3
"""
Standalone VCNL4200 Proximity Sensor Daemon
Monitors proximity sensor and triggers wake when display is off and hand approaches
Independent from vp5 - runs as separate systemd service
"""

import json
import math
import subprocess
import time
import sys
import os
import signal
import socket
import stat
import threading
import logging
from pathlib import Path

# Configuration
I2C_BUS = 0
I2C_ADDR = 0x51
PS_CONF1_REG = 0x03
PS_DATA_REG = 0x08
ALS_CONF_REG = 0x00
ALS_DATA_REG = 0x09
ALS_RESULT = Path("/run/user/1000/thinksmart-als.json")
USER_BRIGHTNESS_PATH = Path("/run/user/1000/user_brightness")
LEGACY_USER_BRIGHTNESS_PATH = Path("/tmp/user_brightness")
HINT_PATH = Path("/run/user/1000/thinksmart-screen.json")
MODE_PATH = Path("/var/lib/thinksmart-monitor/display.json")
_DEFAULT_RUNTIME_DIR = Path("/run/user/1000")
NIGHT_FROM, NIGHT_TO = (0, 0), (6, 30)
NIGHT_LEVEL = 1400
NIGHT_VIEW_PATH = Path("/run/user/1000/thinksmart-night-view")
SUNRISE_PATH = Path("/run/user/1000/thinksmart-sunrise.json")
NIGHT_TEST = False
MIRROR_FLAG_PATH = Path("/run/user/1000/uxplay-mirroring-active")
INTERCOM_FLAG_PATH = Path("/run/user/1000/intercom-call-active")
SLEEP_DIM_BRIGHTNESS = 1600
MAX_BRIGHTNESS = 4095
AUTO_CURVE = ((0.1, 0), (0.35, 25), (1.0, 45), (4.0, 70), (15.0, 100))
PROC_ROOT = Path("/proc")
_UID = os.getuid()

# PS_CONF1: PS_IT=4T, PS_DUTY=1/40, PS_PERS=2, PS_SD=0 (active)
PS_CONF1_ENABLED = 0xCA
PS_CONF2_ENABLED = 0x08
PS_CONF1_DISABLED = 0xCB  # PS_SD bit set

# PS_MS register (0x04): high byte bits[2:0] = LED_I
# 000=50mA 001=75mA 010=100mA 011=120mA 100=140mA 101=160mA 110=180mA 111=200mA
PS_MS_REG = 0x04
PS_LED_200MA = 0x0700  # low byte (PS_CONF3) = 0x00, high byte (PS_MS) = 0x07

# Thresholds
PROXIMITY_THRESHOLD = 50   # Counts above this = object detected (ambient ~5-11, hand ~87-1044)
DEBOUNCE_COUNT = 1         # Require N consecutive readings above threshold before waking
WAKE_COOLDOWN = 10.0       # Seconds to wait before triggering wake again
POLLING_INTERVAL = 0.5     # Poll at 2 Hz when blanked; 1 Hz when screen is on
BACKLIGHT_PATH = "/sys/class/backlight/backlight/brightness"

# Blanking value must match idle-blanker.py BLANK_BRIGHTNESS.
# Proximity sensor is enabled when brightness <= this value (screen is blanked).
BLANK_BRIGHTNESS = 10

# Logging
# stdout goes to the journal (persistent, size-capped); a log file of its own grew without bound
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    handlers=[logging.StreamHandler(sys.stdout)]
)
logger = logging.getLogger(__name__)


def _num(v) -> bool:
    return type(v) in (int, float) and math.isfinite(v)


def _read_small_text(path, max_bytes=16384):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(str(path), flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError("not a regular file")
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


def should_wake_night_low(now=None) -> bool:
    if HINT_PATH.parent != _DEFAULT_RUNTIME_DIR and not NIGHT_TEST:
        return False
    ts = time.time() if now is None else now
    try:
        sr = json.loads(_read_small_text(SUNRISE_PATH, 16384))
        if isinstance(sr, dict) and "stopped" not in sr:
            st, ramp, hold = sr.get("start"), sr.get("ramp"), sr.get("hold")
            if (_num(st) and _num(ramp) and _num(hold)
                    and 0 < ramp <= 3600 and 0 <= hold <= 7200
                    and st <= ts < st + ramp + hold):
                return False
    except Exception:
        pass
    try:
        nv = json.loads(_read_small_text(NIGHT_VIEW_PATH, 16384))
        if isinstance(nv, dict) and _num(nv.get("until")) and ts < nv["until"]:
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
        h = json.loads(_read_small_text(HINT_PATH, 16384))
        if isinstance(h, dict):
            hint = h
    except Exception:
        pass
    try:
        m = json.loads(_read_small_text(MODE_PATH, 16384))
        if isinstance(m, dict):
            mode = m
    except Exception:
        pass
    b = hint.get("brightness")
    valid_b = type(b) in (int, float) and math.isfinite(b) and 0 <= b <= 100
    anchor_b = b if valid_b else 100
    anchor = mode.get("anchor")
    is_auto = mode.get("auto") is True and type(anchor) in (int, float) and anchor == anchor_b
    val = None
    if is_auto and mode and MODE_PATH.is_file():
        try:
            als_d = json.loads(_read_small_text(ALS_RESULT, 4096))
            ref_ts = time.time() if now is None else now
            if isinstance(als_d, dict) and _num(als_d.get("lux")) and _num(als_d.get("at")) and 0.0 <= float(als_d["lux"]) <= 2000.0 and -2.0 <= ref_ts - als_d["at"] <= 15.0:
                lux = max(0.0, float(als_d["lux"]))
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
                v = int(_read_small_text(p, 64).strip())
                if BLANK_BRIGHTNESS < v <= MAX_BRIGHTNESS:
                    val = v
                    break
            except Exception:
                pass
    if val is None:
        val = MAX_BRIGHTNESS
    if hint.get("dim"):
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
                if entry.stat(follow_symlinks=False).st_uid not in (_UID, 1000):
                    continue
                with open(os.path.join(entry.path, "cmdline"), "rb") as f:
                    parts = f.read(512).split(b"\x00")
                argv0 = parts[0]
                is_web = argv0 == b"WebKitWebProcess" or argv0.endswith(b"/WebKitWebProcess")
                is_net = argv0 == b"WebKitNetworkProcess" or argv0.endswith(b"/WebKitNetworkProcess")
                is_kiosk = any(p == b"/usr/local/bin/thinksmart-kiosk.py" or p.endswith(b"/thinksmart-kiosk.py") for p in parts[:4])
                if not (is_web or is_net or is_kiosk):
                    continue
                with open(os.path.join(entry.path, "stat"), "r", encoding="utf-8", errors="ignore") as f:
                    state = f.read(256).rsplit(")", 1)[1].split(None, 1)[0]
                if state in ("T", "t"):
                    os.kill(pid, signal.SIGCONT)
            except Exception:
                pass


class ProximitySensor:
    def __init__(self):
        self.running = False
        self.sensor_enabled = False
        self._ps_hw_known_off = False
        self.last_brightness = None
        self._above_count = 0          # consecutive readings above threshold
        self._last_wake_time = None    # time of last wake trigger (for cooldown)
        self.als_enabled = False
        self.last_als = None
        self.bus = None                # smbus2.SMBus, opened on first use
        self.bus_failed = False
        self._bus_retry_at = 0.0
        self._bus_err_streak = 0
        self._als_zero_streak = 0
        self._last_conf_check = 0.0
        self._stop_event = threading.Event()
        self._stopped = False
        signal.signal(signal.SIGTERM, self._signal_handler)
        signal.signal(signal.SIGINT, self._signal_handler)

    def _signal_handler(self, sig, frame):
        self.running = False
        self._stop_event.set()

    def _reset_bus(self, delay_s=5.0):
        bus = self.bus
        self.bus = None
        if bus is not None:
            try:
                bus.close()
            except Exception:
                pass
        self._bus_retry_at = time.monotonic() + delay_s
        self._bus_cooldown_until = self._bus_retry_at
        self.als_enabled = False
        self.sensor_enabled = False
        self._ps_hw_known_off = False

    def _bus(self):
        """The I2C bus opened directly (user ubuntu is in the i2c group): reading through
        `sudo i2cget` about once a second filled the journal and auth.log with sudo records.
        None (and sudo below) when /dev/i2c-N isn't ours, e.g. before the group change takes effect."""
        if self.bus is None and (not getattr(self, 'bus_failed', False) or time.monotonic() >= getattr(self, '_bus_retry_at', 0.0)):
            try:
                from smbus2 import SMBus
                self.bus = SMBus(I2C_BUS)
                self.bus_failed = False
                self._bus_err_streak = 0
            except Exception as e:
                self.bus_failed = True
                self._bus_retry_at = time.monotonic() + 30.0
                logger.warning(f"direct I2C unavailable ({e}), using sudo i2cget/i2cset")
        return self.bus

    def _sudo(self, args):
        r = subprocess.run(['sudo', '-n', args[0], '-y', str(I2C_BUS), f'0x{I2C_ADDR:02x}', *args[1:]],
                           capture_output=True, text=True, timeout=2)
        if r.returncode != 0:
            logger.warning(f"{args[0]} failed (rc={r.returncode}): {r.stderr.strip()}")
        return r

    def _note_bus_err(self, used_direct: bool):
        if used_direct and self.bus is not None:
            self._bus_err_streak = getattr(self, '_bus_err_streak', 0) + 1
            if self._bus_err_streak >= 3:
                self._bus_err_streak = 0
                self._reset_bus(5.0)

    def i2c_get(self, reg):
        """Read word from i2c register"""
        if time.monotonic() < getattr(self, '_bus_cooldown_until', 0.0):
            return None
        bus = None
        try:
            bus = self._bus()
            if bus is not None:
                val = bus.read_word_data(I2C_ADDR, reg)
                self._bus_err_streak = 0
                return val
            r = self._sudo(['i2cget', f'0x{reg:02x}', 'w'])
            return int(r.stdout.strip(), 16) if r.returncode == 0 else None
        except Exception as e:
            self._note_bus_err(bus is not None)
            logger.warning(f"i2cget failed: {e}")
            return None

    def i2c_set(self, reg, val_low):
        """Write a single byte to an i2c register."""
        if time.monotonic() < getattr(self, '_bus_cooldown_until', 0.0):
            return False
        bus = None
        try:
            bus = self._bus()
            if bus is not None:
                bus.write_byte_data(I2C_ADDR, reg, val_low)
                self._bus_err_streak = 0
                return True
            return self._sudo(['i2cset', f'0x{reg:02x}', f'0x{val_low:02x}', 'b']).returncode == 0
        except Exception as e:
            self._note_bus_err(bus is not None)
            logger.warning(f"i2cset failed: {e}")
            return False

    def i2c_set_word(self, reg, word_val):
        """Write a 16-bit word to an i2c register (little-endian: low byte first)."""
        if time.monotonic() < getattr(self, '_bus_cooldown_until', 0.0):
            return False
        bus = None
        try:
            bus = self._bus()
            if bus is not None:
                bus.write_word_data(I2C_ADDR, reg, word_val)
                self._bus_err_streak = 0
                return True
            return self._sudo(['i2cset', f'0x{reg:02x}', f'0x{word_val:04x}', 'w']).returncode == 0
        except Exception as e:
            self._note_bus_err(bus is not None)
            logger.warning(f"i2cset word failed: {e}")
            return False

    def poll_als(self, min_interval=1.0):
        """50 ms ALS, 0.024 lx/count; preserve the reserved high byte at 0x01.
        Independent from PS, so proximity wake continues to use its original registers.
        """
        now = time.monotonic()
        if self.last_als is not None and now - self.last_als < min_interval:
            return
        if not self.als_enabled:
            self.als_enabled = self.i2c_set_word(ALS_CONF_REG, 0x0100)
            self._als_zero_streak = 0
            self._last_conf_check = now
            return  # allow the first integration to finish
        raw = self.i2c_get(ALS_DATA_REG)
        if raw is None:
            return  # don't renew the timestamp of an unsuccessful measurement
        raw_u16 = raw & 0xffff
        if raw_u16 == 0:
            self._als_zero_streak = getattr(self, '_als_zero_streak', 0) + 1
        else:
            self._als_zero_streak = 0
        if self._als_zero_streak >= 15 or (now - getattr(self, '_last_conf_check', 0.0)) >= 60.0:
            self._last_conf_check = now
            self._als_zero_streak = 0
            conf = self.i2c_get(ALS_CONF_REG)
            if conf is not None and (conf & 0x0001) != 0:
                logger.warning(f"VCNL4200 POR detected (ALS_CONF=0x{conf:04x}); re-initializing ALS & PS")
                self.als_enabled = False
                self.sensor_enabled = False
                self._ps_hw_known_off = False
                return
        data = {'lux': raw_u16 * 0.024, 'raw': raw_u16, 'at': time.time()}
        if ALS_RESULT.is_symlink():
            return
        if (
            str(ALS_RESULT) == '/run/user/1000/thinksmart-als.json'
            and raw_u16 == getattr(self, '_last_als_raw', None)
            and (now - getattr(self, '_last_als_write_mono', -99.0)) < 9.6
            and ALS_RESULT.exists()
        ):
            self.last_als = now
            return
        temporary = ALS_RESULT.with_name(f'.{ALS_RESULT.name}.{os.getpid()}.tmp')
        if temporary.is_symlink():
            temporary.unlink(missing_ok=True)
        try:
            flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(str(temporary), flags, 0o644)
            try:
                if _UID == 0:
                    try:
                        os.fchown(fd, 1000, 1000)
                    except Exception:
                        pass
                os.write(fd, json.dumps(data).encode('utf-8'))
            finally:
                os.close(fd)
            if ALS_RESULT.is_symlink():
                raise OSError("Refusing symlink ALS path")
            temporary.replace(ALS_RESULT)
            self.last_als = now
            self._last_als_raw = raw_u16
            self._last_als_write_mono = now
        except OSError as e:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
            logger.warning(f"ALS result write failed: {e}")

    def get_brightness(self):
        """Read current backlight brightness"""
        try:
            if str(BACKLIGHT_PATH) == '/sys/class/backlight/backlight/brightness' and not os.path.islink(str(BACKLIGHT_PATH)):
                bfd = getattr(self, '_bl_fd', -1)
                if bfd < 0:
                    bfd = os.open(str(BACKLIGHT_PATH), os.O_RDONLY | getattr(os, 'O_CLOEXEC', 0))
                    self._bl_fd = bfd
                try:
                    return int(os.pread(bfd, 32, 0).strip())
                except OSError:
                    try:
                        os.close(bfd)
                    except OSError:
                        pass
                    self._bl_fd = -1
            return int(_read_small_text(BACKLIGHT_PATH, 64).strip())
        except Exception as e:
            logger.warning(f"Failed to read brightness: {e}")
            return None

    def _write_ps_conf(self, conf1_byte: int) -> bool:
        if 'i2c_set' in self.__dict__:
            return self.i2c_set(PS_CONF1_REG, conf1_byte)
        return self.i2c_set_word(PS_CONF1_REG, (PS_CONF2_ENABLED << 8) | (conf1_byte & 0xFF))

    def enable_sensor(self):
        """Enable proximity sensor at 200mA LED current."""
        if self.sensor_enabled:
            return
        logger.info("Enabling proximity sensor")
        self._ps_hw_known_off = False
        # Set LED current to 200mA (PS_MS reg 0x04, high byte LED_I=7)
        led_ok = self.i2c_set_word(PS_MS_REG, PS_LED_200MA)
        if led_ok and self._write_ps_conf(PS_CONF1_ENABLED):
            logger.info("PS_CONF1/2 enabled (0x08CA), LED=200mA")
            self.sensor_enabled = True
        else:
            logger.warning("Failed to enable sensor")

    def disable_sensor(self, force=False):
        """Disable proximity sensor to save power"""
        if not self.sensor_enabled and not force:
            return
        logger.info("Disabling proximity sensor (PS_SD=1)")
        if self._write_ps_conf(PS_CONF1_DISABLED):
            logger.info("Sensor shut down")
            self.sensor_enabled = False
            self._ps_hw_known_off = True
        else:
            logger.warning("Failed to disable sensor")

    def read_proximity(self):
        """Read proximity data"""
        val = self.i2c_get(PS_DATA_REG)
        if val is not None:
            return val & 0xFFFF
        return None

    def trigger_wake(self) -> bool:
        """Wake the display by restoring backlight brightness directly."""
        now = time.monotonic()
        if self._last_wake_time is not None and now - self._last_wake_time < WAKE_COOLDOWN:
            logger.debug(f"Wake cooldown active ({WAKE_COOLDOWN - (now - self._last_wake_time):.1f}s remaining)")
            return False
        logger.warning("=== PROXIMITY DETECTED — WAKING SCREEN ===")
        self._above_count = 0

        wake_val = read_wake_brightness()
        woke = False
        bp = Path(BACKLIGHT_PATH)
        if bp.is_symlink():
            logger.warning("Refusing symlink backlight path")
            resume_webkit_if_idle()
            return False
        try:
            bp.write_text(f"{wake_val}\n")
            woke = True
            logger.info(f"Screen woken via direct backlight write ({wake_val})")
        except PermissionError:
            try:
                r = subprocess.run(
                    ['sudo', '-n', 'tee', BACKLIGHT_PATH],
                    input=f'{wake_val}\n', text=True,
                    capture_output=True, timeout=3
                )
                if r.returncode == 0:
                    woke = True
                    logger.info(f"Screen woken via sudo tee backlight write ({wake_val})")
                else:
                    logger.warning(f"sudo tee backlight failed (rc={r.returncode}): {r.stderr.strip()}")
            except Exception as e:
                logger.warning(f"Backlight write failed: {e}")
        except Exception as e:
            logger.warning(f"Backlight write failed: {e}")
        resume_webkit_if_idle()
        if woke:
            self._last_wake_time = now
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as ch:
                    ch.setblocking(False)
                    ch.sendto(b'{"wake": true, "by": "near"}', str(HINT_PATH.parent / 'thinksmart-display.sock'))
            except OSError:
                pass
        return woke

    def run(self):
        """Main daemon loop"""
        logger.info("Proximity daemon started")
        self.running = True

        # Initial state
        brightness = self.get_brightness()
        logger.info(f"Initial brightness: {brightness}")
        self.last_brightness = brightness
        blanked_at = time.monotonic() if (brightness is not None and brightness <= BLANK_BRIGHTNESS) else 0.0
        baseline_prox = None
        prox_armed = False

        try:
            while self.running:
                try:
                    # Check brightness
                    brightness = self.get_brightness()
                    was_blanked = self.last_brightness is not None and self.last_brightness <= BLANK_BRIGHTNESS
                    is_blanked = (brightness <= BLANK_BRIGHTNESS) if brightness is not None else was_blanked
                    if brightness is not None and was_blanked and not is_blanked:
                        self.last_als = None
                    if not was_blanked and is_blanked:
                        blanked_at = time.monotonic()
                        baseline_prox = None
                        prox_armed = False
                    self.poll_als(10.0 if is_blanked else 2.4)

                    if brightness is not None:
                        if self.last_brightness is None or was_blanked != is_blanked:
                            logger.info(f"Brightness state: {self.last_brightness} -> {brightness} ({'blanked' if is_blanked else 'awake'})")
                        self.last_brightness = brightness

                        # Screen is blanked (brightness at or below BLANK_BRIGHTNESS=10)
                        if is_blanked:
                            if not self.sensor_enabled:
                                self.enable_sensor()
                                self._above_count = 0  # allow first fresh PS integration before reading PS_DATA
                                prox = None
                            else:
                                prox = self.read_proximity()
                            if prox is not None:
                                logger.debug(f"PS_DATA = 0x{prox:04x} ({prox})")
                                now_p = time.monotonic()
                                if now_p - blanked_at < 3.5:
                                    baseline_prox = prox if baseline_prox is None else max(baseline_prox, prox)
                                    self._above_count = 0
                                else:
                                    if baseline_prox is None:
                                        baseline_prox = prox
                                    if prox <= PROXIMITY_THRESHOLD:
                                        prox_armed = True
                                        self._above_count = 0
                                    elif prox_armed or (baseline_prox is not None and prox >= baseline_prox + 80):
                                        self._above_count += 1
                                        logger.debug(f"Above threshold ({prox} > {PROXIMITY_THRESHOLD}), debounce {self._above_count}/{DEBOUNCE_COUNT}")
                                        if self._above_count >= DEBOUNCE_COUNT:
                                            if self._last_wake_time is None or now_p - self._last_wake_time >= WAKE_COOLDOWN:
                                                logger.warning(f"PROXIMITY: {prox} counts over {DEBOUNCE_COUNT} readings — triggering wake")
                                            if self.trigger_wake():
                                                prox_armed = False
                                    else:
                                        self._above_count = 0

                        # Screen is ON (brightness > BLANK_BRIGHTNESS)
                        else:
                            if self.sensor_enabled or not getattr(self, '_ps_hw_known_off', True):
                                self.disable_sensor(force=True)

                    sleep_sec = POLLING_INTERVAL if is_blanked else (POLLING_INTERVAL * 5)
                    self._stop_event.wait(sleep_sec)

                except Exception as e:
                    logger.error(f"Error in loop: {e}")
                    self._stop_event.wait(1)
        finally:
            self.stop()

    def stop(self):
        """Shutdown gracefully"""
        if getattr(self, '_stopped', False):
            return
        self._stopped = True
        self.running = False
        self.disable_sensor()
        if self.als_enabled:
            self.i2c_set_word(ALS_CONF_REG, 0x0101)
        if self.bus is not None:
            try:
                self.bus.close()
            except Exception:
                pass
            self.bus = None
        bfd = getattr(self, '_bl_fd', -1)
        if bfd >= 0:
            try:
                os.close(bfd)
            except OSError:
                pass
            self._bl_fd = -1
        if not ALS_RESULT.is_symlink():
            ALS_RESULT.unlink(missing_ok=True)
        logger.info("Daemon stopped")

if __name__ == '__main__':
    try:   # 2026-12-12 Claude：设置里换了时区，按 time.localtime() 算的夜间时段跟着变，不用重启
        import thinksmart_tz
        thinksmart_tz.follow_system_timezone()
    except Exception:
        pass
    daemon = ProximitySensor()
    daemon.run()
