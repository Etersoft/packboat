#!/usr/bin/env python3
"""Security scope and dependency waiting without any external operations."""
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import board_queue
from board_event_resolution import reconcile
from board_security_branches import contract


class BranchTest(unittest.TestCase):
    def setUp(self):
        self.record = dict(job_id='security', sha256='a' * 64,
            event={'kind': 'security-branches', 'task': 123, 'missing': [{'package': 'sample', 'branch': 'p11'}]})
        self.card = dict(task=123, history=['sample'], comment='fix CVE-2026-12345')
        self.api = SimpleNamespace(REPO=Path(__file__).resolve().parents[1],
            journal_json=lambda *a: {'tasks': [self.card]})

    def test_security_waits_without_reserving_a_worker(self):
        spec = contract(Path('/queue'), self.record, self.api)
        self.assertEqual(spec['prerequisite_task'], 123)
        self.assertIn('c11f1', spec['prompt'])
        for state, expected in [('FAILED', False), ('BUILDING', False), ('TESTED', True), ('DONE', True)]:
            with patch('girar_tasks.task_info', return_value={'repo': 'sisyphus', 'state': state}):
                self.assertEqual(board_queue.ready({'contract': spec}), expected)
        with patch('girar_tasks.task_info', return_value={'repo': 'p11', 'state': 'TESTED'}):
            self.assertFalse(board_queue.ready({'contract': spec}))
        self.assertTrue(board_queue.ready({'id': 'ordinary'}))

    def test_refuses_missing_security_evidence_or_different_targets(self):
        self.card['comment'] = 'ordinary bug fix'
        with self.assertRaises(ValueError):
            contract(Path('/queue'), self.record, self.api)
        self.card['comment'] = 'CVE-2026-12345'
        for change in [{'package': 'other', 'branch': 'p11'}, {'package': 'sample', 'branch': 'unknown'}]:
            self.record['event']['missing'] = [change]
            with self.assertRaises(ValueError):
                contract(Path('/queue'), self.record, self.api)

    def test_ordinary_transfer_requires_exact_causal_answer(self):
        self.record['event']['kind'] = 'branch-bug-sends'
        choice = {'id': 'branch-plan-' + self.record['sha256'][:24],
                  'source_event': self.record['sha256'], 'answer': 'Перенести в p11 и c11f1'}
        self.api.journal_json = lambda *a: {'tasks': [self.card], 'decisions': [choice]}
        self.assertEqual(contract(Path('/queue'), self.record, self.api)['prerequisite_task'], 123)
        for change in ({'source_event': 'b' * 64}, {'answer': 'Продолжить'}, {'answer_text': 'И ещё другой пакет'}):
            original = choice.copy()
            choice.update(change)
            with self.assertRaises(ValueError):
                contract(Path('/queue'), self.record, self.api)
            choice.clear()
            choice.update(original)

    def test_bug_notification_shares_security_transfer_only_for_same_targets(self):
        security = dict(self.record, line=1, status='queued')
        bug = dict(job_id='bug', line=2, status='blocked',
                   event=dict(self.record['event'], kind='branch-bug-sends'))
        saved = {'security': security, 'bug': bug}
        read = lambda queue, path, default: default
        self.assertEqual(reconcile(Path('/queue'), saved, read, Mock(), lambda: 'now', Path('/orders.json')), [2])
        self.assertEqual(bug['status'], 'linked')
        self.assertEqual(bug['links'][0]['job'], security['job_id'])
        bug.update(status='blocked', event=dict(bug['event'], task=124))
        self.assertEqual(reconcile(Path('/queue'), saved, read, Mock(), lambda: 'now', Path('/orders.json')), [])

    def test_wait_upstream_answer_completes_only_decision_event(self):
        event = {'kind': 'decision', 'id': 'file', 'task': 456,
                 'answer': 'Дождаться ответа upstream (рекомендация)'}
        record = {'line': 3, 'job_id': 'answer', 'status': 'blocked', 'event': event}
        read = lambda queue, path, default: {'decisions': [event]} if path.name == 'review-board.json' else default
        self.assertEqual(reconcile(Path('/queue'), {'answer': record}, read, Mock(), lambda: 'now', Path('/orders.json')), [3])
        self.assertEqual(record['status'], 'done')

    def test_source_question_removes_dependent_job_until_answered(self):
        import tempfile
        import board_ledger
        import settings
        with tempfile.TemporaryDirectory(dir=settings.tmp_dir()) as name:
            queue = Path(name)
            question = {'id': 'node', 'task': 123}
            row = {'id': 'backport', 'contract': {'prerequisite_task': 123}}
            record = dict(row, job_id='backport', status='queued')
            with board_ledger.ledger(queue) as tx:
                board_ledger.enqueue(tx, row)
            api = SimpleNamespace(journal_json=lambda *a: {'decisions': [question]}, save=Mock())
            board_queue.reconcile_decision_waits(queue, {'event': record}, api)
            with board_ledger.snapshot(queue) as view:
                self.assertEqual(board_ledger.queued(view), [])
            self.assertEqual(record['decision_wait_job']['id'], 'backport')
            self.assertEqual(record['triage']['decision_id'], 'node')
            self.assertEqual(record['triage']['status'], 'question')
            question['answer'] = 'Wait for the source build'
            board_queue.reconcile_decision_waits(queue, {'event': record}, api)
            self.assertEqual(record['status'], 'intent')
            self.assertNotIn('triage', record)


if __name__ == '__main__':
    unittest.main()
