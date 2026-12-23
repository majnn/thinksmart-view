"""Offline listener tests. Never connect to real SSH or issue a real restart."""

from __future__ import annotations

import json
import socket
import tempfile
import unittest
from contextlib import ExitStack
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from unittest.mock import Mock, patch

SCRIPT = Path(__file__).resolve().parents[1] / 'system/sbin/thinksmart-ssh-guard'
if not SCRIPT.exists():
    SCRIPT = Path('/usr/local/sbin/thinksmart-ssh-guard')
loader = SourceFileLoader('thinksmart_ssh_guard', str(SCRIPT))
g = module_from_spec(spec_from_loader(loader.name, loader))
loader.exec_module(g)


class Probe(unittest.TestCase):
    def test_real_socket_greeting(self):
        client, server = socket.socketpair()
        with server, patch.object(g.socket, 'create_connection', return_value=client) as connect:
            server.sendall(b'SSH-2.0-test\r\n')
            self.assertEqual(g.probe(), 'ok')
            connect.assert_called_once_with(('127.0.0.1', 22), timeout=3)

    def test_cap(self):
        with patch.object(g.socket, 'create_connection') as conn:
            conn.return_value.__enter__.return_value.recv.return_value = b'x' * 255
            self.assertEqual(g.probe(), 'partial')

    def test_eof(self):
        client, server = socket.socketpair()
        server.close()
        with patch.object(g.socket, 'create_connection', return_value=client):
            self.assertEqual(g.probe(), 'closed')

    def test_timeout_types(self):
        with patch.object(g.socket, 'create_connection') as conn:
            recv = conn.return_value.__enter__.return_value.recv
            for seq, result in [
                ([TimeoutError()], 'silent'),
                ([b'S', TimeoutError()], 'partial'),
                ([b'anything\r\n'], 'other'),
                ([ConnectionResetError()], 'network_error'),
                ([b'SSH-', b'2.0-', b'test\r\n'], 'ok'),
            ]:
                recv.side_effect = seq
                self.assertEqual(g.probe(), result)
            conn.side_effect = TimeoutError()
            self.assertEqual(g.probe(), 'network_error')
            conn.side_effect = ConnectionRefusedError()
            self.assertEqual(g.probe(), 'refused')


class Listener(unittest.TestCase):
    def test_standard_socket(self):
        with patch.object(g, 'command') as show:
            for bind in ['0.0.0.0:22', '127.0.0.1:22', '0.0.0.0:2222', '192.0.2.1:22']:
                show.return_value = (
                    f'ActiveState=active\nAccept=no\nListen={bind} (Stream)\nListen=[::]:22 (Stream)'
                )
                self.assertEqual(g.standard_socket(), bind in ('0.0.0.0:22', '127.0.0.1:22'))
            for status in ['ActiveState=inactive\nAccept=no', 'ActiveState=active\nAccept=yes']:
                show.return_value = status + '\nListen=0.0.0.0:22 (Stream)'
                self.assertFalse(g.standard_socket())

    def test_identity(self):
        props = dict(
            ActiveState='active',
            SubState='running',
            UnitFileState='enabled',
            KillMode='process',
            Job='',
            MainPID='810',
            ExecMainStartTimestampMonotonic='10000000',
        )
        with (
            patch.object(g, 'properties') as query,
            patch.object(g.time, 'monotonic', return_value=900),
            patch.object(g.os, 'readlink', return_value=g.SSHD) as target,
        ):
            query.return_value = props
            self.assertEqual(g.listener(), (810, 10000000))
            for k, v in [
                ('ActiveState', 'inactive'),
                ('SubState', 'starting'),
                ('MainPID', '0'),
                ('Job', '123'),
                ('KillMode', 'control-group'),
                ('UnitFileState', 'disabled'),
                ('ExecMainStartTimestampMonotonic', '800000000'),
            ]:
                query.return_value = {**props, k: v}
                self.assertIsNone(g.listener())
            query.return_value = props
            target.return_value = '/usr/sbin/other'
            self.assertIsNone(g.listener())


class Recovery(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.store = root
        for name, obj in [
            ('RUNTIME', root),
            ('STATE', root),
            ('probe', Mock()),
            ('listener', Mock(return_value=(80, 100))),
            ('standard_socket', Mock(return_value=True)),
            ('command', Mock(return_value='running')),
            ('snapshot', Mock(return_value={'MemAvailable': 500000, 'state': 'S', 'load1': 0})),
        ]:
            stack.enter_context(patch.object(g, name, obj))
        stack.enter_context(patch.object(g.time, 'sleep'))
        stack.enter_context(patch.object(g.time, 'monotonic', return_value=10000))
        stack.enter_context(patch('builtins.print'))
        exists = Path.exists

        def present(path):
            if str(path) in ('/etc/ssh/sshd_not_to_be_run', '/run/systemd/shutdown/scheduled'):
                return False
            return exists(path)

        stack.enter_context(patch.object(Path, 'exists', present))

    def test_ok(self):
        g.probe.return_value = 'ok'
        g.check()
        g.command.assert_not_called()
        self.assertFalse((self.store / 'events.json').exists())
        self.assertEqual(self.last(), 'healthy')

    def last(self):
        return json.loads((self.store / 'last.json').read_text())['event']

    def attempts(self):
        return [c.args for c in g.command.call_args_list if 'try-restart' in c.args]

    def test_restores_only_ssh(self):
        g.probe.side_effect = ['silent'] * 4 + ['ok']
        g.check()
        self.assertEqual(
            self.attempts(), [('/usr/bin/systemctl', '--job-mode=fail', 'try-restart', 'ssh.service')]
        )
        self.assertEqual(self.last(), 'restored')
        self.assertEqual([c.args for c in g.command.call_args_list][1], ('/usr/sbin/sshd', '-t'))
        self.assertEqual(sum(c.args[0] for c in g.time.sleep.call_args_list), 40)
        g.probe.side_effect = ['silent']
        g.check()
        self.assertEqual(self.last(), 'rate_limited')
        self.assertEqual(len(self.attempts()), 1)

    def test_no_loop_on_failed_recovery(self):
        g.probe.return_value = 'refused'
        g.check()
        self.assertEqual(self.last(), 'still_unhealthy')
        self.assertEqual(len(self.attempts()), 1)

    def test_no_restart_on_transient_or_mixed(self):
        for seq in [
            ['silent', 'ok'],
            ['silent'] * 2 + ['ok'],
            ['silent'] * 3 + ['ok'],
            ['refused', 'silent'],
            ['closed'],
            ['network_error'],
            ['partial'],
            ['other'],
        ]:
            g.probe.side_effect = seq
            g.check()
            self.assertFalse(self.attempts())

    def test_service_changed(self):
        g.probe.return_value = 'silent'
        g.listener.side_effect = [(80, 100), (81, 200)]
        g.check()
        g.command.assert_not_called()

    def test_disabled(self):
        g.listener.return_value = None
        g.check()
        g.probe.assert_not_called()
        g.command.assert_not_called()

    def test_config_failure(self):
        g.probe.return_value = 'silent'
        g.command.side_effect = ['running', RuntimeError()]
        g.check()
        self.assertFalse(self.attempts())
        self.assertEqual(self.last(), 'invalid_config')

    def test_busy(self):
        g.probe.return_value = 'silent'
        for values in [dict(load1=2000), dict(MemAvailable=100), dict(state='D')]:
            g.snapshot.return_value = dict({'MemAvailable': 100000, 'state': 'S', 'load1': 0}, **values)
            g.check()
            self.assertFalse(self.attempts())
            self.assertEqual(self.last(), 'deferred')

    def test_wrong_socket(self):
        g.probe.return_value = 'silent'
        g.standard_socket.return_value = False
        g.check()
        self.assertFalse(self.attempts())

    def test_socket_changed(self):
        g.probe.return_value = 'silent'
        g.standard_socket.side_effect = [True, False]
        g.check()
        self.assertFalse(self.attempts())
        self.assertEqual(self.last(), 'deferred')

    def test_service_changes_after_config_check(self):
        g.probe.return_value = 'silent'
        g.listener.side_effect = [(80, 100)] * 3 + [(80, 500)]
        g.check()
        self.assertFalse(self.attempts())
        self.assertEqual(self.last(), 'cancelled')

    def test_limit(self):
        self.assertFalse(g.allowed([5000, 8000], 10000))
        self.assertFalse(g.allowed([9000], 10000))
        self.assertTrue(g.allowed([8000], 10000))
        g.probe.return_value = 'silent'
        (self.store / 'budget.json').write_text('[1000,5000]')
        g.check()
        self.assertFalse(self.attempts())

    def test_event_retention(self):
        for i in range(60):
            g.record('observed', 'refused')
        self.assertEqual(len(json.loads((self.store / 'events.json').read_text())), 48)


if __name__ == '__main__':
    unittest.main()
