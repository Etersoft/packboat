#!/usr/bin/env python3
"""Offline regression tests for mentee task loading and cache failures."""
from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import settings
import importlib.util
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import cache
import girar_tasks

spec = importlib.util.spec_from_file_location('review_board', BIN.joinpath('review-board.py'))
board = importlib.util.module_from_spec(spec)
spec.loader.exec_module(board)


class MenteesTest(unittest.TestCase):
    def setUp(self):
        self.board = board.Board(Path('/unused'))
        for name, value in (('mentees', ['a', 'b', 'c']), ('rdeps', {}), ('bugs', {}),
                            ('mentee_review', None), ('mentee_updates', [])):
            mock = patch.object(self.board, name, return_value=value)
            mock.start()
            self.addCleanup(mock.stop)

    def task(self, number, owner, state='TESTED'):
        return {'taskid': number, 'owner': owner, 'state': state, 'subtasks': {
            '20': {'pkgname': 'second', 'approved_by': ['lav']},
            '10': {'dir': '/people/test/packages/first.git', 'disapproved_by': ['test']}}}

    def test_parallel_sources_preserve_cards_and_errors(self):
        ready = threading.Barrier(3)

        def fetch(nick):
            ready.wait(timeout=2)  # sequential loading would fail here
            if nick == 'b':
                raise TimeoutError('source timed out')
            return [self.task(1 if nick == 'a' else 3, nick), self.task(2, nick, 'DONE')]

        with patch.object(board, 'full_tasks', side_effect=fetch):
            result = self.board.mentee_tasks()
        self.assertEqual(result['mentees'], ['a', 'b', 'c'])
        self.assertEqual([t['task'] for t in result['tasks']], [3, 1])
        self.assertEqual(result['errors'], ['b: source timed out'])
        sub = result['tasks'][0]['subtasks']
        self.assertEqual([s['id'] for s in sub], [10, 20])
        self.assertEqual(sub[1]['approved'], ['lav'])
        self.assertEqual(sub[0]['disapproved'], ['test'])
        self.assertEqual(result['tasks'][0]['packages'], ['first', 'second'])

    def test_overlapping_forced_requests_share_refresh(self):
        self.board.mentees.return_value = ['a']
        entered, release = threading.Event(), threading.Event()

        def fetch(nick):
            entered.set()
            self.assertTrue(release.wait(2))
            return [self.task(1, nick)]

        with patch.object(board, 'full_tasks', side_effect=fetch) as source, ThreadPoolExecutor(4) as pool:
            first = pool.submit(self.board.mentee_tasks, True)
            self.assertTrue(entered.wait(2))
            others = [pool.submit(self.board.mentee_tasks, True) for _ in range(3)]
            time.sleep(.05)
            release.set()
            results = [f.result(2) for f in [first, *others]]
            self.assertEqual(source.call_count, 1)
            self.assertTrue(all(r is results[0] for r in results))
            self.assertIs(self.board.mentee_tasks(), results[0])
            self.board.mentee_tasks(True)
            self.assertEqual(source.call_count, 2)

    def test_empty_mentees(self):
        self.board.mentees.return_value = []
        with patch.object(board, 'full_tasks') as source:
            result = self.board.mentee_tasks()
        source.assert_not_called()
        self.assertEqual(result['tasks'], [])
        self.assertEqual(result['errors'], [])

    def test_listing_cache_and_failure_backoff(self):
        with tempfile.TemporaryDirectory(dir=settings.tmp_dir()) as directory, patch.object(cache, 'ROOT', Path(directory)), \
                patch.object(girar_tasks, 'taskoteka', return_value=[]) as source:
            self.assertEqual(girar_tasks.full_tasks('a'), [])
            self.assertEqual(girar_tasks.full_tasks('a'), [])
            self.assertEqual(source.call_count, 1)
            # A stale list must not conceal an unavailable source or look like no tasks.
            with patch.dict(cache.TTL, {'taskoteka-tasks': 0}):
                source.side_effect = TimeoutError('unavailable')
                with self.assertRaisesRegex(cache.Unavailable, 'unavailable'):
                    girar_tasks.full_tasks('a')
            with self.assertRaisesRegex(cache.Unavailable, 'unavailable'):
                girar_tasks.full_tasks('b')
            with self.assertRaisesRegex(cache.Unavailable, 'retry later'):
                girar_tasks.full_tasks('b')
            self.assertEqual(source.call_count, 3)


if __name__ == '__main__':
    unittest.main()
