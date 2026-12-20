"""R94 (Claude, 2026-12-19): the whole screen went black for 2-3 seconds and came back on the home page.

Weston 13 aborts in weston_output_finish_frame() when a frame's time is earlier than the one before it
(10-inch, 2026-12-19 09:11:39, while the photo frame was open; 8-inch, 2026-12-17 21:11:22). The msm
display driver can work the time of one frame out twice and get a second answer that is a few us earlier.

* libweston_frametime.so is preloaded into Weston only and repeats the last time instead.
* thinksmart-kiosk-session uses it only if Weston 13 starts with it, and otherwise starts Weston as before.
* The session also empties the console behind Weston (the 10-inch showed its boot log there).

On a device one private Weston runs off screen for about 3 seconds; the real screen is never touched.
"""
from __future__ import annotations

import ctypes
import hashlib
import importlib.util
import os
from pathlib import Path
import platform
import pty
import re
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
import unittest

REPO_ROOT = Path(__file__).resolve().parents[2]
DEV_DIR = REPO_ROOT / 'device'
IS_REPO = (DEV_DIR / 'home' / 'thinksmart-home.py').is_file()
PREBUILT = DEV_DIR / 'prebuilt' / 'arm64'
INSTALLED = '/usr/local/lib/libweston_frametime.so'
SESSION = DEV_DIR / 'kiosk' / 'thinksmart-kiosk-session' if IS_REPO else Path('/usr/local/bin/thinksmart-kiosk-session')
LIB = PREBUILT / 'libweston_frametime.so' if IS_REPO else Path(INSTALLED)
CLEAR = b'\x1b[r\x1b[H\x1b[2J\x1b[3J\x1b[?25l'
ON_SCREEN = sys.platform == 'linux' and platform.machine() == 'aarch64' and shutil.which('weston') is not None

FAKE_WESTON = '''#!/bin/sh
if [ "$1" = --version ]; then
    echo "trial preload=[$LD_PRELOAD]" >>"$FAKE_LOG"
    [ -n "$FAKE_TRIAL_FAILS" ] && exit 1
    echo "weston $FAKE_VERSION"
    exit 0
fi
echo "start preload=[${LD_PRELOAD-unset}] args=$*" >>"$FAKE_LOG"
'''


class SessionScriptTest(unittest.TestCase):
    """Runs the real session script with a fake weston on PATH."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='ts-r94-'))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.lib = self.tmp / 'libweston_frametime.so'
        text = SESSION.read_text(encoding='utf-8')
        self.assertEqual(text.count(INSTALLED), 1)
        self.script = self.tmp / 'session'
        self.script.write_text(text.replace(INSTALLED, str(self.lib)), encoding='utf-8')
        fake = self.tmp / 'bin' / 'weston'
        fake.parent.mkdir()
        fake.write_text(FAKE_WESTON, encoding='utf-8')
        fake.chmod(0o755)

    def run_session(self, *, stdin=subprocess.DEVNULL, version='13.0.0', trial_fails=False):
        log = self.tmp / 'log'
        env = {'PATH': f'{self.tmp}/bin:/usr/bin:/bin', 'XDG_RUNTIME_DIR': str(self.tmp),
               'FAKE_LOG': str(log), 'FAKE_VERSION': version, 'FAKE_TRIAL_FAILS': '1' if trial_fails else ''}
        r = subprocess.run(['/bin/sh', str(self.script)], env=env, stdin=stdin, capture_output=True, text=True, timeout=20)
        self.assertEqual(r.returncode, 0, r.stderr)
        return log.read_text(encoding='utf-8').splitlines(), r

    def test_weston_13_gets_the_library(self):
        self.lib.write_bytes(b'x')
        lines, r = self.run_session()
        cfg = f'--config={self.tmp}/thinksmart-weston.ini'
        self.assertEqual(lines, [f'trial preload=[{self.lib}]', f'start preload=[{self.lib}] args={cfg}'])
        self.assertNotIn('starting without it', r.stderr)
        self.assertIn('shell=kiosk-shell.so', (self.tmp / 'thinksmart-weston.ini').read_text(encoding='utf-8'))

    def test_weston_starts_without_the_library_when_it_is_missing(self):
        lines, r = self.run_session()
        self.assertEqual(lines, [f'start preload=[unset] args=--config={self.tmp}/thinksmart-weston.ini'])
        self.assertEqual(r.stderr, '')

    def test_other_weston_or_failed_trial_starts_without_it_and_says_so(self):
        self.lib.write_bytes(b'x')
        for kw in ({'version': '14.0.1'}, {'version': '130.0'}, {'trial_fails': True}):
            with self.subTest(**kw):
                (self.tmp / 'log').unlink(missing_ok=True)
                lines, r = self.run_session(**kw)
                self.assertEqual(lines[1:], [f'start preload=[unset] args=--config={self.tmp}/thinksmart-weston.ini'])
                self.assertIn('starting without it', r.stderr)

    def test_console_behind_weston_is_emptied(self):
        master, slave = pty.openpty()
        try:
            _, r = self.run_session(stdin=slave)
            os.set_blocking(master, False)
            self.assertEqual(os.read(master, 4096), CLEAR)
            self.assertEqual(r.stdout, '')
        finally:
            os.close(master)
            os.close(slave)
        self.assertEqual(self.run_session()[1].stdout, '')  # no terminal: nothing is written anywhere


@unittest.skipUnless(LIB.is_file(), 'library not in this tree')
class LibraryFileTest(unittest.TestCase):
    def test_is_an_arm64_shared_library_with_the_expected_names(self):
        data = LIB.read_bytes()
        self.assertEqual(data[:6], b'\x7fELF\x02\x01')
        e_type, e_machine = struct.unpack_from('<HH', data, 16)
        self.assertEqual((e_type, e_machine), (3, 183))  # shared object, AArch64
        for name in (b'weston_output_finish_frame\0', b'weston_frametime_pick\0', b'libc.so.6\0', b'LD_PRELOAD\0'):
            self.assertIn(name, data)
        self.assertLess(len(data), 16384)

    @unittest.skipUnless(IS_REPO, 'repo only')
    def test_checksum_source_and_notes_ship_with_it(self):
        sums = dict(reversed(line.split()) for line in (PREBUILT / 'SHA256SUMS').read_text().splitlines())
        self.assertEqual(sums['libweston_frametime.so'], hashlib.sha256(LIB.read_bytes()).hexdigest())
        src = (PREBUILT / 'weston_frametime.c').read_text(encoding='utf-8')
        self.assertIn('weston_output_finish_frame(void *output, const struct timespec *stamp, unsigned int flags)', src)
        self.assertIn('weston_frametime.c', (PREBUILT / 'README.md').read_text(encoding='utf-8'))

    @unittest.skipUnless(IS_REPO, 'repo only')
    def test_sync_update_and_installer_all_deliver_it(self):
        def load(name, path):
            spec = importlib.util.spec_from_file_location(name, str(path))
            mod = importlib.util.module_from_spec(spec)
            sys.modules[name] = mod
            self.addCleanup(sys.modules.pop, name, None)
            spec.loader.exec_module(mod)
            return mod
        sync = load('ts_sync_r94', REPO_ROOT / 'tools' / 'sync_device.py')
        ota_path = DEV_DIR / 'system' / 'bin' / 'thinksmart_ota.py'
        manifests = [sync.collect_module_files({'kiosk'})]
        if ota_path.is_file():
            ota = load('ts_ota_r94', ota_path)
            manifests.append(ota.collect_device_manifest(DEV_DIR))
        want = hashlib.sha256(LIB.read_bytes()).hexdigest()
        for items in manifests:
            hit = [i for i in items if i['remote_path'] == INSTALLED]
            self.assertEqual([(i['module'], i['owner'], i['mode'], i['sha256']) for i in hit], [('kiosk', 'root', 0o755, want)])
        self.assertRegex((DEV_DIR / 'install.sh').read_text(encoding='utf-8'),
                         r'install -D -m 0755 "\$PREBUILT_DIR/libweston_frametime\.so" ' + re.escape(INSTALLED))


@unittest.skipUnless(ON_SCREEN and LIB.is_file(), 'needs a ThinkSmart screen')
class OnDeviceTest(unittest.TestCase):
    def test_never_hands_over_an_earlier_time(self):
        pick = ctypes.CDLL(str(LIB)).weston_frametime_pick
        pick.restype = ctypes.c_longlong
        pick.argtypes = [ctypes.c_longlong, ctypes.c_longlong]
        t = 70_000_000_000_000
        for last, stamp, want in ((0, t, t), (t, t + 16_708_640, t + 16_708_640), (t, t, t), (t, t - 1, t),
                                  (t, t - 5_000, t), (t, t - 16_708_640, t), (t, 0, t), (0, 0, 0)):
            with self.subTest(last=last, stamp=stamp):
                self.assertEqual(pick(last, stamp), want)

    def test_private_weston_runs_with_it_and_its_programs_do_not_get_it(self):
        tmp = Path(tempfile.mkdtemp(prefix='ts-r94-', dir='/tmp'))
        self.addCleanup(shutil.rmtree, tmp, True)
        tmp.chmod(0o700)
        child = tmp / 'child.sh'
        child.write_text(f'#!/bin/sh\necho "${{LD_PRELOAD-unset}}" >{tmp}/child.tmp; mv {tmp}/child.tmp {tmp}/child.txt\n'
                         'exec weston-simple-shm >/dev/null 2>&1\n', encoding='utf-8')
        child.chmod(0o755)
        ini = tmp / 'w.ini'
        ini.write_text(f'[core]\nshell=kiosk-shell.so\nidle-time=0\nrequire-input=false\n[autolaunch]\npath={child}\n', encoding='utf-8')
        env = {'PATH': '/usr/bin:/bin', 'HOME': str(tmp), 'XDG_RUNTIME_DIR': str(tmp), 'LD_PRELOAD': str(LIB)}
        with open(tmp / 'log.txt', 'wb') as log:
            p = subprocess.Popen(['/usr/bin/weston', '--backend=headless', '--renderer=pixman', '--width=320', '--height=200',
                                  '--socket=ts-r94', f'--config={ini}'], env=env, cwd=str(tmp), stdout=log, stderr=log, start_new_session=True)
            try:
                end = time.monotonic() + 10
                while not (tmp / 'child.txt').is_file() and p.poll() is None and time.monotonic() < end:
                    time.sleep(0.05)
                time.sleep(1.5)  # about 90 frames
                self.assertIsNone(p.poll(), (tmp / 'log.txt').read_text(errors='replace')[-600:])
                self.assertIn(LIB.name, Path(f'/proc/{p.pid}/maps').read_text())
            finally:
                if p.poll() is None:
                    p.terminate()
                    try:
                        p.wait(5)
                    except subprocess.TimeoutExpired:
                        os.killpg(p.pid, signal.SIGKILL)
                        p.wait(5)
        self.assertEqual((tmp / 'child.txt').read_text().strip(), 'unset')
        text = (tmp / 'log.txt').read_text(errors='replace')
        self.assertNotIn('ld.so', text)
        self.assertNotIn('went back', text)

    @unittest.skipIf(IS_REPO, 'checks the installed screen')
    def test_running_screen_uses_it_for_weston_only(self):
        pid = subprocess.run(['systemctl', 'show', '-p', 'MainPID', '--value', 'thinksmart-kiosk.service'],
                             capture_output=True, text=True, timeout=10).stdout.strip()
        if not pid.isdigit() or pid == '0':
            self.skipTest('the kiosk is not running')
        with_lib = set()
        for d in Path('/proc').iterdir():
            if d.name.isdigit() and d.name != str(os.getpid()):  # the tests above loaded it here too
                try:
                    if 'libweston_frametime.so' in (d / 'maps').read_text(errors='replace'):
                        with_lib.add((d.name, (d / 'comm').read_text().strip()))
                except PermissionError:
                    self.skipTest('needs root')
                except OSError:
                    continue
        self.assertEqual(with_lib, {(pid, 'weston')})


if __name__ == '__main__':
    unittest.main(verbosity=2)
