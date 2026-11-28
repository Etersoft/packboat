#!/usr/bin/env python3
"""board-ledger-migrate.py: the old dispatcher files become one ledger; disagreements are reported."""
from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import importlib.util
import json
import tempfile
import unittest
import unittest.mock
from pathlib import Path

import settings
import board_ledger as ledger
import board_ledger_store as ledger_store

spec = importlib.util.spec_from_file_location('migrate', BIN.joinpath('board-ledger-migrate.py'))
migrate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migrate)


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


class MigrateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='ledger-migrate-', dir=settings.tmp_dir())
        self.addCleanup(self.tmp.cleanup)
        self.queue = Path(self.tmp.name) / 'queue'
        jobs = self.queue / 'evidence/cli-jobs'
        write(jobs / 'finished/job.json', {'id': 'finished', 'description': 'file 5.48', 'packages': ['file'],
                                           'kind': 'update', 'contract': {'id': 'finished'}, 'role_text': 'r' * 900})
        write(jobs / 'finished/state.json', {'status': 'done', 'finished': '2026-10-26T01:00:00+00:00',
                                             'started': '2026-10-26T00:30:00+00:00', 'summary': 'Задача #438500'})
        write(jobs / 'running/job.json', {'id': 'running', 'packages': ['libts'], 'contract': {'id': 'running'}})
        write(jobs / 'running/state.json', {'status': 'running', 'started': '2026-10-26T00:40:00+00:00'})
        write(jobs / f'event-diagnose-{"a" * 24}-x-1/job.json', {'id': f'event-diagnose-{"a" * 24}-x-1'})
        write(jobs / f'event-diagnose-{"a" * 24}-x-1/state.json', {'status': 'blocked', 'finished': '2026-10-25T00:00:00+00:00'})
        write(self.queue / 'agents.json', [
            {'id': 'finished', 'executor': 'codex-cli', 'started': '2026-10-26T00:30:00+00:00',
             'done': '2026-10-26T01:00:00+00:00', 'outcome': 'done', 'note': 'Задача #438500'},
            {'id': 'running', 'executor': 'codex-cli', 'started': '2026-10-26T00:40:00+00:00'},
            {'id': 'session-pr', 'description': 'PR xdg-utils', 'packages': ['xdg-utils'], 'kind': 'pr',
             'started': '2026-10-26T00:10:00+00:00'}])
        write(self.queue / 'agent-queue.json', [
            {'id': 'next', 'description': 'sqliteman 2.0.0', 'packages': ['sqliteman'], 'kind': 'cli',
             'queued': '2026-10-26T00:50:00+00:00', 'contract': {'id': 'next'}, 'executor': 'codex-cli'}])
        receipts = self.queue / 'evidence/event-execution/receipts'
        write(receipts / ('a' * 64 + '.json'), {
            'sha256': 'a' * 64, 'line': 1360, 'status': 'blocked', 'job_id': 'event-exec-never-started',
            'event': {'kind': 'ftbfs-fix', 'package': 'os-client-config'},
            'prior_attempts': [{'job_id': 'finished'}],
            'triage': {'status': 'question', 'decision_id': 'blocker-6', 'answer': {'id': 'blocker-5'}},
            'diagnostic_history': [{'decision_id': 'blocker-2'}] * 1200, 'auto_resumed': True})
        write(self.queue / 'queue-health.json', {'paused': False, 'jobs': {}})

    def build(self):
        migration = migrate.Migration(self.queue)
        return migration, migration.build()

    def test_states_and_slim_rows(self):
        migration, built = self.build()
        self.assertEqual(migration.problems, [])
        jobs = {r['id']: r for r in built['jobs']}
        self.assertEqual({i: r['state'] for i, r in jobs.items()}, {
            'finished': 'done', 'running': 'running', f'event-diagnose-{"a" * 24}-x-1': 'blocked',
            'session-pr': 'running', 'next': 'queued'})
        self.assertNotIn('role_text', jobs['finished'])  # launch inputs stay in job.json
        self.assertEqual(jobs['running']['contract'], {'id': 'running'})
        self.assertEqual(jobs['session-pr']['executor'], 'claude-session')

    def test_disagreements_are_reported(self):
        rows = json.loads((self.queue / 'agents.json').read_text())
        rows[0]['outcome'] = 'blocked'
        rows.append({'id': 'ghost', 'executor': 'codex-cli', 'started': 'x'})
        write(self.queue / 'agents.json', rows)
        queue = json.loads((self.queue / 'agent-queue.json').read_text())
        queue.append({'id': 'running', 'queued': 'x'})
        write(self.queue / 'agent-queue.json', queue)
        migration, _ = self.build()
        text = '\n'.join(migration.problems)
        for expected in ('finished: outcome blocked in agents.json', 'ghost: codex-cli row in agents.json without',
                         'running: in agent-queue.json and already running'):
            self.assertIn(expected, text)

    def test_apply_writes_a_ledger_the_views_agree_with(self):
        _, built = self.build()
        for name in ledger_store.BACKENDS:
            with self.subTest(store=name):
                store = ledger_store.open_store(Path(self.tmp.name) / name, name)
                migrate.write(built, Path(self.tmp.name) / name, name)
                with store.snapshot() as view:
                    agents = {r['id']: r for r in ledger.agents_view(view)}
                    self.assertEqual(set(agents), {'finished', 'running', 'session-pr', f'event-diagnose-{"a" * 24}-x-1'})
                    self.assertEqual(agents['finished']['outcome'], 'done')
                    self.assertNotIn('done', agents['running'])
                    self.assertEqual([r['id'] for r in ledger.queue_view(view)], ['next'])
                    self.assertEqual(ledger.busy_packages(view), {'libts', 'xdg-utils'})

    def test_switch_moves_the_live_queue_once(self):
        migration, built = self.build()
        with unittest.mock.patch('sys.stdout'):
            migrate.switch(self.queue, migration, built)
        self.assertTrue((self.queue / 'agents.json.before-ledger').exists())
        with ledger.snapshot(self.queue) as view:
            self.assertEqual(sorted(r['id'] for r in ledger.running(view)), ['running', 'session-pr'])
            self.assertEqual([r['id'] for r in ledger.queued(view)], ['next'])
            self.assertIsNone(view.job(f'event-diagnose-{"a" * 24}-x-1'))  # finished long ago: archived
        self.assertIn(f'event-diagnose-{"a" * 24}-x-1', [r['id'] for r in ledger.archived(self.queue)])
        published = ledger.queue_rows(self.queue)
        self.assertEqual([r['id'] for r in published], ['next'])
        with self.assertRaisesRegex(SystemExit, 'already on the ledger'):
            migrate.switch(self.queue, migration, built)

    def test_events_and_gate_move_to_the_ledger_once(self):
        migration, built = self.build()
        with unittest.mock.patch('sys.stdout'):
            migrate.switch(self.queue, migration, built)
            receipts = self.queue / 'evidence/event-execution/receipts'
            write(receipts / ('b' * 64 + '.json'), {'sha256': 'b' * 64, 'line': 1400, 'status': 'blocked', 'job_id': 'x',
                                                   'event': {'kind': 'decision', 'id': 'q'},
                                                   'reason': 'No authorized deterministic handler for this event kind'})
            write(receipts / ('c' * 64 + '.json'), {'sha256': 'c' * 64, 'line': 1401, 'status': 'queued',
                                                   'job_id': 'next', 'event': {'kind': 'build-order'},
                                                   'contract': {'packages': ['sqliteman']}})
            write(receipts / ('d' * 64 + '.json'), {'sha256': 'd' * 64, 'line': 1402, 'status': 'blocked',
                                                   'job_id': 'running', 'event': {'kind': 'upstream-pr'},
                                                   'contract': {'packages': ['libts']},
                                                   'triage': {'status': 'internal-repair-pending',
                                                              'diagnosis': {'reason': 'lavtomate needs approval'}}})
            write(receipts / ('e' * 64 + '.json'), {'sha256': 'e' * 64, 'line': 1403, 'status': 'blocked',
                                                   'job_id': 'running', 'event': {'kind': 'branch-bug-sends'},
                                                   'triage': {'status': 'question', 'decision_id': 'branch-plan-e'}})
            write(self.queue / 'queue-health.json', {'paused': True, 'decision_id': 'queue-health-1', 'reason': 'disk',
                                                     'jobs': {'old': {'id': 'old', 'role_text': 'r' * 900, 'contract': {}}}})
            migrate.move_events(self.queue)  # dry run: nothing changes
            with ledger.snapshot(self.queue) as view:
                self.assertEqual(view.events(), [])
            migrate.move_events(self.queue, apply=True)
            with self.assertRaises(SystemExit):
                migrate.move_events(self.queue, apply=True)
        with ledger.snapshot(self.queue) as view:
            states = {r['line']: r['state'] for r in view.events()}
            self.assertEqual(states, {1360: 'waiting-human', 1400: 'session', 1401: 'running', 1402: 'repair',
                                      1403: 'waiting-human'})
            first = view.event('a' * 64)
            self.assertEqual(first['budget'], {'diagnostics': 1, 'resumes': 1, 'granted': 0})
            self.assertEqual((first['decision_id'], first['asked_kind']), ('blocker-6', 'blocker'))
            self.assertNotIn('blocker-6', first['answers'])  # the open question is not consumed
            self.assertEqual(view.event('e' * 64)['asked_kind'], 'branch-plan')
            self.assertEqual(view.event('d' * 64)['reason'], 'lavtomate needs approval')
            self.assertEqual(view.job('next')['event'], 'c' * 64)
            gate = view.meta('gate')
            self.assertTrue(gate['paused'])
            self.assertEqual(gate['jobs']['old']['role_text'], 'r' * 900)
            self.assertTrue(view.meta('events_migrated'))
        self.assertTrue((self.queue / 'queue-health.json.before-ledger').exists())

    def test_switch_refuses_discrepancies_and_a_running_dispatcher(self):
        import fcntl
        migration, built = self.build()
        migration.problems.append('something disagrees')
        with self.assertRaisesRegex(SystemExit, 'discrepancies'):
            migrate.switch(self.queue, migration, built)
        migration.problems.clear()
        service = self.queue / 'evidence/dispatcher-service'
        service.mkdir(parents=True)
        with (service / 'service.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with self.assertRaisesRegex(SystemExit, 'stop the dispatcher'):
                migrate.switch(self.queue, migration, built)
        self.assertFalse((self.queue / 'jobs.json').exists())


if __name__ == '__main__':
    unittest.main()
