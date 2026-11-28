#!/usr/bin/env python3
"""Offline checks: our TESTED task approved by someone else is committed through the Commit button's gates."""

from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import settings


spec = importlib.util.spec_from_file_location('approved_commit_board', BIN.joinpath('review-board.py'))
board = importlib.util.module_from_spec(spec)
spec.loader.exec_module(board)


def row(task=440285, state='TESTED', approved=('cas',), disapproved=(), attempt='1', branch='sisyphus'):
    return {'task': task, 'state': state, 'try': attempt, 'branch': branch, 'subtasks': '[test-only]', 'test_only': True,
            'items': [{'pkgname': 'sample', 'approved_by': list(approved), 'disapproved_by': list(disapproved)}]}


class ApprovedCommit(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=settings.tmp_dir())
        self.addCleanup(self.tmp.cleanup)
        self.instance = board.Board(Path(self.tmp.name))
        self.rows = []
        self.blockers = []
        self.commits = []
        self.branches = []
        for mock in (patch.object(self.instance, 'gita_ls', lambda force=False: (self.rows, None)),
                     patch.object(self.instance, 'review', lambda: []),
                     patch.object(self.instance, 'commit_blockers', lambda item, live, fresh=False: list(self.blockers)),
                     patch.object(self.instance, 'commit', self.commit),
                     patch.object(board.settings, 'flag', lambda key, default=False: default),
                     patch.object(board.settings, 'get_list', lambda key: self.branches)):
            mock.start()
            self.addCleanup(mock.stop)

    def commit(self, task, user=None, message=''):
        self.commits.append((task, user, message))
        return 200, {'rc': 0, 'output': ''}

    def test_approved_task_is_committed_once(self):
        self.rows = [row()]
        self.assertEqual(self.instance.approved_commits(), [440285])
        self.assertEqual(self.commits, [(440285, 'auto-approve:cas', '')])
        self.instance.approved_commits()
        self.assertEqual(len(self.commits), 1)

    def test_own_approval_disapproval_or_other_state_is_not_enough(self):
        self.rows = [row(1, approved=(board.USER,)), row(2, disapproved=('cas',)), row(3, state='EPERM'),
                     row(4, approved=())]
        self.assertEqual(self.instance.approved_commits(), [])
        self.assertEqual(self.commits, [])

    def test_blocked_task_waits_until_the_blockers_clear(self):
        self.rows = [row()]
        self.blockers = ['sample: нет docker-теста обновления в sisyphus']
        self.assertEqual(self.instance.approved_commits(), [])
        self.instance.approved_commits()
        self.assertEqual(self.commits, [])
        self.blockers = []
        self.assertEqual(self.instance.approved_commits(), [440285])

    def test_failed_commit_is_not_retried_for_the_same_try(self):
        self.rows = [row()]
        with patch.object(self.instance, 'commit', lambda *a, **k: self.commits.append(a) or (500, {'output': 'x'})):
            self.instance.approved_commits()
            self.instance.approved_commits()
        self.assertEqual(len(self.commits), 1)

    def test_only_sisyphus_test_only_tasks_by_default(self):
        self.rows = [row(1, branch='p11'), dict(row(2), test_only=False)]
        self.assertEqual(self.instance.approved_commits(), [])

    def test_branch_commit_carries_the_reason(self):
        self.branches = ['p11']
        self.rows = [row(branch='p11')]
        self.instance.approved_commits()
        self.assertEqual(self.commits[0][2], 'approved by cas')

    def test_switch_turns_it_off(self):
        self.rows = [row()]
        with patch.object(board.settings, 'flag', lambda key, default=False: False):
            self.assertEqual(self.instance.approved_commits(), [])


if __name__ == '__main__':
    unittest.main()
