"""R93 (Claude, 2026-12-19): AirPlay stops working after an update.

Readers reported that AirPlay no longer worked after updating. Findings:

* Since v1.2.1 the AirPlay switch is read only from config.json ``airplay`` (no longer from
  the plugin center). A ``false`` left by older versions was not always the user's choice
  (re-enabling in the plugin center never rewrote it; the admin device form saved the
  *running* state), so the client switched AirPlay off at every start, and the plugin
  center no longer showed it. Choices made by the new switch now carry
  ``airplay_pref_v = 2``; unmarked values are migrated once (off only if the old plugin
  center said off too).
* ``/api/airplay`` ``enabled`` used to mean "running right now"; it is now the switch,
  with ``running`` beside it. The admin form only switches AirPlay when the box was changed.
* iOS 27 phones may want H.265 (AirPlay features bit 42). The wrapper restarts uxplay with
  ``-h265`` when uxplay reports it, and drops options an older uxplay does not know.
* The slow turbo helper runs on its own thread instead of the uxplay output reader.

Nothing here touches systemd or a real device; every call is faked.
"""
from __future__ import annotations

import asyncio
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
_CAND_BIN = REPO_ROOT / 'device' / 'system' / 'bin'
_CAND_CLI = REPO_ROOT / 'device' / 'xiaozhi-client'
IS_REPO = _CAND_BIN.is_dir()
SYS_BIN = _CAND_BIN if IS_REPO else Path('/usr/local/bin')
CLIENT_ROOT = _CAND_CLI if _CAND_CLI.is_dir() else Path('/opt/thinksmart/client/current')
WRAPPER = SYS_BIN / 'thinksmart-airplay.py'
ADMIN_PY = REPO_ROOT / 'device' / 'admin' / 'thinksmart-admin.py'
ADMIN_HTML = REPO_ROOT / 'device' / 'admin' / 'web' / 'index.html'
INSTALL_SH = REPO_ROOT / 'device' / 'install.sh'
APP_JS = CLIENT_ROOT / 'web' / 'v2' / 'app.js'
for _p in (str(SYS_BIN), str(CLIENT_ROOT)):
    if os.path.isdir(_p) and _p not in sys.path:
        sys.path.insert(0, _p)


def _load_wrapper():
    loader = importlib.machinery.SourceFileLoader('ts_airplay_r93', str(WRAPPER))
    spec = importlib.util.spec_from_loader('ts_airplay_r93', loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _client_modules():
    try:
        from thinksmart_client import app as cli_app, net_ctl
    except (ImportError, OSError):
        return None, None
    return cli_app, net_ctl


HELP_174 = """Usage: uxplay [-n name] [-s wxh] [-p [n]] [(other options)]
-n name   Specify the network name of the AirPlay server
-nh       Do not add "@hostname" at the end of AirPlay server name
-h265     Support h265 (4K) video (with h265 versions of h264 plugins)
-pin[xxxx]Use a 4-digit pin code to control client access (default: no)
-vsync [x]Mirror mode: sync audio to video using timestamps (default)
-taper    Use a "tapered" AirPlay volume-control profile
-s wxh[@r]Request to client for video display resolution [refresh_rate]
          default 1920x1080[@60] (or 3840x2160[@60] with -h265 option)
-p n      Use TCP and UDP ports n,n+1,n+2. range 1024-65535
          use "-p n1,n2,n3" to set each port, "n1,n2" for n3 = n2+1
-vp ...   Choose the GSteamer h264 parser: default "h264parse"
-vd ...   Choose the GStreamer h264 decoder; default "decodebin"
-vc ...   Choose the GStreamer videoconverter; default "videoconvert"
-vs ...   Choose the GStreamer videosink; default "autovideosink"
-as ...   Choose the GStreamer audiosink; default "autoaudiosink"
-srgb     Display "Full range" [0-255] color, not "Limited Range"[16-235]
-nofreeze Do NOT leave frozen screen in place after reset
-nohold   Drop current connection when new client connects.
-reset n  Reset after 3n seconds client silence (default n=5, 0=never)
-fps n    Set maximum allowed streaming framerate, default 30
-m [mac]  Set MAC address (also Device ID);use for concurrent UxPlays
"""
HELP_168 = '\n'.join(l for l in HELP_174.splitlines() if not l.startswith(('-srgb', '-nofreeze', '-h265')))


class TestNetCtlSwitchState(unittest.TestCase):
    def _status(self, show_out: str):
        _, net_ctl = _client_modules()
        if net_ctl is None:
            self.skipTest('thinksmart_client not importable here')
        proc = types.SimpleNamespace(returncode=0, stdout=show_out, stderr='')
        with mock.patch.object(net_ctl.subprocess, 'run', return_value=proc), \
             mock.patch.object(net_ctl.os.path, 'isfile', return_value=True):
            return net_ctl.airplay_status_sync(force=True)

    def test_enabled_is_the_switch_and_running_is_separate(self):
        st = self._status('ActiveState=inactive\nUnitFileState=enabled\n')
        self.assertTrue(st['ok'])
        self.assertTrue(st['enabled'])
        self.assertFalse(st['running'])
        st = self._status('ActiveState=active\nUnitFileState=disabled\n')
        self.assertTrue(st['enabled'])
        self.assertTrue(st['running'])
        st = self._status('ActiveState=inactive\nUnitFileState=disabled\n')
        self.assertFalse(st['enabled'])
        self.assertFalse(st['running'])
        st = self._status('ActiveState=inactive\nUnitFileState=masked-runtime\n')
        self.assertFalse(st['enabled'])


class TestClientAirplayMigration(unittest.TestCase):
    def setUp(self):
        self.cli_app, self.net_ctl = _client_modules()
        if self.cli_app is None:
            self.skipTest('thinksmart_client not importable here')
        self.td = tempfile.TemporaryDirectory()
        self.plugins = Path(self.td.name) / 'plugins.json'
        self.env = mock.patch.dict(os.environ, {'THINKSMART_PLUGINS_FILE': str(self.plugins)})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.td.cleanup()

    def _dummy(self, pref, explicit):
        published = []
        d = types.SimpleNamespace(
            cfg={}, _airplay_pref=pref, _airplay_pref_explicit=explicit, airplay_state=None,
            airplay_lock=asyncio.Lock(),
            events=types.SimpleNamespace(publish=lambda ev, data: published.append((ev, data))),
        )
        d._init_airplay = types.MethodType(self.cli_app.Client._init_airplay, d)
        d.set_airplay = types.MethodType(self.cli_app.Client.set_airplay, d)
        return d

    @staticmethod
    def _st(enabled, running, ok=True):
        return {'ok': ok, 'available': True, 'enabled': enabled, 'running': running, 'unit_enabled': enabled,
                'mirroring': False, 'streaming': False, 'name': 'ThinkSmart'}

    def _run_init(self, pref, explicit, status, set_result=None):
        saved, calls = [], []

        def fake_set(want):
            calls.append(want)
            return set_result if set_result is not None else self._st(want, want)

        async def go():
            d = self._dummy(pref, explicit)
            with mock.patch.object(self.net_ctl, 'airplay_status_sync', return_value=status), \
                 mock.patch.object(self.net_ctl, 'set_airplay_sync', side_effect=fake_set), \
                 mock.patch.object(self.cli_app.config, 'save', side_effect=lambda **kw: saved.append(kw)):
                await d._init_airplay()
            return d
        d = asyncio.run(go())
        return d, calls, saved

    def test_stale_false_from_old_versions_turns_airplay_back_on_once(self):
        d, calls, saved = self._run_init(False, False, self._st(False, False))
        self.assertEqual(calls, [True])
        self.assertEqual(saved, [{'airplay': True, 'airplay_pref_v': 2}])
        self.assertTrue(d._airplay_pref_explicit)
        self.assertEqual(d.cfg, {'airplay': True, 'airplay_pref_v': 2})

    def test_old_plugin_center_off_stays_off(self):
        self.plugins.write_text(json.dumps({'version': 1, 'plugins': {'airplay': False, 'muse': True}}), encoding='utf-8')
        d, calls, saved = self._run_init(False, False, self._st(False, False))
        self.assertEqual(calls, [])
        self.assertEqual(saved, [{'airplay': False, 'airplay_pref_v': 2}])
        d, calls, saved = self._run_init(None, False, self._st(False, False))
        self.assertEqual(calls, [])
        self.assertEqual(saved, [{'airplay': False, 'airplay_pref_v': 2}])

    def test_legacy_true_beats_old_plugin_flag(self):
        self.plugins.write_text(json.dumps({'version': 1, 'plugins': {'airplay': False}}), encoding='utf-8')
        _, calls, saved = self._run_init(True, False, self._st(False, False))
        self.assertEqual(calls, [True])
        self.assertEqual(saved, [{'airplay': True, 'airplay_pref_v': 2}])

    def test_missing_pref_and_running_only_records_the_choice(self):
        _, calls, saved = self._run_init(None, False, self._st(True, True))
        self.assertEqual(calls, [])
        self.assertEqual(saved, [{'airplay': True, 'airplay_pref_v': 2}])

    def test_explicit_choice_is_enforced(self):
        _, calls, saved = self._run_init(False, True, self._st(True, True))
        self.assertEqual(calls, [False])
        self.assertEqual(saved, [{'airplay': False, 'airplay_pref_v': 2}])
        _, calls, saved = self._run_init(True, True, self._st(True, True))
        self.assertEqual((calls, saved), ([], []))

    def test_switch_on_but_service_stopped_is_started_again(self):
        _, calls, _ = self._run_init(True, True, self._st(True, False))
        self.assertEqual(calls, [True])

    def test_unreadable_status_changes_nothing(self):
        _, calls, saved = self._run_init(False, False, self._st(False, False, ok=False))
        self.assertEqual((calls, saved), ([], []))

    def test_failed_switch_is_not_saved(self):
        bad = dict(self._st(False, False), ok=False, error='x')
        _, calls, saved = self._run_init(False, False, self._st(False, False), set_result=bad)
        self.assertEqual(calls, [True])
        self.assertEqual(saved, [])

    def test_set_airplay_saves_the_marker(self):
        saved = []

        async def go():
            d = self._dummy(True, True)
            with mock.patch.object(self.net_ctl, 'set_airplay_sync', return_value=self._st(False, False)), \
                 mock.patch.object(self.cli_app.config, 'save', side_effect=lambda **kw: saved.append(kw)):
                st = await d.set_airplay(False)
            return d, st
        d, st = asyncio.run(go())
        self.assertFalse(st['enabled'])
        self.assertEqual(saved, [{'airplay': False, 'airplay_pref_v': 2}])
        self.assertIs(d._airplay_pref, False)

    def test_legacy_rule_reads_the_plugins_file_safely(self):
        lw = self.cli_app.legacy_airplay_want
        self.assertTrue(lw(None, plugins_path=str(self.plugins)))
        self.plugins.write_text('not json', encoding='utf-8')
        self.assertTrue(lw(False, plugins_path=str(self.plugins)))
        self.plugins.write_text(json.dumps({'plugins': {'airplay': True}}), encoding='utf-8')
        self.assertTrue(lw(False, plugins_path=str(self.plugins)))


@unittest.skipUnless(WRAPPER.is_file(), 'wrapper not found')
class TestWrapperH265AndOptions(unittest.TestCase):
    def setUp(self):
        self.ap = _load_wrapper()
        self.ap.get_deterministic_mac = lambda: '02:00:00:00:00:01'
        self.ap.get_airplay_name = lambda: 'ThinkSmart'
        self.td = tempfile.TemporaryDirectory()
        self.ap.AIRPLAY_STATE_PATH = Path(self.td.name) / 'state' / 'thinksmart-airplay.json'
        self.ap.CLIENT_CFG_PATH = str(Path(self.td.name) / 'config.json')

    def tearDown(self):
        self.td.cleanup()

    def test_help_parsing(self):
        o174 = self.ap.parse_uxplay_help(HELP_174)
        for flag in ('-n', '-nh', '-h265', '-srgb', '-nofreeze', '-vsync', '-s', '-pin', '-reset', '-taper', '-nohold'):
            self.assertIn(flag, o174)
        o168 = self.ap.parse_uxplay_help(HELP_168)
        self.assertNotIn('-srgb', o168)
        self.assertNotIn('-nofreeze', o168)

    def test_old_uxplay_gets_only_known_options(self):
        o168 = self.ap.parse_uxplay_help(HELP_168)
        with mock.patch.object(self.ap, 'uxplay_supported_options', return_value=o168):
            cmd = self.ap.build_cmd(True)
        self.assertNotIn('-srgb', cmd)
        self.assertNotIn('-nofreeze', cmd)
        self.assertNotIn('-h265', cmd)
        self.assertEqual(cmd[cmd.index('-nh') + 1], '-m')
        self.assertEqual(cmd[cmd.index('-m') + 2], '-s')

    def test_h265_mode_command(self):
        o174 = self.ap.parse_uxplay_help(HELP_174)
        with mock.patch.object(self.ap, 'uxplay_supported_options', return_value=o174):
            on, off = self.ap.build_cmd(True), self.ap.build_cmd(False)
        self.assertEqual(on[-1], '-h265')
        for cmd in (on, off):
            pipeline = cmd[cmd.index('-vc') + 1]
            self.assertIn('videocrop name=autocrop', pipeline)
            self.assertIn('pixel-aspect-ratio=1/1', pipeline)
            self.assertNotIn('name=autopar', pipeline)
        self.assertIn('thread-type=frame', on[on.index('-vd') + 1])
        self.assertNotIn('-h265', off)
        self.assertIn('thread-type=slice', off[off.index('-vd') + 1])
        for flag in ('-srgb', '-nofreeze', '-taper', '-nohold', '-reset'):
            self.assertIn(flag, off)
        with mock.patch.object(self.ap, 'uxplay_supported_options', return_value=None):
            self.assertEqual(self.ap.build_cmd(False), off)

    def test_h265_hint_lines(self):
        self.assertTrue(self.ap.needs_h265('raop_rtp_mirror: received type 0x01 packet with no payload:'))
        self.assertTrue(self.ap.needs_h265('this indicates non-h264 video but Airplay features bit 42 (SupportsScreenMultiCodec) is not set'))
        self.assertFalse(self.ap.needs_h265('Begin streaming to GStreamer video pipeline'))
        self.assertFalse(self.ap.needs_h265('raop_rtp_mirror starting mirroring'))

    def test_h265_switch_is_remembered_and_config_wins(self):
        self.assertFalse(self.ap.h265_mode())
        self.assertTrue(self.ap.remember_h265())
        self.assertTrue(self.ap.h265_mode())
        Path(self.ap.CLIENT_CFG_PATH).write_text(json.dumps({'airplay_h265': False}), encoding='utf-8')
        self.assertFalse(self.ap.h265_mode())
        Path(self.ap.CLIENT_CFG_PATH).write_text(json.dumps({'airplay_h265': True}), encoding='utf-8')
        self.ap.AIRPLAY_STATE_PATH.unlink()
        self.assertTrue(self.ap.h265_mode())

    def test_reader_loop_restarts_with_h265_on_the_hint(self):
        src = WRAPPER.read_text(encoding='utf-8')
        main_src = src[src.index('def main() -> int:'):]
        self.assertIn('if not h265_on and can_h265 and needs_h265(line):', main_src)
        self.assertIn('remember_h265()', main_src)
        self.assertIn('cmd = build_cmd(cfg_h265 if h265_forced else (h265_runtime or h265_mode()))', main_src)
        self.assertNotIn('set_hardware_turbo(', main_src.split('def handle_sig')[0].replace('request_hardware_turbo(', ''))

    def test_turbo_runs_off_the_reader_thread_in_order(self):
        calls, active = [], [0]
        peak = [0]
        lock = threading.Lock()

        def fake_turbo(on, pid=0, timeout=3):
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            time.sleep(0.05)
            calls.append((on, pid, timeout))
            with lock:
                active[0] -= 1

        with mock.patch.object(self.ap, 'set_hardware_turbo', side_effect=fake_turbo):
            t0 = time.monotonic()
            self.ap.request_hardware_turbo(True, 123)
            self.ap.request_hardware_turbo(False)
            self.ap.request_hardware_turbo(True, 456)
            self.ap.request_hardware_turbo(False)
            self.assertLess(time.monotonic() - t0, 0.04)
            self.assertTrue(self.ap.flush_hardware_turbo(3.0))
        self.assertEqual(peak[0], 1)
        self.assertEqual(calls[-1][:2], (False, 0))
        self.assertLessEqual(len(calls), 4)
        self.assertTrue(all(c[2] == self.ap.TURBO_HELPER_TIMEOUT for c in calls))


@unittest.skipUnless(ADMIN_PY.is_file() and ADMIN_HTML.is_file(), 'admin sources not in this tree')
class TestAdminDeviceForm(unittest.TestCase):
    def test_save_switches_airplay_only_when_the_box_changed(self):
        src = ADMIN_PY.read_text(encoding='utf-8')
        if 'force_airplay' not in src and 'airplay_detail' not in src:
            self.skipTest('admin device airplay form not present in this custom branch')
        self.assertIn("ap_changed = has_ap and bool(d.get('force_airplay'))", src)
        self.assertIn('if ap_changed:', src)
        self.assertNotIn('prev_ap is None or ap_en != prev_ap', src)
        self.assertIn("patch['airplay_pref_v'] = 2", src)
        self.assertIn("isinstance(cc.get('airplay'), bool) and cc.get('airplay_pref_v') == 2", src)
        self.assertIn("'running': bool(ap_o.get('running', ap_en_live))", src)
        html = ADMIN_HTML.read_text(encoding='utf-8')
        self.assertIn('payload.force_airplay = (apEl.checked !== window._lastDevAirplay);', html)
        self.assertIn('apd.running === false', html)


@unittest.skipUnless(INSTALL_SH.is_file(), 'install.sh not in this tree')
class TestInstallShPref(unittest.TestCase):
    def test_only_marked_off_disables_airplay(self):
        text = INSTALL_SH.read_text(encoding='utf-8')
        m = re.search(r'AP_PREF="\$\(python3 -B -c \'([^\']+)\'', text)
        if m is None:
            self.skipTest('install.sh does not toggle airplay service in this custom branch')
        code = m.group(1)
        self.assertIn('airplay_pref_v', code)
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / 'config.json'
            code_t = code.replace('/home/ubuntu/.config/thinksmart-client/config.json', str(cfg))
            for content, want in (('{"airplay": false}', ''), ('{"airplay": false, "airplay_pref_v": 2}', 'false'),
                                  ('{"airplay": true}', 'true'), ('{}', ''), ('[]', '')):
                cfg.write_text(content, encoding='utf-8')
                out = subprocess.run([sys.executable, '-I', '-B', '-c', code_t], capture_output=True, text=True, timeout=10)
                self.assertEqual(out.stdout.strip(), want, content)


@unittest.skipUnless(APP_JS.is_file(), 'client web page not in this tree')
class TestScreenCard(unittest.TestCase):
    def test_settings_card_shows_starting_state(self):
        js = APP_JS.read_text(encoding='utf-8')
        self.assertIn("ap.running === false", js)
        self.assertIn("const want = !(ui.airplay && ui.airplay.enabled);", js)


if __name__ == '__main__':
    unittest.main(verbosity=2)
