"""Optional Wayland player artwork. GTK owns the display and all access is on its main loop."""
import ctypes as c
import json
import math
import stat
import time
from pathlib import Path

LIB = '/usr/local/lib/libthinksmart_spectrum.so'
P = c.c_void_p
I = c.c_int
F = c.POINTER(c.c_float)
Stats = c.c_double * 14


def _function(lib, name, result, *types):
    fn = getattr(lib, name)
    fn.argtypes = list(types)
    fn.restype = result
    return fn


def _pointer(obj):
    # PyGObject holds the borrowed GDK object in a nameless capsule.
    return _function(c.pythonapi, 'PyCapsule_GetPointer', P, c.py_object, c.c_char_p)(obj.__gpointer__, None)


def _values(values, size, upper=1.0):
    return (isinstance(values, list) and len(values) == size
            and all(type(v) in (float, int) and 0 <= v <= upper and math.isfinite(v) for v in values))


def valid_frame(msg):
    return (msg.get('mode') in ('home', 'glow') and type(msg.get('dark')) is bool
            and type(msg.get('rotation')) is int and msg['rotation'] in (-1, 0, 1)
            and _values(msg.get('palette'), 15) and _values(msg.get('levels'), 4)
            and _values(msg.get('seed'), 6, 1e7) and _values(msg['seed'][1:], 5, 2))


class Spectrum:
    def __init__(self, window, glib, reply):
        self.window = window
        self.glib = glib
        self.reply = reply
        self.lib = self.layer = self.key = self.seq = None
        self.check = self.last = self.sent = 0
        self.disabled = self.readout = self.has_readout = False
        # One-shot maintenance test, armed locally by root only. There is no
        # command for it in WebKit. No audio source, input or visible pixels.
        try:
            marker = Path('/run/thinksmart-spectrum-probe').lstat()
            if (marker.st_uid == 0 and stat.S_ISREG(marker.st_mode) and not marker.st_mode & 0o022
                    and 0 <= time.time() - marker.st_mtime <= 90):
                glib.timeout_add_seconds(22, self._measure)
                self._isolate_probe()
        except (OSError, AttributeError, ImportError, ValueError, TypeError, RuntimeError):
            pass

    def _isolate_probe(self):
        # A second, continuously animated theme behind a transparent test draws
        # two desktops at once. Hold only its mascot, never a theme preference.
        from gi.repository import WebKit2
        until = int((time.time() + 73) * 1000)
        source = """(() => {
            if (location.port !== '8095' || window === top) return;
            const left = %d - Date.now();
            if (left < 52000 || left > 73000) return;
            let touched = false;
            function resume() {
                touched = true;
                window.tsBuddy?.freeze(false);
            }
            addEventListener('pointerdown', resume, { once: true, capture: true });
            setTimeout(() => {
                if (touched || !window.tsBuddy?.state().active) return;
                window.tsBuddy.freeze(true);
                setTimeout(resume, Math.min(54000, %d - Date.now()));
            }, left - 54000);
        })();""" % (until, until)
        manager = self.window.get_child().get_user_content_manager()
        manager.add_script(WebKit2.UserScript.new(source, WebKit2.UserContentInjectedFrames.ALL_FRAMES,
                                                  WebKit2.UserScriptInjectionTime.END,
                                                  ['http://127.0.0.1/*', 'http://localhost/*'], None))

    def _measure(self):
        modes = iter([('home', 0), ('glow', 0), ('home', 1), ('glow', -1)])
        started = None

        def step():
            nonlocal started
            if self.seq is not None or self.disabled or not self.window.get_mapped():
                return False
            try:
                if started is None:
                    which = next(modes, None)
                    if not which:
                        return False
                    mode, rotation = which
                    if not self._start(dict(mode=mode, rotation=rotation, dark=True, seed=[0] * 6,
                                            palette=[.29, .91, 1, .24, .54, 1, .53, .4, 1, .89, .31, .93, 1, .58, .5]),
                                       invisible=True):
                        return False
                    started = time.monotonic()
                if not self.layer:
                    return False
                t = time.monotonic() - started
                levels = (c.c_float * 4)(.5 + .3 * math.sin(8 * t), .35, .22, .9 if t % .5 < .045 else 0)
                if not self.lib.halo_feed(self.layer, levels) or t > 12:
                    s = self.stats()
                    print('spectrum-probe', json.dumps([round(v, 3) for v in s[:4] + s[9:]]), flush=True)
                    self.stop(False)
                    started = None
                return True
            except (OSError, AttributeError, ValueError, TypeError, RuntimeError, c.ArgumentError) as exc:
                print('spectrum-probe stopped', exc, flush=True)
                self.stop(False)
                return False

        if not self.layer:
            self.glib.timeout_add(40, step)
        return False

    def _load(self):
        lib = c.CDLL(LIB)
        _function(lib, 'halo_create', P, P, P, I, I, I, F, F, I)
        _function(lib, 'halo_destroy', None, P)
        _function(lib, 'halo_feed', I, P, F)
        _function(lib, 'halo_stats', None, P, c.POINTER(c.c_double))
        self.has_readout = hasattr(lib, 'halo_readout')
        if self.has_readout:
            _function(lib, 'halo_readout', I, P, c.POINTER(I), c.c_double, c.c_double, c.c_char_p, c.c_char_p)
        self.lib = lib

    def _start(self, msg, invisible=False):
        if not self.lib:
            self._load()
        if (self.window.get_allocated_width(), self.window.get_allocated_height()) != (1280, 800):
            return False
        display = self.window.get_display()
        surface = self.window.get_window()
        if not surface or 'Wayland' not in display.__gtype__.name:
            return False
        gdk = c.CDLL('libgdk-3.so.0')
        disp = _function(gdk, 'gdk_wayland_display_get_wl_display', P, P)(_pointer(display))
        parent = _function(gdk, 'gdk_wayland_window_get_wl_surface', P, P)(_pointer(surface))
        palette = (c.c_float * 15)(*msg['palette'])
        seed = (c.c_float * 6)(*msg['seed'])
        self.layer = self.lib.halo_create(disp, parent, msg['rotation'], msg['mode'] == 'glow',
                                          msg['dark'], palette, seed, invisible)
        if self.layer:
            self.window.queue_draw()  # commit the parent once for the new subsurface position
        return bool(self.layer)

    def _readout(self, info):
        # Legacy pages/libraries keep the web controls. The renderer only
        # accepts bounded geometry, times and plain text, never markup.
        if not self.has_readout:
            return False
        if (isinstance(info, list) and len(info) == 5 and isinstance(info[0], list)
                and len(info[0]) == 7 and all(type(v) is int and 0 <= v <= 1280 for v in info[0])
                and _values(info[1:3], 2, 86400) and info[2] > 0
                and all(isinstance(v, str) and len(v) <= 512 for v in info[3:])):
            box = (I * 7)(*info[0])
            lines = [v.replace('\0', ' ').encode('utf-8', 'replace') for v in info[3:]]
            if self.lib.halo_readout(self.layer, box, info[1], info[2], *lines):
                return True
        if self.readout:
            self.lib.halo_readout(self.layer, None, 0, 0, None, None)
        return False

    def stats(self):
        s = Stats()
        if self.layer:
            self.lib.halo_stats(self.layer, s)
        return list(s)

    def _expire(self):
        if self.layer and time.monotonic() - self.last < .3:
            return True
        self.check = 0
        self.stop()
        return False

    def stop(self, notify=True):
        if self.check:
            self.glib.source_remove(self.check)
            self.check = 0
        if self.layer:
            self.lib.halo_destroy(self.layer)
            self.layer = None
            if self.window.get_mapped():
                self.window.queue_draw()
        seq = self.seq
        self.seq = self.key = None
        self.readout = False
        self.sent = 0
        if notify and seq is not None:
            self.reply('tsSpectrumAck', {'seq': seq, 'ok': False})

    def receive(self, msg):
        seq = msg.get('seq')
        if type(seq) is not int or not 0 < seq < 2147483648:
            return
        if msg.get('stop') is True:
            if seq == self.seq:
                self.stop(False)
            return
        if not valid_frame(msg):
            return
        key = (seq, msg['rotation'], msg['mode'], msg['dark'], msg['palette'])
        if self.disabled:
            if self.seq != seq:
                self.seq = seq
                self.reply('tsSpectrumAck', {'seq': seq, 'ok': False, 'disabled': True})
            return
        try:
            if key != self.key:
                self.stop(False)
                self.seq = seq
                if not self._start(msg):
                    raise RuntimeError('unsupported display')
                self.key = key
                self.check = self.glib.timeout_add(160, self._expire)
            self.last = time.monotonic()
            if not self.lib.halo_feed(self.layer, (c.c_float * 4)(*msg['levels'])):
                raise RuntimeError('no frame callback')
            ready = self._readout(msg.get('info') if msg['mode'] == 'home' else None)
            if self.last - self.sent > .32 or ready != self.readout:
                self.readout = ready
                self.sent = self.last
                self.reply('tsSpectrumAck', {'seq': seq, 'ok': True, 'state': self.stats()[4:9], 'readout': ready})
        except (OSError, AttributeError, ValueError, TypeError, RuntimeError, c.ArgumentError) as exc:
            print('spectrum: using browser renderer:', exc, flush=True)
            self.disabled = True
            self.stop()
