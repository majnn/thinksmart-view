"""Offline, virtual-time tests for ThinkSmart daemon recovery. No hardware touched."""
import importlib.util
import io
import subprocess
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

DEVICE = Path(__file__).resolve().parents[1]


def load(name):
    spec = importlib.util.spec_from_file_location(name, DEVICE / 'system' / 'bin' / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class GPURecovery(unittest.TestCase):
    def watch(self, inputs, overlays=()):
        gpu = load('gpu-watchdog')
        now = 0
        due = iter(inputs)
        event = next(due, None)
        restarts = []

        class Finished(Exception):
            pass

        def select(timeout):
            nonlocal now
            if timeout is not None and (event is None or now + timeout < event[0]):
                self.assertGreater(timeout, 0)
                now += timeout
                return []
            if not event:
                raise Finished
            now = event[0]
            return [1]

        def read(*_):
            nonlocal event
            data = event[1]
            event = next(due, None)
            return data

        def run(args, **_):
            if '-CONT' not in args:
                restarts.append(now)
            return SimpleNamespace(returncode=0)

        def exists(path):
            return any(path == gpu.OVERLAY_FLAGS[idx] and lo <= now < hi for idx, lo, hi in overlays)

        with patch.object(gpu, 'time', SimpleNamespace(monotonic=lambda: now)), \
             patch.object(gpu, 'os', SimpleNamespace(read=read, path=SimpleNamespace(exists=exists))), \
             patch.object(gpu, '_kiosk_pids', return_value=[]), \
             patch.object(gpu.subprocess, 'run', run), patch.object(gpu, 'log'), \
             self.assertRaises(Finished):
            gpu._watch(SimpleNamespace(stdout=Mock()), SimpleNamespace(select=select))
        return restarts

    def test_fault_in_cooldown_is_retained_and_coalesced(self):
        self.assertEqual(self.watch([(n, b'gpu fault\n') for n in (0, 8, 15, 40)]), [5, 65])

    def test_settle_still_applies_near_deadline(self):
        self.assertEqual(self.watch([(0, b'opcode error\n'), (64, b'hangcheck recover\n')]), [5, 69])

    def test_call_and_mirror_defer_pending_recovery(self):
        self.assertEqual(self.watch([(0, b'gpu fault\n'), (10, b'gpu fault\n')],
                                   [(1, 60, 71), (0, 71, 79)]), [5, 80])

    def test_partial_line_busy_at_deadline(self):
        self.assertEqual(self.watch([(0, b'gpu fa'), (1, b'ult\n'), (6, b'info\n')]), [6])
        self.assertEqual(self.watch([(0, b'healthy\n')]), [])


class AirPlayRecovery(unittest.TestCase):
    def setUp(self):
        self.ap = load('thinksmart-airplay')
        self.now = 0
        self.stop = Mock()
        self.stop.wait.side_effect = self.advance
        self.ap.time = SimpleNamespace(monotonic=lambda: self.now)
        self.ap.wayland_inode = Mock(return_value=1)
        self.ap.log = Mock()
        self.backoff = self.ap.RestartBackoff()

    def advance(self, seconds):
        self.now += seconds
        return False

    def retry(self, **kwargs):
        start = self.now
        self.backoff.wait(self.stop, 1, 'rc=1', **kwargs)
        return round(self.now - start, 2)

    def test_retries_are_capped_but_counts_are_not(self):
        self.assertEqual([self.retry() for _ in range(9)], [1, 2, 4, 8, 15, 30, 60, 60, 60])
        self.assertEqual(self.backoff.total_failures, 9)
        self.assertIn('consecutive=9, total=9', self.ap.log.call_args.args[0])

    def test_expected_yield_stable_run_and_compositor_reset(self):
        for kwargs in ({'expected': True}, {'uptime': 30}):
            self.assertEqual(self.retry(), 1)
            self.assertEqual(self.retry(**kwargs), 0.12)
        self.ap.wayland_inode.return_value = 2
        self.assertEqual(self.retry(), 0.12)
        self.assertEqual(self.backoff.streak, 0)
        self.assertEqual(self.backoff.total_failures, 2)

    def test_shutdown_and_new_wayland_socket_interrupt_wait(self):
        self.backoff.streak = 20
        self.ap.wayland_inode.side_effect = [1, 2]
        self.assertEqual(self.retry(), 2)
        self.assertEqual(self.backoff.streak, 0)
        self.ap.wayland_inode.side_effect = None
        self.stop.wait.side_effect = lambda _: True
        self.assertEqual(self.retry(), 0)

    def test_supervisor_handles_spawn_failure_and_same_socket_disconnect(self):
        ap = self.ap
        handler = {}
        def signal(sig, fn):
            handler[sig] = fn
        def wait(seconds):
            self.advance(seconds)
            if self.now >= 3:
                handler[ap.signal.SIGTERM](None, None)
            return False
        self.stop.wait.side_effect = wait
        self.stop.is_set.return_value = False
        proc = Mock(pid=7, stdout=io.StringIO("Error communicating with wayland\n"))
        proc.wait.return_value = 1
        flag = Mock()
        flag.exists.return_value = flag.is_symlink.return_value = False
        with patch.multiple(ap, MIRROR_FLAG_PATH=flag, INTERCOM_FLAG_PATH=flag,
                            _yield_flag_path=lambda: flag, set_audio_active=Mock(), set_webkit_paused=Mock(),
                            set_hardware_turbo=Mock(), apply_system_tuning=Mock(), wait_for_wayland=Mock(),
                            start_wayland_watchdog=Mock(), stop_proc=Mock(), boost_process_priority=Mock(),
                            build_cmd=lambda: ['uxplay', '-m', 'dummy'], _should_log_uxplay_line=lambda *_: False), \
             patch.object(ap.signal, 'signal', signal), patch.object(ap.threading, 'Event', return_value=self.stop), \
             patch.object(ap.subprocess, 'Popen', side_effect=[OSError(2, 'absent'), proc]) as spawn:
            self.assertEqual(ap.main(), 0)
        self.assertEqual(spawn.call_count, 2)
        self.assertEqual(self.now, 3)


class KioskLoop(unittest.TestCase):
    def drive(self, durations, stop_after=0):
        # Only shell built-ins are enabled. Never start the real browser or run pkill.
        src = (DEVICE / 'kiosk' / 'thinksmart-kiosk-app').read_text()
        shell = src.replace('/usr/bin/python3 -B /usr/local/bin/thinksmart-kiosk.py',
                            'printf "%d\\n" "$elapsed"; [ "$#" -gt 0 ] || exit 0; shift')
        self.assertNotIn('/usr/bin/python3', shell)
        self.assertNotIn('/usr/local/bin/', shell)
        shell = shell.replace(' </proc/uptime', '').replace('kill -0 "$WESTON_PID"', 'active')
        stubs = """
elapsed=0
id() { echo 1000; }
systemctl() { :; }
pkill() { :; }
sleep() { elapsed=$((elapsed + $1)); }
active() { [ "$limit" = 0 ] || [ "$elapsed" -lt "$limit" ]; }
"""
        data = ''.join(f'100.10 12.00\n{100 + n}.20 17.00\n' for n in durations)
        data += '300.00 0.00\n'
        p = subprocess.run(['/bin/sh', '-c', stubs + f'limit={stop_after}\n' + shell, 'test',
                            *map(str, durations)], env={'PATH': '/nonexistent'}, input=data,
                           text=True, timeout=3, capture_output=True, check=True)
        return [int(t) for t in p.stdout.splitlines()]

    def test_short_restarts_back_off_until_a_stable_run(self):
        self.assertEqual(self.drive([1, 2, 3, 4, 5, 30, 1]), [0, 2, 6, 14, 30, 46, 48, 50])

    def test_weston_exit_during_cooldown_stops_restarts(self):
        self.assertEqual(self.drive([1, 1, 1, 1, 1], stop_after=8), [0, 2, 6])


if __name__ == '__main__':
    unittest.main()
