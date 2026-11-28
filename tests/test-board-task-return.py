#!/usr/bin/env python3
"""Offline task return endpoint and dispatcher contract regression checks."""
from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import settings
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import board_event_execution as execution

spec = importlib.util.spec_from_file_location('board', BIN.joinpath('review-board.py'))
board = importlib.util.module_from_spec(spec)
spec.loader.exec_module(board)


class TaskReturnTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=settings.tmp_dir())
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.board = board.Board.__new__(board.Board)
        self.board.directory = self.directory
        self.rows = [dict(task=42, state='FAILED', subtasks='sample.git=1-alt1', branch='sisyphus')]
        self.board.gita_ls = lambda force=False: (self.rows, None)
        self.board.note_history = lambda *args: None

    def post(self, **body):
        handler = board.Handler.__new__(board.Handler)
        handler.board, handler.user = self.board, 'lav'
        handler.path = '/api/task-return'
        raw = json.dumps(body).encode()
        handler.headers = {'Content-Length': str(len(raw))}
        handler.rfile = io.BytesIO(raw)
        handler.same_origin = handler.authenticate = lambda: True
        result = []
        handler.send = lambda *args: result.extend(args)
        handler.do_POST()
        return result

    def test_no_card_event_contract_and_duplicate(self):
        code, result = self.post(task=42)
        self.assertEqual(code, 200)
        event = result['event']
        self.assertEqual(event['package'], 'sample')
        self.assertEqual(self.board.review()[0]['history'], ['sample'])
        record = dict(event=event, line=1, sha256='a' * 64, job_id='return-sample')
        with patch.object(execution.settings, 'package_dir', return_value=self.directory):
            contract = execution.make_contract(self.directory, record)
        self.assertEqual(contract['packages'], ['sample'])
        self.assertEqual(self.post(task=42)[0], 409)
        self.assertEqual(len((self.directory / 'review-events.jsonl').read_text().splitlines()), 1)

    def test_states_and_missing(self):
        for state in ('BUILDING', 'PENDING', 'AWAITING', 'DONE', 'DELETED'):
            self.rows[0]['state'] = state
            self.assertEqual(self.post(task=42)[0], 409, state)
        self.assertEqual(self.post(task=99)[0], 404)
        self.assertEqual(self.post(task='bad')[0], 400)
        self.assertFalse((self.directory / 'review-events.jsonl').exists())

    def test_hidden_multiple_packages_explicit_scope(self):
        (self.directory / 'review-board.json').write_text(json.dumps({'hidden': [42]}))
        self.rows[0]['subtasks'] += ' dependency.git=2-alt1'
        self.assertEqual(self.post(task=42)[0], 400)
        self.assertEqual(self.post(task=42, package='unrelated')[0], 400)
        code, result = self.post(task=42, package='dependency')
        self.assertEqual(code, 200)
        self.assertEqual(result['event']['package'], 'dependency')
        self.assertEqual(self.board.review('hidden'), [])

    def test_held_card_can_be_returned_after_its_hold_request(self):
        (self.directory / 'review-board.json').write_text(json.dumps({'hidden': [42]}))
        (self.directory / 'review-events.jsonl').write_text(json.dumps(
            {'at': '2026-10-12T13:10:50+00:00', 'kind': 'rework', 'task': 42, 'text': 'Откладываем', 'user': 'u'}) + '\n')
        self.assertEqual(self.board.task_return_options(self.rows[0])['reason'], '')

    def test_reserved_packages_and_uncertain_listing(self):
        from ledger_fixture import seed
        for reservation in ({'agents': [{'id': 'running', 'packages': ['sample']}]},
                            {'queue': [{'id': 'waiting', 'packages': ['sample']}]}):
            seed(self.directory, **reservation)
            self.assertEqual(self.post(task=42)[0], 409)
            (self.directory / 'jobs.json').unlink()
        self.board.gita_ls = lambda force=False: (self.rows, 'offline')
        self.assertEqual(self.post(task=42)[0], 503)

    def test_failed_receipt_allows_explicit_retry(self):
        code, result = self.post(task=42)
        self.assertEqual(code, 200)
        import board_ledger
        with board_ledger.ledger(self.directory) as tx:  # the executor stopped on the previous request
            board_ledger.save_event(tx, board_ledger.new_event('a' * 64, line=1, event=result['event'], state='repair'))
        code, retry = self.post(task=42)
        self.assertEqual(code, 200)
        self.assertNotEqual(retry['event']['at'], result['event']['at'])
        self.assertEqual(self.post(task=42)[0], 409)

    def test_ui_both_tables_and_feedback(self):
        self.assertEqual(board.TASKS_PAGE.count('${taskReturnButton(t.task,s)}'), 2)
        self.assertIn('Вернуть в работу</button>', board.TASKS_PAGE)
        self.assertIn("fetch('/api/task-return'", board.TASKS_PAGE)
        self.assertIn('o.packages.length>1', board.TASKS_PAGE)
        self.assertIn("r.ok?j.message:'Ошибка: '+j.error", board.TASKS_PAGE)


if __name__ == '__main__':
    unittest.main()
