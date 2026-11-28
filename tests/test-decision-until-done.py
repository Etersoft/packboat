#!/usr/bin/env python3
"""Offline checks: a board question waiting for a girar task is answered by the board once the task is DONE
(perl-HTTP-Body waited for #440263 long after it was committed, lav 2026-11-12)."""

from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import settings

HERE = BIN
spec = importlib.util.spec_from_file_location('until_done_board', HERE / 'review-board.py')
board = importlib.util.module_from_spec(spec)
spec.loader.exec_module(board)


class UntilDone(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=settings.tmp_dir())
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)
        (self.directory / 'review-board.json').write_text(json.dumps({'tasks': [], 'decisions': []}))
        history = self.directory / 'history'
        history.mkdir()
        mock = patch.object(board, 'HISTORY', history)
        mock.start()
        self.addCleanup(mock.stop)
        self.instance = board.Board(self.directory)
        self.events = []
        events = patch.object(self.instance, 'event', lambda kind, task, **data: self.events.append((kind, data)) or {})
        events.start()
        self.addCleanup(events.stop)

    def add(self, *args):
        subprocess.run([sys.executable, str(HERE / 'board-decision.py'), 'add', *args, str(self.directory)],
                       check=True, capture_output=True, text=True)

    def decision(self, ident):
        board_json = json.loads((self.directory / 'review-board.json').read_text())
        return next(d for d in board_json['decisions'] if d['id'] == ident)

    def test_until_done_answers_only_when_done(self):
        self.add('--id', 'q', '--title', 'T', '--text', 'wait', '--option', 'Продолжить', '--option', 'Стоп',
                 '--until-done', '440263')
        self.assertEqual(self.instance.answer_done_waits(lambda task: 'TESTED'), [])
        self.assertNotIn('answer', self.decision('q'))
        self.assertEqual(self.instance.answer_done_waits(lambda task: 'DONE'), ['q'])
        item = self.decision('q')
        self.assertEqual((item['answer'], item['answered_by']), ('Продолжить', 'auto:task-done'))
        self.assertEqual(self.events[0][0], 'decision')
        self.assertEqual(self.instance.answer_done_waits(lambda task: 'DONE'), [])  # answered once

    def test_option_naming_the_commit_is_recognized(self):
        self.add('--id', 'http-body', '--title', 'T', '--text', 'wait for #440263',
                 '--option', 'Закоммитил #440263, продолжить перенос', '--option', 'Оставить ветки')
        seen = []
        self.assertEqual(self.instance.answer_done_waits(lambda task: seen.append(task) or 'DONE'), ['http-body'])
        self.assertEqual(seen, [440263])
        self.assertEqual(self.decision('http-body')['answer'], 'Закоммитил #440263, продолжить перенос')

    def test_question_without_a_task_is_left_alone(self):
        self.add('--id', 'plain', '--title', 'T', '--text', 'x', '--option', 'Да')
        self.assertEqual(self.instance.answer_done_waits(lambda task: 'DONE'), [])


if __name__ == '__main__':
    unittest.main()
