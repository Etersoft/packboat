#!/usr/bin/env python3
"""Offline checks: another maintainer's open task with a package of ours blocks sending and Commit
(lav 2026-11-12: python3-module-playwright of kuzmaav #435628 overtaken by our crawl4ai #439981)."""

from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import package_busy
import settings

HERE = BIN
spec = importlib.util.spec_from_file_location('foreign_guard_board', HERE / 'review-board.py')
board = importlib.util.module_from_spec(spec)
spec.loader.exec_module(board)

FOREIGN = {'task': 435628, 'state': 'TESTED', 'repo': 'sisyphus', 'owner': 'kuzmaav', 'try': 3, 'test_only': True,
           'subtasks': 5, 'kinds': ['build'], 'message': '', 'time': '2026-11-09 14:20'}
OURS = dict(FOREIGN, task=439981, owner='lav')


class ForeignTasks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=settings.tmp_dir())
        self.addCleanup(self.tmp.cleanup)
        self.tasks = [FOREIGN, OURS]
        self.allowed = Path(self.tmp.name) / 'foreign-allowed.json'
        for mock in (patch.object(package_busy, 'open_tasks', lambda branch='sisyphus': {'python3-module-playwright': list(self.tasks)}),
                     patch.object(package_busy, 'allowed_path', lambda: self.allowed),
                     patch.object(package_busy.settings, 'gitery_user', lambda: 'lav'),
                     patch.object(package_busy, 'datetime', type('D', (), {
                         'now': staticmethod(lambda: __import__('datetime').datetime(2026, 11, 12)),
                     }))):
            mock.start()
            self.addCleanup(mock.stop)

    def test_foreign_open_task_is_reported_ours_is_not(self):
        reasons = package_busy.foreign(['python3-module-playwright'])['python3-module-playwright']
        self.assertEqual(len(reasons), 1)
        self.assertIn('#435628 kuzmaav', reasons[0])

    def test_abandoned_task_does_not_block_but_is_shown(self):
        # span-lite in sheriffkorov's EPERM #365333, last built 2025-08-10: «свободен» without a word
        # about it looked like a guard failure to the kvrocks worker (2026-12-20)
        self.tasks = [dict(FOREIGN, task=365333, owner='sheriffkorov', state='EPERM', time='2025-08-10T04:56:41')]
        self.assertEqual(package_busy.foreign(['python3-module-playwright']), {})
        stale = package_busy.abandoned(['python3-module-playwright'])['python3-module-playwright']
        self.assertEqual(len(stale), 1)
        self.assertIn('#365333 sheriffkorov EPERM', stale[0])
        self.tasks = [FOREIGN, OURS]
        self.assertEqual(package_busy.abandoned(['python3-module-playwright']), {})

    def test_allow_lifts_only_that_task(self):
        package_busy.allow('python3-module-playwright', 435628, 'lav: build ours')
        self.assertEqual(package_busy.foreign(['python3-module-playwright']), {})
        self.assertEqual(json.loads(self.allowed.read_text())['python3-module-playwright']['435628']['reason'],
                         'lav: build ours')
        self.tasks = [FOREIGN, dict(FOREIGN, task=440509)]
        self.assertIn('#440509', package_busy.foreign(['python3-module-playwright'])['python3-module-playwright'][0])

    def test_board_blocks_commit_and_rechecks_on_press(self):
        instance = board.Board(Path(self.tmp.name))
        live = {'task': 439981, 'state': 'TESTED', 'branch': 'sisyphus',
                'subtasks': '/people/lav/packages/python3-module-playwright.git=1.63.0-alt1.1'}
        blockers = instance.foreign_task_blockers({'task': 439981}, live)
        self.assertEqual(len(blockers), 1)
        self.assertIn('python3-module-playwright: чужая задача #435628', blockers[0])
        package_busy.allow('python3-module-playwright', 435628, 'lav: build ours')
        self.assertTrue(instance.foreign_task_blockers({'task': 439981}, live))  # the page keeps its memo
        self.assertEqual(instance.foreign_task_blockers({'task': 439981}, live, fresh=True), [])  # the press asks again


if __name__ == '__main__':
    unittest.main()
