#!/usr/bin/env python3
"""Current task membership must not rewrite historical cards or trust partial data."""
from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import copy
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import MagicMock, patch

import girar_tasks

spec = importlib.util.spec_from_file_location('board', BIN.joinpath('review-board.py'))
board = importlib.util.module_from_spec(spec)
spec.loader.exec_module(board)


class CardPackagesTest(unittest.TestCase):
    def setUp(self):
        self.task = dict(id=434292, state='EPERM', repo='p11', try_=6,
                         subtasks={'20': dict(type='repo', pkgname='dotnet8', tag_name='8.0-alt1'),
                                   '40': dict(userid='lav')})
        self.task['try'] = self.task.pop('try_')
        self.full = copy.deepcopy(self.task)
        self.full['subtasks']['40'].update(type=None, pkgname=None, dir=None, srpm=None)
        self.card = dict(task=434292, packages=['dotnet10 10 -> 10-alt1 (p11)',
                                              'dotnet8 7 -> 8.0-alt1 (p11)'],
                         history=['dotnet10', 'dotnet8'])

    def row(self):
        return girar_tasks._row(self.task, self.full)

    def test_deleted_slots_preserve_history_and_descriptions(self):
        original = copy.deepcopy(self.card)
        row = self.row()
        self.assertTrue(row['packages_complete'])
        result = board.live_card_packages(self.card, row)
        self.assertEqual(result['packages'], [self.card['packages'][1]])
        self.assertEqual(result['history'], original['history'])
        self.assertEqual(self.card, original)

    def test_unavailable_or_unverified_keeps_all_packages(self):
        for row, error in [(None, None), (self.row(), 'offline'),
                           (girar_tasks._row(self.task), None),
                           ({'items': [{'pkgname': 'dotnet8'}]}, None)]:
            self.assertIs(board.live_card_packages(self.card, row, error), self.card)

    def test_explicit_live_version_preserves_old_version_and_branch(self):
        self.full['subtasks']['20'].update(version='8.1', release='alt2')
        result = board.live_card_packages(self.card, self.row())
        self.assertEqual(result['packages'], ['dotnet8 7 -> 8.1-alt2 (p11)'])
        self.full['subtasks']['20']['tag_name'] = 'different-build'
        self.assertIs(board.live_card_packages(self.card, self.row()), self.card)

    def test_incomplete_or_disagreeing_records_keep_all_packages(self):
        for subtask in [dict(type='repo'), dict(type='srpm', srpm='unknown.src.rpm'),
                        dict(type='future-kind', pkgname='unknown')]:
            with self.subTest(subtask=subtask):
                self.task['subtasks']['60'] = subtask
                self.full['subtasks']['60'] = subtask
                self.assertIs(board.live_card_packages(self.card, self.row()), self.card)
        del self.task['subtasks']['60']
        del self.full['subtasks']['60']
        del self.full['subtasks']['20']
        self.assertIs(board.live_card_packages(self.card, self.row()), self.card)

    def test_new_copy_delete_and_srpm_packages_are_kept(self):
        for number, kind in enumerate(('copy', 'delete', 'srpm'), 60):
            self.task['subtasks'][str(number)] = dict(type=kind, pkgname=kind)
        self.full = copy.deepcopy(self.task)
        self.assertEqual(board.card_packages(board.live_card_packages(self.card, self.row())),
                         ['dotnet8', 'copy', 'delete', 'srpm'])

    def test_state_projects_before_checks_in_review_and_committed(self):
        for test_only in (False, True):
            with self.subTest(test_only=test_only):
                self.task['test_only'] = test_only
                instance = MagicMock()
                instance.directory = Path('/nonexistent-board-fixture')
                instance.ls_at = 1
                instance.gita_ls.return_value = ([self.row()], None)
                instance.review.side_effect = lambda key='tasks': [self.card] if key == 'tasks' else []
                instance.group_running = None
                instance.card_checks = lambda *args: board.Board.card_checks(instance, *args)
                instance.archived_tasks.return_value = []
                instance.unsent_upstream.return_value = []
                instance.bugs.return_value = {}
                instance.docker_tests.side_effect = lambda item: {name: {} for name in board.card_packages(item)}
                with patch.object(board.stapel_data, 'findings', return_value=[]), \
                     patch.object(board.stapel_data, 'stands', return_value=[]), \
                     patch.object(board.stapel_data, 'screenshots', return_value=[]), \
                     patch.object(board, 'repo_ahead', return_value=[]):
                    state = board.Board.build_state(instance)  # state() only shares one build between requests
                result = state['review' if test_only else 'committed'][0]
                self.assertEqual(board.card_packages(result), ['dotnet8'])
                self.assertEqual(list(result['docker']), ['dotnet8'])
                self.assertEqual(result['history'], ['dotnet10', 'dotnet8'])
                self.assertEqual(len(self.card['packages']), 2)
                if test_only:  # lite: the card comes without its checks and cannot be committed until they load
                    with patch.object(board.stapel_data, 'findings', return_value=[]), \
                         patch.object(board.stapel_data, 'stands', return_value=[]), \
                         patch.object(board.stapel_data, 'screenshots', return_value=[]):
                        lite = board.Board.build_state(instance, lite=True)['review'][0]
                    self.assertTrue(lite['lazy'])
                    self.assertNotIn('docker', lite)
                    self.assertEqual(lite['commit_blockers'], ['карточка ещё загружается'])


if __name__ == '__main__':
    unittest.main()
