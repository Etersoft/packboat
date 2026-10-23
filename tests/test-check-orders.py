#!/usr/bin/env python3
"""Offline checks for investigation scope, order admission and reclassification."""
import settings
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import board_event_execution as execution
from board_event_resolution import reconcile

board = execution.module('check_order_board', 'review-board.py')
record_cli = execution.module('check_order_record', 'board-record.py')


class CheckOrders(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=settings.tmp_dir())
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.orders = self.root / 'orders.json'
        self.events = self.root / 'review-events.jsonl'
        self.orders.write_text('[]\n')
        self.events.write_text('')
        (self.root / 'review-board.json').write_text('{"tasks": []}\n')
        self.instance = board.Board(self.root)
        self.instance.ORDERS = self.orders
        for target, name, value in ((board, 'HISTORY', self.root),
                                    (execution.settings, 'orders_file', lambda: self.orders),
                                    (execution.settings, 'history_dir', lambda: self.root),
                                    (execution.settings, 'package_dir', lambda name: None)):
            mock = patch.object(target, name, value)
            mock.start()
            self.addCleanup(mock.stop)

    def add(self, kind='check-order', text='Does this require libsigsegv?'):
        with patch.object(board.package_busy, 'busy', return_value={}), patch.object(self.instance, 'gita_ls', return_value=([], None)):
            return self.instance.add_order('sample', text, 'operator', 'api', kind=kind)

    def contract(self, event):
        return execution.make_contract(self.root, dict(event=event, sha256='a'*64, line=1, job_id='test-check'))

    def test_investigation_without_checkout_has_no_build_authority(self):
        with patch.object(board.package_busy, 'busy', side_effect=AssertionError('build gate')):
            code, order = self.instance.add_order('sample', 'Question', 'operator', 'api', kind='check-order')
        self.assertEqual(code, 200)
        event = json.loads(self.events.read_text())
        spec = self.contract(event)
        self.assertEqual(order['status'], 'requested')
        self.assertEqual(spec['authorized_actions'], [])
        self.assertEqual(Path(spec['role_file']).name, 'check.md')
        self.assertEqual(spec['cwd'], str(execution.REPO))
        self.assertEqual(self.instance.order_to_plan(order['id'], 'operator')[0], 409)

    def test_invalid_kind_or_empty_question_cannot_create_work(self):
        self.assertEqual(self.add(kind='publish')[0], 400)
        self.assertEqual(self.add(text=' ')[0], 400)
        self.assertEqual(self.events.read_text(), '')

    def test_default_order_remains_build(self):
        code, order = self.add(kind='build-order', text='')
        self.assertEqual(code, 200)
        self.assertEqual(order['kind'], 'build-order')
        self.assertEqual(json.loads(self.events.read_text())['kind'], 'build-order')

    def test_reclassification_is_idempotent_and_rejects_old_build_event(self):
        _, order = self.add(kind='build-order')
        old = json.loads(self.events.read_text())
        args = ['board-record.py', '--queue', str(self.root), 'order-check', str(order['id']), '--note', 'Research only']
        with patch('sys.argv', args):
            record_cli.main()
            record_cli.main()
        events = [json.loads(x) for x in self.events.read_text().splitlines()]
        self.assertEqual(len(events), 2)
        with self.assertRaisesRegex(ValueError, 'superseded'):
            self.contract(old)
        self.assertEqual(self.contract(events[-1])['authorized_actions'], [])
        saved = {'a': dict(status='blocked', event=old, line=1, job_id='old')}
        read = lambda root, path, default: json.loads(path.read_text()) if path.exists() else default
        reconcile(self.root, saved, read, lambda *a: None, lambda: 'now', self.orders)
        self.assertEqual(saved['a']['status'], 'done')
        self.assertIn('superseded', saved['a']['reason'])

    def test_active_reservation_prevents_reclassification(self):
        _, order = self.add(kind='build-order')
        (self.root / 'agent-queue.json').write_text(json.dumps([{'id': 'active', 'packages': ['sample']}]))
        with patch('sys.argv', ['board-record.py', '--queue', str(self.root), 'order-check', str(order['id']), '--note', 'Research']), self.assertRaises(SystemExit):
            record_cli.main()
        self.assertEqual(json.loads(self.orders.read_text())[0]['kind'], 'build-order')

    def test_completed_answer_reconciles_only_matching_request(self):
        _, order = self.add()
        event = json.loads(self.events.read_text())
        order.update(status='done', note='Answer with evidence')
        self.orders.write_text(json.dumps([order]))
        saved = {'a': dict(status='blocked', event=event, line=1, job_id='check'),
                 'b': dict(status='blocked', event=dict(event, text='different question'), line=2, job_id='other')}
        read = lambda root, path, default: json.loads(path.read_text()) if path.exists() else default
        reconcile(self.root, saved, read, lambda *a: None, lambda: 'now', self.orders)
        self.assertEqual(saved['a']['status'], 'done')
        self.assertEqual(saved['b']['status'], 'blocked')

    def test_completed_research_is_delivered_once_and_preserves_approval(self):
        _, order = self.add()
        event = json.loads(self.events.read_text())
        order.update(status='done', note='Answer with evidence and limitations')
        self.orders.write_text(json.dumps([order]))
        saved = {'a': dict(status='done', event=event, line=1, job_id='check')}
        read = lambda root, path, default: json.loads(path.read_text()) if path.exists() else default
        run = lambda: reconcile(self.root, saved, read, lambda *a: None, lambda: 'now', self.orders)
        run()
        path = self.root / 'review-board.json'
        board_state = json.loads(path.read_text())
        question = board_state['decisions'][0]
        self.assertIn(order['note'], question['text'])
        self.assertEqual(question['packages'], ['sample'])
        self.assertEqual(question['source_job'], 'check')
        question['answer'] = 'Утвердить результат'
        path.write_text(json.dumps(board_state))
        run()
        self.assertEqual(json.loads(path.read_text())['decisions'], [question])
        saved['reply'] = dict(status='blocked', line=2, job_id='answer', event={
            'kind': 'decision', 'id': question['id'], 'answer': question['answer'], 'text': ''})
        run()
        self.assertEqual(saved['reply']['status'], 'done')
        self.assertFalse((self.root / 'agent-queue.json').exists())


if __name__ == '__main__':
    unittest.main()
