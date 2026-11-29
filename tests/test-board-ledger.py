#!/usr/bin/env python3
"""board_ledger.py: job transitions, claiming, the queue gate and event budgets, on every store."""
from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import os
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
            ledger.transition(tx, 'a', 'claimed', 'running', cli_directory='/queue/evidence/cli-jobs/a')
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
            tx.set_meta('gate', {'paused': True, 'reason': 'DNS'})  # board_queue_health owns the gate
            self.assertIsNone(ledger.claim(tx, limit=3))
            tx.set_meta('gate', {'paused': False})
            self.assertEqual(ledger.claim(tx, limit=3)['id'], 'same-package')
            self.assertIsNone(ledger.claim(tx, limit=2))  # two active jobs fill the limit

    def test_security_jobs_go_first(self):
        # lav 2026-11-12: «пакеты с CVE были в очереди первыми» - even before a --first job
        with self.tx() as tx:
            ledger.enqueue(tx, self.job('plain', ['cmake']))
            ledger.enqueue(tx, self.job('urgent', ['maui']), first=True)
            ledger.enqueue(tx, {**self.job('cve', ['node']), 'description': 'node 22.23.5 security, CVE-2026-123863'})
            ledger.enqueue(tx, {**self.job('cve-prompt', ['node24']), 'prompt': 'fixes CVE-2026-126051'})
            ledger.enqueue(tx, {**self.job('no-ids', ['roundcube']), 'description': 'roundcube 1.7.6 security release'})
            self.assertEqual([r['id'] for r in ledger.queued(tx)], ['cve', 'cve-prompt', 'no-ids', 'urgent', 'plain'])
            self.assertEqual(ledger.claim(tx, limit=3)['id'], 'cve')

    def test_priority_projects_after_security(self):
        # lav 2026-11-29: GitLab must not be overtaken by less important jobs, even a later --first one
        groups = Path(self.tmp.name) / 'package-groups.json'
        groups.write_text('{"groups": {"gitlab": {"priority": true, "order": ["gitlab-ce", "gitaly"]},'
                          ' "other": {"order": ["mega"]}}}')
        old = os.environ.get('PACKAGE_GROUPS_FILE')
        os.environ['PACKAGE_GROUPS_FILE'] = str(groups)
        self.addCleanup(lambda: os.environ.pop('PACKAGE_GROUPS_FILE') if old is None
                        else os.environ.__setitem__('PACKAGE_GROUPS_FILE', old))
        ledger._PRIORITY_CACHE.clear()
        with self.tx() as tx:
            ledger.enqueue(tx, self.job('gitaly', ['gitaly']))
            ledger.enqueue(tx, self.job('mega', ['mega']), first=True)
            ledger.enqueue(tx, self.job('ce', ['gitlab-ce']))
            ledger.enqueue(tx, {**self.job('cve', ['node']), 'description': 'node security, CVE-2026-123863'})
            self.assertEqual([r['id'] for r in ledger.queued(tx)], ['cve', 'gitaly', 'ce', 'mega'])

    def test_event_budget_one_unattended_and_one_per_answer(self):
        row = ledger.new_event('e' * 64, line=7, kind='ftbfs-fix', package='zombie-imp')
        ledger.spend(row, 'diagnostics')
        with self.assertRaises(ledger.TransitionError):
            ledger.spend(row, 'diagnostics')
        self.assertTrue(ledger.grant(row, 'blocker-5'))
        self.assertFalse(ledger.grant(row, 'blocker-5'))  # the same answer twice
        ledger.spend(row, 'diagnostics')
        self.assertFalse(ledger.can_diagnose(row))
        ledger.spend(row, 'resumes')
        self.assertFalse(ledger.can_resume(row))
        ledger.attach(row, 'resume-1', 'resume')
        with self.tx() as tx:
            ledger.save_event(tx, ledger.move(row, 'waiting-human', decision_id='q1'))
            saved = tx.event('e' * 64)
        self.assertEqual((saved['state'], saved['step'], saved['jobs']), ('waiting-human', 'resume', ['resume-1']))
        self.assertEqual(saved['budget'], {'diagnostics': 2, 'resumes': 1, 'granted': 1})
        with self.assertRaises(ValueError):
            ledger.move(saved, 'blocked')  # not an event state

    def test_event_log_is_bounded(self):
        row = ledger.new_event('f' * 64, line=1, kind='rework')
        for n in range(ledger.LOG_LIMIT * 3):
            ledger.move(row, 'open' if n % 2 else 'waiting-human')
        self.assertEqual(len(row['log']), ledger.LOG_LIMIT)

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


class QueueDirectoryTest(unittest.TestCase):
    """ledger(QUEUE): the old files for their readers and the monthly archive."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='ledger-queue-', dir=settings.tmp_dir())
        self.addCleanup(self.tmp.cleanup)
        self.queue = Path(self.tmp.name)

    def read(self, name):
        return ledger.agent_rows(self.queue) if name == 'agents.json' else ledger.queue_rows(self.queue)

    def test_every_transaction_publishes_the_old_files(self):
        with ledger.ledger(self.queue) as tx:
            ledger.enqueue(tx, {'id': 'one', 'description': 'file', 'packages': ['file'], 'queued': 'ignored'})
            ledger.enqueue(tx, {'id': 'two', 'description': 'libts', 'packages': ['libts']}, first=True)
        self.assertEqual([r['id'] for r in self.read('agent-queue.json')], ['two', 'one'])
        self.assertEqual(self.read('agents.json'), [])
        with ledger.ledger(self.queue) as tx:
            ledger.claim(tx, limit=1)
            ledger.transition(tx, 'two', 'claimed', 'running')
            ledger.update_job(tx, 'two', note='building', noted='2026-10-26T01:00:00+00:00')
            with self.assertRaises(ValueError):
                ledger.update_job(tx, 'two', state='done')
        agents = self.read('agents.json')
        self.assertEqual([(a['id'], a['note'], a['executor']) for a in agents], [('two', 'building', 'codex-cli')])
        self.assertNotIn('done', agents[0])
        self.assertEqual([r['id'] for r in self.read('agent-queue.json')], ['one'])

    def test_failed_transaction_publishes_nothing_new(self):
        with ledger.ledger(self.queue) as tx:
            ledger.enqueue(tx, {'id': 'one', 'packages': []})
        with self.assertRaises(RuntimeError):
            with ledger.ledger(self.queue) as tx:
                ledger.enqueue(tx, {'id': 'two', 'packages': []})
                raise RuntimeError('crash')
        self.assertEqual([r['id'] for r in self.read('agent-queue.json')], ['one'])

    def test_finished_jobs_move_to_the_archive_after_a_day(self):
        with ledger.ledger(self.queue) as tx:
            for ident in ('old', 'fresh', 'busy'):
                ledger.register(tx, {'id': ident, 'packages': []})
            ledger.transition(tx, 'old', 'running', 'done', finished_at='2026-09-30T10:00:00+00:00')
            ledger.transition(tx, 'fresh', 'running', 'done')
            self.assertEqual(ledger.archive(tx, self.queue), 1)
        self.assertEqual([a['id'] for a in self.read('agents.json')], ['fresh', 'busy'])
        self.assertEqual([r['id'] for r in ledger.archived(self.queue)], ['old'])
        self.assertTrue((self.queue / 'jobs-archive-2026-09.jsonl').exists())

    def test_reuse_and_requeue(self):
        with ledger.ledger(self.queue) as tx:
            ledger.register(tx, {'id': 'agent', 'packages': ['xdg-utils']})
            ledger.reuse(tx, self.queue, 'agent')  # the session registers the same agent again
            ledger.register(tx, {'id': 'agent', 'packages': ['xdg-utils']})
            ledger.enqueue(tx, {'id': 'wait', 'packages': ['node']})
            ledger.transition(tx, 'wait', 'queued', 'dropped')
            ledger.enqueue(tx, {'id': 'wait', 'packages': ['node']})
            with self.assertRaises(ledger.TransitionError):
                ledger.reuse(tx, self.queue, 'wait')
        self.assertEqual([r['state'] for r in ledger.archived(self.queue)], ['lost'])
        self.assertEqual([r['id'] for r in self.read('agent-queue.json')], ['wait'])


class JsonLedger(LedgerTest, unittest.TestCase):
    backend = 'json'


class SqliteLedger(LedgerTest, unittest.TestCase):
    backend = 'sqlite'


if __name__ == '__main__':
    unittest.main()
