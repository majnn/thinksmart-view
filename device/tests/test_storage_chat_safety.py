"""Offline storage-maint CLI checks: synthetic temporary files only."""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / 'system/sbin/thinksmart-storage-maint'


class StorageChatSafetyTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.backups = self.root / 'backups'
        self.backups.mkdir()
        self.db = self.root / 'data/chat.db'
        self.db.parent.mkdir()
        self.wal = self.db.with_name('chat.db-wal')
        self.env = {k: v for k, v in os.environ.items() if not k.startswith('TS_')}
        self.env.update(TS_SYNC_TMP_DIR=str(self.root / 'tmp'), TS_BACKUPS_DIR=str(self.backups),
                        TS_JOURNAL_DIR=str(self.root / 'journal'), TS_SKIP_JOURNALCTL='1',
                        TS_HUB_CHAT_DB=str(self.db))

    def invoke(self, command):
        proc = subprocess.run([sys.executable, '-B', str(SCRIPT), command], env=self.env,
                              capture_output=True, text=True, check=True, timeout=12)
        out = json.loads(proc.stdout)
        status = out.get('status', out)
        self.assertTrue(out['ok'])
        stats = json.loads((self.backups / '.thinksmart-sync-stats.json').read_text())
        self.assertEqual(status['chat_db'], stats['chat_db'])
        if command == 'prune':
            self.assertFalse(out['trimmed_chat_db'])
            self.assertFalse(out['optimized_chat_db'])
            self.assertEqual(bool(status['chat_db']['warning']), 'chat_db=' in proc.stderr)
        return status['chat_db'], out

    def test_missing_db_does_not_create_database(self):
        for cmd in ('status', 'prune'):
            info, _ = self.invoke(cmd)
            self.assertEqual(info['total_bytes'], 0)
            self.assertEqual(info['warning_bytes'], 24 * 1024 * 1024)
            self.assertEqual(info['warning'], '')
            self.assertEqual(list(self.db.parent.iterdir()), [])

    def test_under_limit_and_unrelated_backup_retention(self):
        self.db.write_bytes(b'placeholder')
        for day in range(1, 5):
            (self.backups / f'thinksmart-sync-2026010{day}').mkdir()
        info, out = self.invoke('prune')
        self.assertEqual(out['removed_backups'], 1)
        self.assertEqual(info['total_bytes'], len(b'placeholder'))
        self.assertFalse(info['warning'])
        self.assertEqual(self.db.read_bytes(), b'placeholder')

    def test_over_limit_keeps_every_model_and_live_wal_byte_for_byte(self):
        self.env.update(TS_HUB_CHAT_DB_MAX_BYTES='65536', TS_HUB_CHAT_KEEP_ROWS='100')
        conn = sqlite3.connect(self.db)
        self.addCleanup(conn.close)
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('PRAGMA wal_autocheckpoint=0')
        conn.execute('CREATE TABLE messages(id INTEGER PRIMARY KEY, model TEXT, payload BLOB)')
        conn.executemany('INSERT INTO messages(model,payload) VALUES(?, zeroblob(128))',
                         [(model,) for model, n in [('A', 20), ('B', 1000), ('C', 1000), ('D', 1000)]
                          for _ in range(n)])
        conn.commit()
        db, wal = self.db.read_bytes(), self.wal.read_bytes()
        self.assertLess(len(db), 65536)
        self.assertGreater(len(wal), 65536)
        for cmd in ('status', 'prune'):
            info, out = self.invoke(cmd)
            self.assertEqual(info['warning'], 'over_limit')
            self.assertEqual(info['db_bytes'], len(db))
            self.assertEqual(info['wal_bytes'], len(wal))
            self.assertEqual(info['total_bytes'], len(db) + len(wal))
            self.assertEqual(out.get('freed_bytes', 0), 0)
            self.assertEqual(self.db.read_bytes(), db)
            self.assertEqual(self.wal.read_bytes(), wal)
        self.assertEqual(dict(conn.execute('SELECT model, count(*) FROM messages GROUP BY model')),
                         {'A': 20, 'B': 1000, 'C': 1000, 'D': 1000})

    def test_default_limit_is_advisory_even_for_main_db_alone(self):
        limit = 24 * 1024 * 1024
        with self.db.open('wb') as stream:
            stream.truncate(limit)
        info, _ = self.invoke('status')
        self.assertEqual(info['warning'], '')
        with self.db.open('ab') as stream:
            stream.write(b'x')
        info, _ = self.invoke('prune')
        self.assertEqual(info['warning'], 'over_limit')
        self.assertEqual(self.db.stat().st_size, limit + 1)

    def test_no_follow_db_wal_or_parent_links(self):
        target = self.root / 'target'
        target.write_bytes(b'synthetic link target')
        for path in (self.db, self.wal):
            with self.subTest(link=path.name):
                path.symlink_to(target)
                info, _ = self.invoke('prune')
                self.assertEqual(info['total_bytes'], 0)
                self.assertEqual(info['warning'], 'unavailable')
                self.assertTrue(path.is_symlink())
                path.unlink()
        self.db.parent.rmdir()
        self.db.parent.symlink_to(self.root, target_is_directory=True)
        self.env['TS_HUB_CHAT_DB'] = str(self.db.parent / 'target')
        info, _ = self.invoke('status')
        self.assertEqual(info['total_bytes'], 0)
        self.assertEqual(info['warning'], 'unavailable')
        self.assertEqual(target.read_bytes(), b'synthetic link target')


if __name__ == '__main__':
    unittest.main()
