#!/usr/bin/env python3
"""board_ledger.py: job transitions, claiming, the queue gate and event budgets, on every store."""
import tempfile
import unittest
from pathlib import Path

import settings
import board_ledger as ledger
import board_ledger_store as ledger_store


class LedgerTest:
    backend = None

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='ledger-', dir=settings.tmp_dir())
        self.addCleanup(self.tmp.cleanup)
        self.store = ledger_store.open_store(Path(self.tmp.name), self.backend)

    def tx(self):
        return ledger.ledger(None, self.store)

    def job(self, ident, packages=(), **fields):
        return dict(fields, id=ident, description=ident, packages=list(packages), kind='update')

    def test_full_lifecycle_and_repeat_after_crash(self):
        with self.tx() as tx:
            ledger.enqueue(tx, self.job('a', ['file'], contract={'id': 'a'}, role_text='role'))
            self.assertEqual(ledger.claim(tx, limit=2)['contract'], {'id': 'a'})
            ledger.transition(tx, 'a', 'claimed', 'running')
            result = {'status': 'done', 'summary': 'sent #1 ' + 'x' * 5000}
            ledger.transition(tx, 'a', 'running', 'done', result=result)
            row = ledger.transition(tx, 'a', 'running', 'done', result=result)  # replayed after a crash
        self.assertEqual(row['state'], 'done')
        self.assertFalse({'contract', 'role_text'} & set(row))  # launch inputs stay in job.json
        self.assertEqual(len(row['result']['summary']), ledger.RESULT_TEXT)
        for stamp in ('queued_at', 'claimed_at', 'started_at', 'finished_at'):
            self.assertTrue(row[stamp])

    def test_invalid_transitions_change_nothing(self):
        with self.tx() as tx:
            ledger.enqueue(tx, self.job('a'))
            for frm, to in (('queued', 'running'), ('running', 'done'), ('queued', 'done')):
                with self.assertRaises(ledger.TransitionError):
                    ledger.transition(tx, 'a', frm, to)
            with self.assertRaises(ledger.TransitionError):
                ledger.enqueue(tx, self.job('a'))
            with self.assertRaises(ledger.TransitionError):
                ledger.transition(tx, 'missing', 'queued', 'claimed')
            self.assertEqual(tx.job('a')['state'], 'queued')

    def test_claim_order_limit_packages_gate_and_readiness(self):
        with self.tx() as tx:
            ledger.enqueue(tx, self.job('old', ['libts']))
            ledger.enqueue(tx, self.job('same-package', ['libts']))
            ledger.enqueue(tx, self.job('waits', ['node']))
            ledger.enqueue(tx, self.job('urgent', ['file']), first=True)
            self.assertEqual([r['id'] for r in ledger.queued(tx)], ['urgent', 'old', 'same-package', 'waits'])
            self.assertEqual(ledger.claim(tx, limit=3)['id'], 'urgent')
            self.assertEqual(ledger.claim(tx, limit=3)['id'], 'old')
            ready = lambda row: row['id'] != 'waits'  # noqa: E731
            self.assertIsNone(ledger.claim(tx, limit=3, ready=ready))  # libts busy, node not ready
            self.assertEqual(ledger.busy_packages(tx), {'file', 'libts'})
            ledger.transition(tx, 'old', 'claimed', 'failed', result={'status': 'failed'})
            ledger.pause(tx, 'DNS', category='network', job='old')
            self.assertIsNone(ledger.claim(tx, limit=3))
            ledger.resume(tx, 'network checks passed')
            self.assertEqual(ledger.claim(tx, limit=3)['id'], 'same-package')
            self.assertIsNone(ledger.claim(tx, limit=2))  # two active jobs fill the limit

    def test_gate_keeps_categories_and_manual_pauses(self):
        with self.tx() as tx:
            ledger.pause(tx, 'disk', category='disk')
            ledger.pause(tx, 'hasher', category='hasher', job='j1')
            state = ledger.gate(tx)
            self.assertEqual((state['categories'], state['held'], state['manual']), (['disk', 'hasher'], ['j1'], False))
            ledger.pause(tx, 'adopted history')
            self.assertTrue(ledger.gate(tx)['manual'])
            self.assertFalse(ledger.resume(tx, 'operator')['paused'])

    def test_event_budget_one_unattended_and_one_per_answer(self):
        with self.tx() as tx:
            ledger.open_event(tx, 'e' * 64, line=7, kind='ftbfs-fix', package='zombie-imp')
            ledger.spend(tx, 'e' * 64, 'diagnostics', 'diag-1')
            with self.assertRaises(ledger.TransitionError):
                ledger.spend(tx, 'e' * 64, 'diagnostics', 'diag-2')
            self.assertTrue(ledger.grant(tx, 'e' * 64, 'blocker-5'))
            self.assertFalse(ledger.grant(tx, 'e' * 64, 'blocker-5'))  # the same answer twice
            ledger.spend(tx, 'e' * 64, 'diagnostics', 'diag-2')
            self.assertFalse(ledger.can_diagnose(tx.event('e' * 64)))
            ledger.spend(tx, 'e' * 64, 'resumes', 'resume-1')
            self.assertFalse(ledger.can_resume(tx.event('e' * 64)))
            row = ledger.set_event(tx, 'e' * 64, 'waiting-human', decision_id='q1')
        self.assertEqual(row['jobs'], ['diag-1', 'diag-2', 'resume-1'])
        self.assertEqual(row['budget'], {'diagnostics': 2, 'resumes': 1, 'granted': 1})

    def test_event_log_is_bounded(self):
        with self.tx() as tx:
            ledger.open_event(tx, 'f' * 64, line=1, kind='rework')
            for n in range(ledger.LOG_LIMIT * 3):
                ledger.set_event(tx, 'f' * 64, 'open' if n % 2 else 'waiting-human')
            self.assertEqual(len(tx.event('f' * 64)['log']), ledger.LOG_LIMIT)

    def test_session_agent_and_old_views(self):
        with self.tx() as tx:
            ledger.register(tx, self.job('claude-agent', ['xdg-utils'], kind='pr'))
            ledger.enqueue(tx, self.job('waiting', ['file'], contract={'id': 'waiting'}, role_text='role'))
            ledger.enqueue(tx, self.job('dropped'))
            ledger.transition(tx, 'dropped', 'queued', 'dropped')
            ledger.transition(tx, 'claude-agent', 'running', 'done', result={'status': 'done', 'summary': 'PR #3'})
            agents, queue = ledger.agents_view(tx), ledger.queue_view(tx)
        self.assertEqual([a['id'] for a in agents], ['claude-agent'])
        self.assertEqual((agents[0]['outcome'], agents[0]['note'], agents[0]['executor']), ('done', 'PR #3', 'claude-session'))
        self.assertTrue(agents[0]['started'] and agents[0]['done'])
        self.assertEqual([q['id'] for q in queue], ['waiting'])
        self.assertEqual(queue[0]['role_text'], 'role')
        self.assertNotIn('state', queue[0])
        self.assertTrue(queue[0]['queued'])

    def test_records_are_checked(self):
        with self.tx() as tx:
            with self.assertRaises(ValueError):
                ledger.enqueue(tx, {'id': 'bad', 'packages': 'file'})
            with self.assertRaises(ValueError):
                ledger.enqueue(tx, self.job('who', executor='human'))


class JsonLedger(LedgerTest, unittest.TestCase):
    backend = 'json'


class SqliteLedger(LedgerTest, unittest.TestCase):
    backend = 'sqlite'


if __name__ == '__main__':
    unittest.main()
