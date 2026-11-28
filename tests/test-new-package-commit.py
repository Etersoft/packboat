#!/usr/bin/env python3
"""Offline checks: a new package needs only a clean docker run for Commit, whatever form its card line has
(mermaid-rs-renderer #440747, matrix-nio #440448: «NAME -> VER» cards were refused for a missing upgrade run)."""

from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import settings


spec = importlib.util.spec_from_file_location('new_package_commit_board', BIN.joinpath('review-board.py'))
board = importlib.util.module_from_spec(spec)
spec.loader.exec_module(board)

LIVE = {'task': 440747, 'state': 'TESTED', 'branch': 'sisyphus'}
CLEAN_ONLY = {'result': 'passed', 'branch': 'sisyphus', 'runs': [{'mode': 'clean', 'result': 'passed'}]}


class NewPackageCommit(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=settings.tmp_dir())
        self.addCleanup(self.tmp.cleanup)
        self.instance = board.Board(Path(self.tmp.name))

    def blockers(self, line, record=CLEAN_ONLY):
        item = {'task': 440747, 'packages': [line]}
        name = line.split()[0]
        with patch.object(self.instance, 'docker_tests', lambda item: {name: record}):
            return self.instance.branch_test_blockers(item, LIVE)

    def test_new_package_forms_need_only_a_clean_run(self):
        for line in ('mmdr -> 0.3.1-alt1', 'mmdr new -> 0.3.1-alt1', 'mmdr (new) -> 0.3.1-alt1',
                     'mmdr - -> 0.3.1-alt1', 'mmdr 0.3.1-alt1 (new package)', 'mmdr new 0.3.1-alt1'):
            with self.subTest(line=line):
                self.assertEqual(self.blockers(line), [])

    def test_update_still_needs_an_upgrade_run(self):
        self.assertTrue(self.blockers('mmdr 0.3.0-alt1 -> 0.3.1-alt1'))

    def test_new_package_still_needs_a_clean_run(self):
        record = {'result': 'passed', 'branch': 'sisyphus', 'runs': [{'mode': 'upgrade', 'result': 'skipped'}]}
        self.assertTrue(self.blockers('mmdr -> 0.3.1-alt1', record))


if __name__ == '__main__':
    unittest.main()
