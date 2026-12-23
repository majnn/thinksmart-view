"""Avahi recovery tests. No real unit changes, privileged program or network."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1] / 'system'
if not (ROOT / 'sbin/thinksmart-airplay-discovery').is_file():
    ROOT = Path('/usr/local')


def load(name, filename):
    loader = importlib.machinery.SourceFileLoader(name, str(ROOT / filename))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    loader.exec_module(module)
    return module


helper = load('ts_avahi_check', 'sbin/thinksmart-airplay-discovery')
wrapper = load('ts_avahi_wrapper', 'bin/thinksmart-airplay.py')
SERVICE, SOCKET = helper.SERVICE, helper.SOCKET
BLOCKED = (b'[server]\r\nallow-interfaces=wlan0\r\n#disable-publishing=yes\r\n'
           b'[publish]\r\n disable-publishing = yes\r\n'
           b'disable-user-service-publishing=yes  # previous setting\r\n'
           b'publish-workstation=no\r\n[reflector]\r\nenable-reflector=no')
FIXED = BLOCKED.replace(b' = yes', b' = no').replace(b'publishing=yes  ', b'publishing=no  ')


class TestDiscovery(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.conf = Path(td.name) / 'avahi-daemon.conf'
        self.conf.write_bytes(FIXED)
        self.conf.chmod(0o640)
        self.backup = self.conf.with_name(self.conf.name + '.before-thinksmart')
        self.units = {u: ('enabled', 'active') for u in (SERVICE, SOCKET)}
        self.actions = []
        self.fail = ''
        for name, value in [('CONF', self.conf), ('_ctl', self.ctl)]:
            p = patch.object(helper, name, value)
            p.start()
            self.addCleanup(p.stop)

    def ctl(self, *args):
        if args[0] == 'show':
            result = []
            for unit, (mode, state) in self.units.items():
                load_state = 'masked' if mode.startswith('masked') else 'loaded'
                result.append(f'Id={unit}\nLoadState={load_state}\nActiveState={state}\nUnitFileState={mode}')
            return '\n\n'.join(result)
        self.actions.append(args)
        if args[0] == self.fail:
            raise subprocess.CalledProcessError(1, args)
        return ''

    def test_healthy_service_is_read_only(self):
        before = self.conf.stat()
        helper.ensure_discovery()
        self.assertEqual(self.actions, [])
        self.assertEqual(self.conf.stat().st_ino, before.st_ino)
        self.assertFalse(self.backup.exists())

    def test_masked_service_and_socket_with_publishing_blocked(self):
        self.units = {SERVICE: ('masked', 'inactive'), SOCKET: ('masked-runtime', 'inactive')}
        self.conf.write_bytes(BLOCKED)
        helper.ensure_discovery()
        self.assertEqual(self.actions, [
            ('unmask', SERVICE, SOCKET), ('--runtime', 'unmask', SERVICE, SOCKET),
            ('enable', SERVICE, SOCKET), ('start', SOCKET, SERVICE), ('is-active', '--quiet', SERVICE)])
        self.assertEqual(self.conf.read_bytes(), FIXED)
        self.assertEqual(self.conf.stat().st_mode & 0o777, 0o640)
        self.assertEqual(self.backup.read_bytes(), BLOCKED)

    def test_running_but_user_services_blocked(self):
        self.conf.write_bytes(b'[publish]\ndisable-user-service-publishing=yes\n')
        helper.ensure_discovery()
        self.assertIn(('restart', SERVICE), self.actions)
        self.assertEqual(self.conf.read_bytes(), b'[publish]\ndisable-user-service-publishing=no\n')
        self.actions.clear()
        helper.ensure_discovery()
        self.assertFalse(self.actions)

    def test_inactive_only_starts(self):
        self.units[SERVICE] = ('enabled', 'inactive')
        helper.ensure_discovery()
        self.assertEqual(self.actions[0], ('start', SOCKET, SERVICE))
        self.assertFalse(self.backup.exists())

    def test_disabled_on_boot_but_running(self):
        self.units[SERVICE] = ('disabled', 'active')
        helper.ensure_discovery()
        self.assertEqual(self.actions, [('enable', SERVICE), ('is-active', '--quiet', SERVICE)])

    def test_failed_restart_restores_config(self):
        self.conf.write_bytes(BLOCKED)
        self.fail = 'restart'
        with self.assertRaises(subprocess.CalledProcessError):
            helper.ensure_discovery()
        self.assertEqual(self.conf.read_bytes(), BLOCKED)
        self.assertEqual(self.actions[-1], ('start', SERVICE))

    def test_missing_unit_and_symlinks_are_not_rewritten(self):
        self.conf.write_bytes(BLOCKED)
        self.conf.rename(self.backup)
        self.conf.symlink_to(self.backup)
        with self.assertRaises(RuntimeError):
            helper.ensure_discovery()
        self.units.clear()
        with self.assertRaises(RuntimeError):
            helper.ensure_discovery()
        self.assertEqual(self.backup.read_bytes(), BLOCKED)
        self.assertFalse(self.actions)

    def test_default_and_other_sections(self):
        body = b'[server]\ndisable-publishing=yes\n[publish]\n#disable-publishing=yes\n'
        self.assertEqual(helper.publishing_config(body), body)
        self.assertEqual(helper.publishing_config(b'[publish]\ndisable-publishing=yes'),
                         b'[publish]\ndisable-publishing=no')

    def test_uxplay_actual_errors_and_nonfatal_helper_timeout(self):
        self.assertTrue(wrapper.discovery_failed('*** ERROR: dnssd_register_raop failed with error code -65537'))
        self.assertTrue(wrapper.discovery_failed('*** ERROR: dnssd_register_airplay failed'))
        self.assertTrue(wrapper.discovery_failed('    No DNS-SD Server found'))
        self.assertFalse(wrapper.discovery_failed('Initialized server socket(s)'))
        self.assertFalse(wrapper.discovery_failed('ERROR: gst_wayland failed'))
        with patch.object(wrapper.subprocess, 'run', side_effect=subprocess.TimeoutExpired('test', 1)) as run:
            wrapper.ensure_discovery()
            self.assertEqual(run.call_args.args[0], ['/usr/bin/sudo', '-n', wrapper.AIRPLAY_TUNE_BIN, 'discovery'])
