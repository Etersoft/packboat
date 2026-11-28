#!/usr/bin/env python3
"""Contract of the job ledger stores: every backend in board_ledger_store.BACKENDS passes the same tests.

A new backend is ready when it passes this file unchanged.
"""
from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import tempfile
import threading
import time
import unittest
from pathlib import Path

import settings
import board_ledger_store as ledger_store


class Contract:
    backend = None

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='ledger-store-', dir=settings.tmp_dir())
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)
        self.store = ledger_store.open_store(self.directory, self.backend)

    def fill(self):
        with self.store.transaction() as tx:
            tx.put_job({'id': 'a', 'state': 'queued', 'event': 'e1', 'packages': ['file']})
            tx.put_job({'id': 'b', 'state': 'running', 'event': 'e1'})
            tx.put_job({'id': 'c', 'state': 'queued', 'event': None, 'text': 'Пакет «file»'})
            tx.put_event({'sha': 'e1', 'state': 'open', 'budget': {'diagnostics': 0}})
            tx.set_meta('gate', {'paused': False, 'categories': []})

    def test_round_trip_and_filters(self):
        self.fill()
        with self.store.snapshot() as view:
            self.assertEqual(view.job('a')['packages'], ['file'])
            self.assertEqual(view.job('c')['text'], 'Пакет «file»')
            self.assertIsNone(view.job('missing'))
            self.assertEqual([j['id'] for j in view.jobs(state='queued')], ['a', 'c'])
            self.assertEqual([j['id'] for j in view.jobs(event='e1')], ['a', 'b'])
            self.assertEqual([j['id'] for j in view.jobs(state='queued', event='e1')], ['a'])
            self.assertEqual(view.event('e1')['budget'], {'diagnostics': 0})
            self.assertEqual([e['sha'] for e in view.events(state='open')], ['e1'])
            self.assertEqual(view.meta('gate'), {'paused': False, 'categories': []})
            self.assertEqual(view.meta('owner', 'dispatcher'), 'dispatcher')

    def test_reads_are_copies(self):
        self.fill()
        with self.store.transaction() as tx:
            tx.job('a')['state'] = 'running'
            tx.meta('gate')['paused'] = True
        with self.store.snapshot() as view:
            self.assertEqual(view.job('a')['state'], 'queued')
            self.assertFalse(view.meta('gate')['paused'])

    def test_update_keeps_first_insertion_order(self):
        self.fill()
        with self.store.transaction() as tx:
            tx.put_job(dict(tx.job('a'), state='done'))
            tx.put_job({'id': 'd', 'state': 'queued'})
        with self.store.snapshot() as view:
            self.assertEqual([j['id'] for j in view.jobs()], ['a', 'b', 'c', 'd'])
            self.assertEqual(view.job('a')['state'], 'done')

    def test_exception_rolls_back_everything(self):
        self.fill()
        with self.assertRaises(RuntimeError):
            with self.store.transaction() as tx:
                tx.put_job(dict(tx.job('a'), state='claimed'))
                tx.delete_job('b')
                tx.set_meta('gate', {'paused': True})
                raise RuntimeError('crash between two writes')
        with self.store.snapshot() as view:
            self.assertEqual(view.job('a')['state'], 'queued')
            self.assertIsNotNone(view.job('b'))
            self.assertFalse(view.meta('gate')['paused'])

    def test_delete(self):
        self.fill()
        with self.store.transaction() as tx:
            tx.delete_job('b')
            tx.delete_event('e1')
            tx.delete_job('missing')
        with self.store.snapshot() as view:
            self.assertEqual([j['id'] for j in view.jobs()], ['a', 'c'])
            self.assertEqual(view.events(), [])

    def test_snapshot_cannot_write(self):
        self.fill()
        with self.store.snapshot() as view:
            for write in (lambda: view.put_job({'id': 'x'}), lambda: view.set_meta('gate', {}),
                          lambda: view.delete_job('a')):
                with self.assertRaises(PermissionError):
                    write()

    def test_records_need_keys(self):
        with self.store.transaction() as tx:
            for row in ({'state': 'queued'}, {'id': ''}, {'id': 7}):
                with self.assertRaises(ValueError):
                    tx.put_job(row)

    def test_concurrent_writer_waits_for_commit(self):
        self.fill()
        inside = threading.Event()
        seen = []

        def first():
            with self.store.transaction() as tx:
                inside.set()
                time.sleep(0.4)
                tx.put_job(dict(tx.job('a'), state='claimed'))

        def second():
            inside.wait()
            with self.store.transaction() as tx:
                seen.append(tx.job('a')['state'])
                tx.put_job(dict(tx.job('a'), state='running'))
        threads = [threading.Thread(target=first), threading.Thread(target=second)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual(seen, ['claimed'])
        with self.store.snapshot() as view:
            self.assertEqual(view.job('a')['state'], 'running')

    def test_damaged_store_is_never_read_as_empty(self):
        self.fill()
        self.store.path.write_bytes(b'\x00garbage{' * 64)
        with self.assertRaises(ledger_store.LedgerCorrupt):
            with self.store.snapshot():
                pass
        with self.assertRaises(ledger_store.LedgerCorrupt):
            with self.store.transaction() as tx:
                tx.put_job({'id': 'x'})
        self.assertTrue(self.store.path.read_bytes().startswith(b'\x00garbage'))

    def test_export_moves_to_every_backend(self):
        self.fill()
        dump = list(self.store.export())
        for name in ledger_store.BACKENDS:
            with self.subTest(target=name):
                target = ledger_store.open_store(self.directory / name, name)
                with target.transaction() as tx:
                    tx.put_job({'id': 'stale'})
                self.assertEqual(target.load(dump), 5)
                self.assertEqual(list(target.export())[1:], dump[1:])
                with target.snapshot() as view:
                    self.assertIsNone(view.job('stale'))
                    self.assertEqual([j['id'] for j in view.jobs(state='queued')], ['a', 'c'])

    def test_export_format_is_checked(self):
        with self.assertRaises(ValueError):
            self.store.load(['{"format": "other", "version": 1}'])
        with self.assertRaises(ValueError):
            self.store.load([])


class JsonContract(Contract, unittest.TestCase):
    backend = 'json'

    def test_previous_version_is_kept(self):
        self.fill()
        with self.store.transaction() as tx:
            tx.delete_job('a')
        previous = self.store.path.with_name('jobs.json.prev')
        self.assertIn('"a"', previous.read_text())

    def test_unchanged_transaction_does_not_rewrite(self):
        self.fill()
        before = self.store.path.stat().st_mtime_ns
        time.sleep(0.01)
        with self.store.transaction() as tx:
            tx.jobs()
        self.assertEqual(self.store.path.stat().st_mtime_ns, before)


class SqliteContract(Contract, unittest.TestCase):
    backend = 'sqlite'

    def test_never_uses_wal(self):
        self.fill()
        db = self.store.connect()
        try:
            self.assertEqual(db.execute('PRAGMA journal_mode').fetchone()[0], 'delete')
        finally:
            db.close()


class Selection(unittest.TestCase):
    def test_unknown_backend_is_rejected(self):
        with self.assertRaises(ValueError):
            ledger_store.open_store('/nonexistent', 'nfs-magic')


if __name__ == '__main__':
    unittest.main()
