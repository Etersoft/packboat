#!/usr/bin/python3
"""board-decision.py add: a question never reuses the id of an answered one."""
from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = BIN
sys.path.insert(0, str(SCRIPTS))
import board_ledger  # noqa: E402

SHA = 'a' * 64


class AddTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='board-decision-')
        self.addCleanup(self.temp.cleanup)
        self.queue = Path(self.temp.name)
        self.board = self.queue / 'review-board.json'
        self.board.write_text(json.dumps({'tasks': [], 'decisions': []}))

    def add(self, *extra):
        result = subprocess.run([sys.executable, str(SCRIPTS / 'board-decision.py'), 'add', '--package', 'sample',
                                 '--title', 'Q', '--text', 'T', '--option', 'A', *extra, str(self.queue)],
                                capture_output=True, text=True, check=True)
        return result.stdout.strip()

    def decisions(self):
        return json.loads(self.board.read_text())['decisions']

    def test_answered_id_on_the_board_is_not_reused(self):
        self.assertEqual(self.add(), 'sample')
        board = json.loads(self.board.read_text())
        board['decisions'][0]['answer'] = 'A'
        self.board.write_text(json.dumps(board))
        self.assertEqual(self.add(), 'sample-2')
        self.assertEqual([d['id'] for d in self.decisions()], ['sample', 'sample-2'])

    def test_if_absent_does_not_keep_an_old_answer_to_another_question(self):
        self.assertEqual(self.add('--id', 'sample'), 'sample')
        board = json.loads(self.board.read_text())
        board['decisions'][0]['answer'] = 'A'
        self.board.write_text(json.dumps(board))
        self.assertEqual(self.add('--id', 'sample', '--if-absent', '--source-job', 'job-2'), 'sample-2')
        self.assertFalse(self.decisions()[1].get('answer'))

    def test_if_absent_keeps_the_answer_of_the_same_job(self):
        self.assertEqual(self.add('--id', 'sample', '--source-job', 'job-1'), 'sample')
        board = json.loads(self.board.read_text())
        board['decisions'][0]['answer'] = 'A'
        self.board.write_text(json.dumps(board))
        self.assertEqual(self.add('--id', 'sample', '--if-absent', '--source-job', 'job-1'), 'sample')
        self.assertEqual(len(self.decisions()), 1)

    def test_second_open_question_about_a_package_gets_its_own_id(self):
        self.assertEqual(self.add(), 'sample')
        result = subprocess.run([sys.executable, str(SCRIPTS / 'board-decision.py'), 'add', '--package', 'sample',
                                 '--title', 'Other', '--text', 'T', '--option', 'A', str(self.queue)],
                                capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout.strip(), 'sample-2')
        self.assertEqual([d['id'] for d in self.decisions()], ['sample', 'sample-2'])

    def test_unlinked_repeat_of_an_event_question_is_refused(self):
        self.assertEqual(self.add('--source-event', SHA), 'sample')
        result = subprocess.run([sys.executable, str(SCRIPTS / 'board-decision.py'), 'add', '--package', 'sample',
                                 '--title', 'Q again', '--text', 'T', '--option', 'A', str(self.queue)],
                                capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('--refresh-unanswered', result.stderr)
        self.assertEqual([d['id'] for d in self.decisions()], ['sample'])

    def test_id_whose_answer_the_ledger_took_is_not_reused(self):
        with board_ledger.ledger(self.queue) as tx:
            row = board_ledger.new_event(SHA, line=1, kind='ftbfs-fix')
            board_ledger.grant(row, 'sample')
            board_ledger.save_event(tx, row)
        self.assertEqual(self.add('--source-event', SHA), 'sample-2')


if __name__ == '__main__':
    unittest.main()
