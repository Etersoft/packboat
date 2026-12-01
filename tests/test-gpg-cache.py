#!/usr/bin/env python3
"""The signing cache check and the line of the main page about works waiting for `rpmbs -G` (bin/gpg_cache.py)."""
from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import board_ledger
import gpg_cache
import settings

SIGNING = gpg_cache.MARKER + ' {"dir": "/pkg/sample", "task": 123, "command": "rpmbs -B -a 123 -F"}'


class GpgCacheTest(unittest.TestCase):
    def setUp(self):
        root = settings.tmp_dir()
        root.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=root, prefix='gpg-cache-')
        self.addCleanup(self.temp.cleanup)
        self.queue = Path(self.temp.name)
        (self.queue / 'evidence').mkdir()
        self.board()
        checks = patch.object(gpg_cache, 'enabled', return_value=True)
        checks.start()
        self.addCleanup(checks.stop)

    def board(self, pending=()):
        (self.queue / 'review-board.json').write_text(json.dumps({'tasks': [], 'decisions': [], 'pending': list(pending)}))

    def wait(self, package='sample', line=1):
        with board_ledger.ledger(self.queue) as tx:
            row = board_ledger.new_event(f'{line:064d}', line=line, event={'kind': 'rework', 'package': package, 'task': 123})
            row['gpg'] = dict(gpg_cache.parse(SIGNING), job='event-exec-1')
            board_ledger.save_event(tx, board_ledger.move(row, gpg_cache.STATE))

    def checked(self, cached, age=0):
        (self.queue / gpg_cache.PATH).write_text(json.dumps({'cached': cached, 'ts': time.time() - age,
                                                              'checked': '2026-12-02T10:00:00Z'}))

    def test_parse(self):
        self.assertEqual(gpg_cache.parse(SIGNING), {'dir': '/pkg/sample', 'task': '123', 'command': 'rpmbs -B -a 123 -F'})
        self.assertEqual(gpg_cache.parse(gpg_cache.MARKER + ' not json'), {'raw': 'not json'})
        self.assertIsNone(gpg_cache.parse('SESSION_ACTION: send it'))
        self.assertIsNone(gpg_cache.parse(None))

    def test_refresh_checks_at_most_once_a_minute(self):
        with patch.object(gpg_cache, 'probe', return_value=(False, 'gpg: signing failed: No pinentry')) as probe:
            self.assertIs(gpg_cache.refresh(self.queue)['cached'], False)
            self.assertIs(gpg_cache.refresh(self.queue)['cached'], False)
            self.assertEqual(probe.call_count, 1)
        state = gpg_cache.status(self.queue)
        self.assertEqual((state['cached'], state['error']), (False, 'gpg: signing failed: No pinentry'))
        with patch.object(gpg_cache, 'probe', return_value=(True, '')) as probe:
            self.assertIs(gpg_cache.refresh(self.queue, max_age=0)['cached'], True)
            probe.assert_called_once()

    def test_disabled_check_runs_nothing(self):
        with patch.object(gpg_cache, 'enabled', return_value=False), patch.object(gpg_cache, 'probe') as probe:
            self.assertEqual(gpg_cache.refresh(self.queue), {'cached': None, 'disabled': True})
            probe.assert_not_called()

    def test_probe_runs_gpg2_with_the_key(self):
        done = type('Done', (), {'returncode': 2, 'stderr': 'gpg: signing failed: No pinentry\n'})()
        with patch.object(gpg_cache.subprocess, 'run', return_value=done) as run:
            self.assertEqual(gpg_cache.probe('Name <n@example.org>'), (False, 'gpg: signing failed: No pinentry'))
        self.assertEqual(run.call_args.args[0], ['gpg2', '--batch', '--pinentry-mode', 'error', '-u',
                                                 'Name <n@example.org>', '--clearsign'])
        with patch.object(gpg_cache.subprocess, 'run', side_effect=FileNotFoundError):
            self.assertEqual(gpg_cache.probe('x')[0], None)

    def test_banner_only_while_works_wait_and_not_cached(self):
        self.checked(False)
        self.assertFalse(gpg_cache.banner(self.queue)['show'])  # nobody waits
        self.wait()
        banner = gpg_cache.banner(self.queue)
        self.assertTrue(banner['show'])
        self.assertEqual(banner['text'], 'Подпись не закеширована — ждёт 1 работа: sample (#123); выполни `! rpmbs -G`')
        self.assertEqual(banner['waiting'][0]['command'], 'rpmbs -B -a 123 -F')
        self.checked(True)
        self.assertFalse(gpg_cache.banner(self.queue)['show'])

    def test_banner_counts_old_pending_entries_and_distrusts_an_old_check(self):
        self.wait()
        self.wait('other', line=2)
        self.board([{'packages': ['aws-lc 1.71.0 -> 5.11.0'], 'waiting': 'rpmbs -G'}, {'packages': ['x'], 'waiting': 'ACL'}])
        self.checked(True, age=3600)  # the dispatcher stopped checking an hour ago
        banner = gpg_cache.banner(self.queue)
        self.assertTrue(banner['show'])
        self.assertIn('ждут 3 работы: sample (#123), other (#123), aws-lc 1.71.0 -> 5.11.0;', banner['text'])
        self.assertIn('кеш не проверен', banner['text'])


if __name__ == '__main__':
    unittest.main()
