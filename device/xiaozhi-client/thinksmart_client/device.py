"""The device around the conversation: the screen and the hardware keys.

The system's screen blanker (thinksmart-ubuntu-image/screen/idle-blanker.py) owns the backlight; we only
tell it when a conversation keeps the screen on, the sleep hours, the user's brightness and screen-off (HINT_PATH). It already wakes on any input
device, the keys and the switch included; the wake word is the one thing it can't see. The volume keys and the mic-mute
switch are read straight from their input devices (the service binds /dev/input read-only).
"""
import array
import asyncio
import fcntl
import json
import logging
import os
import stat
import struct
import sys
import time
from pathlib import Path

log = logging.getLogger(__name__)

HINT_PATH = Path(os.environ.get('XDG_RUNTIME_DIR', '/run/user/1000')) / 'thinksmart-screen.json'
PHASE_SOCKET = Path(os.environ.get('XDG_RUNTIME_DIR', '/run/user/1000')) / 'thinksmart-screen-phase.sock'
for _disp_dir in ('/usr/local/bin', str(Path(__file__).resolve().parents[2] / 'kiosk')):
    if os.path.isdir(_disp_dir) and _disp_dir not in sys.path:
        sys.path.append(_disp_dir)
from thinksmart_display import (SCREEN_OFF_MINUTES, SCREENSAVER_MINUTES, SCREENSAVER_STYLES,
                                idle_window, normalize_screen_off, normalize_screensaver, read_json, stored_rule)
# the blanker's MANUAL_MIN (0%), MAX_BRIGHTNESS (100%) and DIM_BRIGHTNESS (sleep hours) on the 0-100 scale

EV_KEY, EV_SW = 0x01, 0x05
KEY_VOLUMEDOWN, KEY_VOLUMEUP = 114, 115
SW_MIC = 4          # gpio-keys "Mic Mute" switch; the device tree reuses SW_MICROPHONE_INSERT: 1 = mic on
VOLUME_STEP = 5
EVENT = struct.Struct('qqHHi')   # struct input_event on 64-bit: timeval, type, code, value
EVIOCGSW = (2 << 30) | (8 << 16) | (ord('E') << 8) | 0x1b


def current_screen_phase(socket_path):
    state = read_json(Path(socket_path).with_suffix('.json'))
    phase, style = state.get('phase'), state.get('style')
    if phase == 'saver' and state.get('preview') is True and style in SCREENSAVER_STYLES:
        return phase, style
    return (phase if phase in ('blank', 'saver') else 'awake'), None


class Screen:
    """Hints for the blanker: hold() while a conversation goes on, release() when it ends, dim()
    for the sleep hours, brightness() for the user's level, blank_after() for the user's
    screen-off. A new seq is activity (wakes the screen); a setting change alone is not. `why` is a
    short word for the blanker's record of who lit the screen."""

    def __init__(self):
        self._sync_retry = None
        self.held = None
        self.ringing = False         # an alarm rings: on until it stops, whatever the conversation does
        self.dimmed = False
        self.level = 100             # the user's 0-100
        self.idle = 300              # the user's screen-off in seconds, 0: never
        self.saver_after = 0         # seconds before entering screensaver, 0: off
        self.idle_window = self.saver_window = None
        self.wake_at_end = False
        self.saver_level = 'style'
        self.saver_style = 'flip'
        self.saver_preview_style = ''
        self.saver_suspended = False  # full-screen photo frame still allows automatic screen-off
        self.ui_hold = False         # page focus/QR/CoWrite hold: prevent idle saver/blank
        self.ui_why = ''
        self.why = ''
        self._seq = 0                # passive until first real activity (prevents cold-boot spurious wake)
        self._blank_seq = 0          # monotonic counter for explicit voice screen-off
        self.saver_preview_seq = 0   # monotonic counter for explicit UI screensaver preview
        self.saver_keep_seq = 0      # monotonic counter to keep screensaver active during swipe

    def hold(self):
        if self.held is not True:
            self.held = True
            self.why = 'talk'
            self.saver_preview_style = ''
            self._publish_rules(activity=True)

    def release(self, activity=True):
        if self.held is not False:
            self.held = False
            if activity:
                self.saver_preview_style = ''
            self._publish_rules(activity=activity)

    def alarm(self, on):
        """An alarm rings: light the screen (it may be blank) and keep it on; when it stops, blank after
        the user's screen-off."""
        if self.ringing != on:
            self.ringing = on
            self.why = 'alarm'
            self._publish_rules(activity=True)

    def poke(self, why='talk'):
        """Wake the screen now (a wake word, a report); it blanks after the user's screen-off."""
        before = self.why, self.saver_preview_style
        self.why = why
        self.saver_preview_style = ''
        if self._write(activity=True):
            return True
        self.why, self.saver_preview_style = before
        return False

    def dim(self, on):
        if self.dimmed != on:
            self.dimmed = on
            self._publish_rules()

    def brightness(self, level, force=False):
        if force or self.level != level:
            self.level = level
            self._publish_rules()

    @property
    def sync_pending(self):
        return self._sync_retry is not None

    def _publish_rules(self, delay=1, *, activity=False, blank=False):
        # Retry the latest settings and holds. A failed alarm stop or hangup
        # must not keep the panel lit. Never repeat a one-shot blank or wake.
        if self._write(activity=activity, blank=blank) or self.sync_pending:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        def retry():
            self._sync_retry = None
            self._publish_rules(min(30, delay * 2))

        self._sync_retry = loop.call_later(delay, retry)

    def blank_after(self, seconds, rule, *, publish=True):
        self.idle = seconds
        self.idle_window = idle_window(rule)
        self.wake_at_end = bool(self.idle_window and rule.get('wake_at_end', True))
        if publish:
            self._publish_rules()

    def set_screensaver(self, after_seconds, rule, style, *, publish=True, preview_style=None):
        self.saver_after = after_seconds
        self.saver_style = style
        self.saver_window = idle_window(rule)
        mode = rule.get('brightness_mode', 'style')
        self.saver_level = rule['brightness'] if mode == 'custom' else mode
        self.saver_preview_style = preview_style if preview_style in SCREENSAVER_STYLES else ''
        if publish:
            self._publish_rules()

    def preview_screensaver(self, style=None):
        """Ask the blanker to show the screensaver now. False: it could not be told, and the request is
        dropped (the next write of some other setting must not start the preview after all)."""
        before = self.saver_preview_style, self.saver_preview_seq
        if style is not None:
            self.saver_preview_style = style if (isinstance(style, str) and style in SCREENSAVER_STYLES) else ''
        else:
            self.saver_preview_style = ''
        if self._write(activity=False, saver_preview=True):
            return True
        self.saver_preview_style, self.saver_preview_seq = before
        return False

    def keep_screensaver(self):
        return self._write(activity=False, saver_keep=True)

    def set_ui_hold(self, on, why=''):
        """Suppress idle auto-saver/blank while focus/CoWrite/QR is displayed (does not bump wake seq)."""
        before = self.ui_hold, self.ui_why, self.saver_suspended
        next_state = bool(on), (why if on else ''), (not on and why == 'photo')
        if next_state == before:
            return True
        self.ui_hold, self.ui_why, self.saver_suspended = next_state
        if self._write(activity=False):
            return True
        self.ui_hold, self.ui_why, self.saver_suspended = before
        return False

    def blank_now(self):
        """Request immediate screen-off once the spoken reply finishes (never bumps wake seq)."""
        self.held = False
        self._publish_rules(blank=True)

    @property
    def overlay_active(self):
        try:
            return ((HINT_PATH.parent / 'uxplay-mirroring-active').exists()
                    or (HINT_PATH.parent / 'intercom-call-active').exists())
        except OSError:
            return False

    def _write(self, activity, blank=False, saver_preview=False, saver_keep=False):
        before = self._seq, self._blank_seq, self.saver_preview_seq, self.saver_keep_seq
        ext_seq = None
        ext_blank_seq = None
        ext_saver_preview_seq = None
        ext_saver_keep_seq = None
        try:
            if HINT_PATH.is_file() and not HINT_PATH.is_symlink():
                cur = json.loads(HINT_PATH.read_text(encoding='utf-8'))
                if isinstance(cur, dict):
                    if type(cur.get('seq')) is int:
                        ext_seq = cur['seq']
                    if type(cur.get('blank_seq')) is int:
                        ext_blank_seq = cur['blank_seq']
                    if type(cur.get('saver_preview_seq')) is int:
                        ext_saver_preview_seq = cur['saver_preview_seq']
                    if type(cur.get('saver_keep_seq')) is int:
                        ext_saver_keep_seq = cur['saver_keep_seq']
        except (OSError, ValueError, TypeError):
            pass
        # Several atomic renames can collapse into one watcher notification.
        # Keep *different* actions ordered, even after a clock correction or
        # client restart. Passive writes must not generate an action.
        if activity or blank or saver_preview or saver_keep:
            previous = max(*before, ext_seq or 0, ext_blank_seq or 0,
                           ext_saver_preview_seq or 0, ext_saver_keep_seq or 0)
            stamp = max(previous + 1, time.time_ns())
        if activity:
            self._seq = stamp
        elif ext_seq is not None:
            self._seq = ext_seq
        if blank:
            self._blank_seq = stamp
        elif ext_blank_seq is not None:
            self._blank_seq = max(self._blank_seq, ext_blank_seq)
        if saver_preview:
            self.saver_preview_seq = stamp
        elif ext_saver_preview_seq is not None:
            self.saver_preview_seq = max(self.saver_preview_seq, ext_saver_preview_seq)
        if saver_keep:
            self.saver_keep_seq = stamp
        elif ext_saver_keep_seq is not None:
            self.saver_keep_seq = max(self.saver_keep_seq, ext_saver_keep_seq)
        ext_hold = self.overlay_active
        hint = {'hold': bool(self.held or self.ringing or ext_hold), 'ui_hold': bool(self.ui_hold), 'dim': self.dimmed,
                'client_hold': bool(self.held or self.ringing), 'saver_suspended': self.saver_suspended,
                'seq': self._seq, 'brightness': self.level, 'idle': self.idle,
                'idle_window': self.idle_window, 'wake_at_end': self.wake_at_end,
                'saver_after': self.saver_after, 'saver_window': self.saver_window, 'saver_level': self.saver_level,
                'saver_style': self.saver_style}
        if self.why:
            hint['why'] = self.why
        if self.ui_why:
            hint['ui_why'] = self.ui_why
        if self.saver_preview_style:
            hint['saver_preview_style'] = self.saver_preview_style
        if self._blank_seq > 0:
            hint['blank_seq'] = self._blank_seq
        if self.saver_preview_seq > 0:
            hint['saver_preview_seq'] = self.saver_preview_seq
        if self.saver_keep_seq > 0:
            hint['saver_keep_seq'] = self.saver_keep_seq
        if not hint['hold'] and self.idle:
            hint['after'] = self.idle   # for a blanker older than "idle": the time after a conversation
        tmp = HINT_PATH.with_name(f'.thinksmart-screen.{os.getpid()}.{time.monotonic_ns()}.tmp')
        try:
            HINT_PATH.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(hint), encoding='utf-8')
            tmp.replace(HINT_PATH)
            if self._sync_retry is not None:
                self._sync_retry.cancel()
                self._sync_retry = None
            return True
        except OSError as e:
            self._seq, self._blank_seq, self.saver_preview_seq, self.saver_keep_seq = before
            try:
                tmp.unlink()
            except OSError:
                pass
            log.warning('screen hint not written: %s', e)
            return False


def input_device(name):
    """/dev/input/eventN of the input device called `name` (from /proc/bus/input/devices)."""
    try:
        blocks = Path('/proc/bus/input/devices').read_text().split('\n\n')
    except OSError:
        return None
    for block in blocks:
        if f'N: Name="{name}"' in block:
            for word in block.split():
                if word.startswith('event'):
                    return f'/dev/input/{word}'
    return None


class Keys:
    """Volume up (gpio-keys), volume down (pm8941_resin) and the mic-mute switch (gpio-keys).
    on_step(±VOLUME_STEP) is a coroutine: the client knows whether an alarm is ringing (the keys then
    change only that ring's volume)."""

    def __init__(self, on_step, on_mic):
        self.on_step = on_step
        self.on_mic = on_mic
        self.mic_on = True
        self._fds = []

    def start(self):
        loop = asyncio.get_running_loop()
        for name in ('gpio-keys', 'pm8941_resin'):
            path = input_device(name)
            if not path:
                log.warning('input device %s not found', name)
                continue
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
            except OSError as e:
                log.warning('cannot open %s (%s): %s', path, name, e)
                continue
            self._fds.append(fd)
            loop.add_reader(fd, self._read, fd)
            if name == 'gpio-keys':
                self.mic_on = self._switch(fd, SW_MIC)
        log.info('keys: %d input devices, mic %s', len(self._fds), 'on' if self.mic_on else 'off')

    @staticmethod
    def _switch(fd, code):
        bits = array.array('B', [0] * 8)
        try:
            fcntl.ioctl(fd, EVIOCGSW, bits)
        except OSError:
            return True
        return bool(int.from_bytes(bytes(bits), 'little') >> code & 1)

    def _read(self, fd):
        try:
            data = os.read(fd, EVENT.size * 32)
        except BlockingIOError:
            return
        except OSError as e:
            log.warning('input device read failed (fd %s): %s', fd, e)
            try:
                asyncio.get_running_loop().remove_reader(fd)
            except Exception:
                pass
            try:
                os.close(fd)
            except OSError:
                pass
            if fd in self._fds:
                self._fds.remove(fd)
            return
        if not data:
            try:
                asyncio.get_running_loop().remove_reader(fd)
            except Exception:
                pass
            try:
                os.close(fd)
            except OSError:
                pass
            if fd in self._fds:
                self._fds.remove(fd)
            return
        for i in range(0, len(data) - EVENT.size + 1, EVENT.size):
            _sec, _usec, etype, code, value = EVENT.unpack_from(data, i)
            if etype == EV_KEY and code in (KEY_VOLUMEUP, KEY_VOLUMEDOWN) and value in (1, 2):
                step_val = VOLUME_STEP if code == KEY_VOLUMEUP else -VOLUME_STEP
                try:
                    coro = self.on_step(step_val, repeat=(value == 2))
                except TypeError:
                    coro = self.on_step(step_val)
                asyncio.create_task(coro)
            elif etype == EV_SW and code == SW_MIC:
                self.mic_on = bool(value)
                self.on_mic(self.mic_on)
