"""Offline tests for the optional spectrum layer. Never create a real surface or audio stream."""
import ast
import hashlib
import importlib.util
from pathlib import Path
import struct
import sys
import threading
import unittest
from unittest.mock import Mock, patch

DEV = Path(__file__).resolve().parents[1]
REPO = (DEV / 'kiosk/thinksmart_spectrum.py').is_file()
BIN = DEV / 'kiosk' if REPO else Path('/usr/local/bin')
PREBUILT = DEV / 'prebuilt/arm64' if REPO else Path('/usr/local/lib')


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {name: mod}):
        spec.loader.exec_module(mod)
    return mod


sp = load('spectrum_layer_test', BIN / 'thinksmart_spectrum.py')


class KioskMaintenance(unittest.TestCase):
    def test_proc_walk_is_off_main_loop_and_does_not_overlap(self):
        # Run only the worker launcher. Never scan or adjust real processes.
        source = ast.parse((BIN / 'thinksmart-kiosk.py').read_text())
        fn = next(n for n in source.body if isinstance(n, ast.FunctionDef)
                  and n.name == '_schedule_webkit_oom_scores')
        entered, release = threading.Event(), threading.Event()
        workers = []

        def scan():
            workers.append(threading.get_ident())
            entered.set()
            release.wait(3)

        scope = dict(threading=threading, _oom_scan=None, _stamp_webkit_oom_scores=scan)
        exec(compile(ast.Module(body=[fn], type_ignores=[]), '<kiosk-worker>', 'exec'), scope)
        launch = scope[fn.name]
        launch()
        first = scope['_oom_scan']
        try:
            self.assertTrue(entered.wait(2))
            self.assertNotEqual(workers[0], threading.get_ident())
            self.assertTrue(first.daemon)
            launch()
            self.assertIs(scope['_oom_scan'], first)
        finally:
            release.set()
            first.join(2)
        self.assertFalse(first.is_alive())
        launch()
        scope['_oom_scan'].join(2)
        self.assertEqual(len(workers), 2)


class PlayerLayer(unittest.TestCase):
    def setUp(self):
        self.window, self.loop, self.reply = Mock(), Mock(), Mock()
        self.loop.timeout_add.return_value = 44
        with patch.object(Path, 'lstat', side_effect=FileNotFoundError()):
            self.player = sp.Spectrum(self.window, self.loop, self.reply)
        self.player.lib = Mock()
        self.player.lib.halo_feed.return_value = 1
        self.msg = dict(seq=1, mode='home', rotation=0, dark=True, palette=[.25] * 15,
                        levels=[.3, .7, .2, .9], seed=[0] * 6)

    def fake_start(self):
        def start(msg, invisible=False):
            self.player.layer = msg['seq']
            return True
        self.player._start = Mock(side_effect=start)

    def test_malformed_values_do_not_create_a_layer(self):
        self.fake_start()
        for changes in [dict(seq=True), dict(rotation=2), dict(rotation=False), dict(mode='lines'),
                        dict(dark='night'), dict(palette=[.3] * 14), dict(levels=[0, 0, 0, float('nan')]),
                        dict(seed=[0] * 5 + [3]), dict(levels=[-1, 0, 0, 0]), dict(levels=[1, True, 1, 1])]:
            self.player.receive({**self.msg, **changes})
        self.player._start.assert_not_called()
        self.reply.assert_not_called()

    def test_stream_reuses_layer_and_releases_it_on_stale_meter(self):
        self.fake_start()
        with patch.object(sp.time, 'monotonic', return_value=10) as clock:
            self.player.receive(self.msg)
            self.player.receive(self.msg)
            self.assertTrue(self.player._expire())
            self.assertEqual(self.player._start.call_count, 1)
            self.assertEqual(self.player.lib.halo_feed.call_count, 2)
            self.reply.assert_called_once_with('tsSpectrumAck', dict(seq=1, ok=True, state=[0] * 5, readout=False))
            clock.return_value += .4
            self.assertFalse(self.player._expire())
            self.reply.assert_called_with('tsSpectrumAck', dict(seq=1, ok=False))
            self.player.stop()
            self.player.lib.halo_destroy.assert_called_once_with(1)

    def test_lyrics_and_time_follow_packets_without_ack_per_tick(self):
        self.fake_start()
        self.player.has_readout = True
        fn = self.player.lib.halo_readout
        fn.return_value = 1
        box = [68, 582, 149, 982, 78, 412, 530]
        info = [box, 82.1, 235, '第一句', '下\0一句']
        with patch.object(sp.time, 'monotonic', return_value=12):
            self.player.receive({**self.msg, 'info': info})
            self.assertTrue(self.player.readout)
            self.assertTrue(self.reply.call_args.args[1]['readout'])
            self.assertEqual(list(fn.call_args.args[1]), box)
            self.assertEqual(fn.call_args.args[2:], (82.1, 235, '第一句'.encode(), '下 一句'.encode()))
            info[1] = 82.14
            self.player.receive({**self.msg, 'info': info})
            self.assertEqual(fn.call_args.args[2], 82.14)
            self.assertEqual(self.reply.call_count, 1)
            # Failure of the controls must not interrupt the halo.
            fn.return_value = 0
            self.player.receive({**self.msg, 'info': info})
            fn.assert_called_with(1, None, 0, 0, None, None)
            self.assertFalse(self.reply.call_args.args[1]['readout'])
            self.assertTrue(self.reply.call_args.args[1]['ok'])
            self.assertFalse(self.player.disabled)
            self.assertEqual(self.player._start.call_count, 1)

    def test_invalid_readout_and_older_kiosks_keep_web_controls(self):
        self.fake_start()
        box = [50, 1010, 131, 538, 50, 836, 700]
        info = [box, 10, 233, '当前', '下一句']
        self.player.receive({**self.msg, 'info': info})
        self.assertFalse(self.player.readout)
        self.player.has_readout = True
        for i, val in [(0, box[:-1]), (0, [True] * 7), (0, box[:-1] + [1281]),
                       (1, -1), (1, float('nan')), (1, float('inf')), (2, 0), (2, 86401),
                       (3, None), (3, '歌' * 513), (4, []), (4, 0)]:
            bad = info.copy()
            bad[i] = val
            self.player.receive({**self.msg, 'info': bad})
        self.player.receive({**self.msg, 'mode': 'glow', 'info': info})
        self.player.lib.halo_readout.assert_not_called()
        self.assertFalse(self.player.readout)
        self.assertFalse(self.player.disabled)

    def test_rotation_replaces_surface_and_old_stop_is_ignored(self):
        self.fake_start()
        self.player.receive(self.msg)
        for seq, rotation in [(2, 1), (3, -1), (4, 0)]:
            self.player.receive({**self.msg, 'seq': seq, 'rotation': rotation, 'mode': 'glow'})
            self.player.receive(dict(seq=seq - 1, stop=True))
            self.assertEqual(self.player.layer, seq)
        self.player.receive(dict(seq=4, stop=True))
        self.assertIsNone(self.player.layer)
        self.assertEqual(self.player.lib.halo_destroy.call_count, 4)
        self.assertEqual(self.loop.source_remove.call_count, 4)

    def test_failure_relinquishes_control_to_webkit(self):
        self.fake_start()
        self.player.lib.halo_feed.return_value = 0
        with patch('builtins.print'):
            self.player.receive(self.msg)
        self.assertTrue(self.player.disabled)
        self.assertIsNone(self.player.layer)
        self.player.receive({**self.msg, 'seq': 2})
        self.reply.assert_called_with('tsSpectrumAck', dict(seq=2, ok=False, disabled=True))
        self.assertEqual(self.player._start.call_count, 1)

    def test_wrong_window_geometry_never_enters_wayland(self):
        self.window.get_allocated_width.return_value = 800
        self.window.get_allocated_height.return_value = 1280
        self.assertFalse(self.player._start(self.msg))
        self.player.lib.halo_create.assert_not_called()

    def test_diagnostic_yields_to_real_playback(self):
        self.player._start = Mock(return_value=False)
        self.player._measure()
        step = self.loop.timeout_add.call_args.args[1]
        self.player.seq = 3
        self.assertFalse(step())
        self.player._start.assert_not_called()


@unittest.skipUnless(REPO, 'source tree only')
class Packaging(unittest.TestCase):
    def test_arm64_and_deployment(self):
        lib = PREBUILT / 'libthinksmart_spectrum.so'
        data = lib.read_bytes()
        self.assertEqual(data[:6], b'\x7fELF\x02\x01')
        self.assertEqual(struct.unpack_from('<HH', data, 16), (3, 183))
        for symbol in (b'halo_create', b'halo_feed', b'halo_stats', b'halo_destroy', b'halo_readout'):
            self.assertIn(symbol + b'\0', data)
        sums = dict(reversed(line.split()) for line in (PREBUILT / 'SHA256SUMS').read_text().splitlines())
        self.assertEqual(sums[lib.name], hashlib.sha256(data).hexdigest())
        sync = load('sp_sync_test', DEV.parent / 'tools/sync_device.py')
        ota_path = DEV / 'system/bin/thinksmart_ota.py'
        manifests = [sync.collect_module_files({'kiosk'})]
        if ota_path.is_file():
            ota = load('sp_ota_test', ota_path)
            manifests.append(ota.collect_device_manifest(DEV))
        for items in manifests:
            for local, rp, mode in [(lib, sp.LIB, 0o755),
                                    (BIN / 'thinksmart_spectrum.py', '/usr/local/bin/thinksmart_spectrum.py', 0o644),
                                    (BIN / 'web/spectrum_layer.js', '/usr/local/share/thinksmart-kiosk/spectrum_layer.js', 0o644)]:
                hits = [m for m in items if m['remote_path'] == rp]
                self.assertEqual([(m['module'], m['owner'], m['mode'], m['sha256']) for m in hits],
                                 [('kiosk', 'root', mode, hashlib.sha256(local.read_bytes()).hexdigest())])
