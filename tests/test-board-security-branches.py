#!/usr/bin/env python3
"""Security scope and dependency readiness without any external operations
(event linking and decision waits: test-board-event-execution.py)."""
from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import board_queue
from board_security_branches import contract, plan_option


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
        # the chosen option names c11f1 too: a missing c11f1 is within it (onedrive #438798)
        self.record['event']['missing'] = [{'package': 'sample', 'branch': 'p11'}, {'package': 'sample', 'branch': 'c11f1'}]
        self.assertEqual(contract(Path('/queue'), self.record, self.api)['prerequisite_task'], 123)
        # p10: the option names p10 and c10f2; the fixed text of older questions is accepted too (matrix-synapse #438801)
        self.record['event']['missing'] = [{'package': 'sample', 'branch': 'p10'}]
        self.assertEqual(plan_option(self.record['event']['missing']), 'Перенести в p10 и c10f2')
        for answer in ('Перенести в p10 и c10f2', 'Перенести в p11 и c11f1'):
            choice['answer'] = answer
            self.assertIn(['sample', 'c10f2'], [list(t) for t in json.loads(
                contract(Path('/queue'), self.record, self.api)['prompt'].split('\n', 1)[1])['targets']])
        choice['answer'] = 'Перенести в p10'
        with self.assertRaises(ValueError):
            contract(Path('/queue'), self.record, self.api)
        choice['answer'] = 'Перенести в p11 и c11f1'
        self.record['event']['missing'] = [{'package': 'sample', 'branch': 'p11'}]
        for change in ({'source_event': 'b' * 64}, {'answer': 'Продолжить'}, {'answer_text': 'И ещё другой пакет'}):
            original = choice.copy()
            choice.update(change)
            with self.assertRaises(ValueError):
                contract(Path('/queue'), self.record, self.api)
            choice.clear()
            choice.update(original)


if __name__ == '__main__':
    unittest.main()
