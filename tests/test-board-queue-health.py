#!/usr/bin/env python3
"""Offline queue pause/resume lifecycle with real dispatcher and decision scripts."""
from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import settings
import board_queue_health as health
import disk_space

spec = importlib.util.spec_from_file_location('fixtures', Path(__file__).with_name('test-board-dispatcher.py'))
fixtures = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixtures)
dispatcher = fixtures.dispatcher


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value) + '\n')


class HealthTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=settings.tmp_dir())
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.job, _, _, _ = fixtures.setup(self.root)
        self.queue = self.root / 'queue'
        self.queue.mkdir()
        write(self.queue / 'review-board.json', {'decisions': []})
        for target, replacement in [('limit', lambda: 2), ('busy_host', lambda: '')]:
            mock = patch.object(dispatcher.agents, target, replacement)
            mock.start()
            self.addCleanup(mock.stop)
        self.probe = ['probe: still failing']  # host checks confirm the worker's report unless a test clears it
        mock = patch.object(health.board_env_probe, 'problems', side_effect=lambda category, packages=(): list(self.probe))
        mock.start()
        self.addCleanup(mock.stop)

    def enqueue(self, ident='work', build=False):
        job = dict(self.job, id=ident)
        if build:
            job.update(sandbox='workspace-write', authorized_actions=['package-build'])
        dispatcher.enqueue(self.queue, job)

    def answer(self, text=health.RESUME):
        board = health.read(self.queue / 'review-board.json', {})
        board['decisions'][-1]['answer'] = text
        write(self.queue / 'review-board.json', board)

    def test_resumed_worker_refreshes_role_when_claimed(self):
        self.enqueue()
        original_path = dispatcher.claim(self.queue)
        self.assertIsNotNone(original_path)
        original = health.read(original_path / 'job.json', {})
        with health.board_ledger.ledger(self.queue) as tx:  # the original worker has finished
            health.board_ledger.transition(tx, original['id'], 'claimed', 'failed', result={'status': 'failed'})
        state = {'paused': True, 'decision_id': health.PREFIX + 'test',
                 'jobs': {original['id']: original}}
        with health.board_ledger.ledger(self.queue) as tx:
            health.continuations(tx, self.queue, state, 'Installation check passed for the existing RPM; continue tests.')
        current = 'Current role: use altrepo for reads.\n'
        Path(self.job['role_file']).write_text(current)
        resumed_path = dispatcher.claim(self.queue)
        resumed = health.read(resumed_path / 'job.json', {})
        self.assertEqual(resumed['role_text'], current)
        self.assertEqual(resumed['resumed_from'], original['id'])
        self.assertIn('Installation check passed for the existing RPM', resumed['contract']['prompt'])

    def test_low_disk_keeps_queue_until_the_disk_check_passes(self):
        self.enqueue(build=True)
        with patch.object(health, 'disk_problem', return_value='only 9 GiB, need 20'):
            self.assertIsNone(dispatcher.claim(self.queue))
        self.assertEqual(len(health.board_ledger.queue_rows(self.queue)), 1)
        self.assertFalse((self.queue / 'evidence/cli-jobs/work').exists())
        self.assertTrue(health.tick(self.queue))
        self.assertTrue(health.tick(self.queue))  # not due: no new probe, no repeated question
        self.assertIsNone(dispatcher.claim(self.queue))
        self.assertEqual(len(health.read(self.queue / 'review-board.json', {})['decisions']), 1)
        self.probe = []
        with patch.object(health.time, 'time', return_value=10**12), patch.object(health, 'disk_problem', return_value=''):
            self.assertFalse(health.tick(self.queue))
            self.assertIsNotNone(dispatcher.claim(self.queue))
        self.assertEqual(health.read(self.queue / 'review-board.json', {})['decisions'], [])
        self.assertIn('disk', health.status(self.queue)['automatic_resume'])

    def test_unconfirmed_system_blocker_fails_only_its_job(self):
        self.probe = []
        path = self.completed('SYSTEM_BLOCKER[permissions]: отсутствует? Нет — системной ошибки нет')
        self.assertFalse(health.status(self.queue).get('paused', False))
        self.assertEqual(health.read(path / 'env-probe.json', {})['problems'], [])
        self.enqueue('second')
        self.assertIsNotNone(dispatcher.claim(self.queue))

    def test_confirmed_failure_resumes_by_itself_after_repair(self):
        self.completed('SYSTEM_BLOCKER[network]: DNS failed')
        self.assertTrue(health.status(self.queue)['paused'])
        self.assertTrue(health.tick(self.queue))
        self.assertIn('probe: still failing', health.read(self.queue / 'review-board.json', {})['decisions'][0]['text'])
        self.probe = []
        self.assertTrue(health.tick(self.queue))  # the next probe is not due yet
        with patch.object(health.time, 'time', return_value=10**12), patch.object(health, 'disk_problem', return_value=''):
            self.assertFalse(health.tick(self.queue))
        rows = health.board_ledger.queue_rows(self.queue)
        self.assertEqual([r['resumed_from'] for r in rows], ['first'])
        self.assertIn('Проверки окружения пройдены: network', rows[0]['contract']['prompt'])
        self.assertEqual(health.read(self.queue / 'review-board.json', {})['decisions'], [])

    def completed(self, action):
        self.enqueue('first')
        path = dispatcher.claim(self.queue)
        write(path / 'receipt.json', {'exit_code': 0, 'finished': '2026-10-23T20:00:00+00:00'})
        write(path / 'result.json', dict(status='blocked', summary='failure', checks=[], artifacts=[], next_action=action))
        dispatcher.finish(self.queue, path)
        return path

    def test_worker_system_failure_holds_following_job_and_resume_is_idempotent(self):
        self.completed('SYSTEM_BLOCKER[network]: DNS failed; repair resolver')
        self.enqueue('second')
        self.assertIsNone(dispatcher.claim(self.queue))
        self.assertTrue(health.status(self.queue)['paused'])
        health.tick(self.queue)
        self.answer()
        with patch.object(health, 'disk_problem', return_value=''):
            self.assertFalse(health.tick(self.queue))
            self.assertFalse(health.tick(self.queue))
        rows = health.board_ledger.queue_rows(self.queue)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1]['resumed_from'], 'first')
        self.assertNotEqual(rows[1]['id'], 'first')
        self.assertEqual(rows[1]['contract']['id'], rows[1]['id'])
        self.assertIn('do not repeat', rows[1]['contract']['prompt'])
        self.assertIn('Re-run the specific failing check now', rows[1]['contract']['prompt'])
        self.assertIn('DNS failed; repair resolver', rows[1]['contract']['prompt'])
        self.assertIn('not current blockers', rows[1]['contract']['prompt'])

    def test_package_failure_does_not_pause_other_work(self):
        self.completed('Fix package compiler error')
        self.enqueue('second')
        self.assertFalse(health.status(self.queue).get('paused'))
        self.assertIsNotNone(dispatcher.claim(self.queue))

    def test_coordinator_resume_binds_incident_and_rechecks_disk(self):
        self.completed('SYSTEM_BLOCKER[runtime]: obsolete interactive check')
        health.tick(self.queue)
        ident = health.status(self.queue)['decision_id']
        with self.assertRaises(ValueError):
            health.resume(self.queue, 'wrong-incident', 'Changed build policy')
        with patch.object(health, 'disk_problem', return_value='Disk full'):
            with self.assertRaisesRegex(ValueError, 'Disk full'):
                health.resume(self.queue, ident, 'Changed build policy')
        self.assertTrue(health.status(self.queue)['paused'])
        with patch.object(health, 'disk_problem', return_value=''):
            health.resume(self.queue, ident, 'User removed interactive installation; test in Docker')
        self.assertFalse(health.status(self.queue)['paused'])
        rows = health.board_ledger.queue_rows(self.queue)
        self.assertEqual(len(rows), 1)
        self.assertIn('test in Docker', rows[0]['contract']['prompt'])
        self.assertEqual(health.read(self.queue / 'review-board.json', {})['decisions'], [])

    def test_restricted_worker_access_failure_does_not_pause_independent_job(self):
        self.enqueue('restricted')
        path = dispatcher.claim(self.queue)
        write(path / 'receipt.json', {'exit_code': 2, 'finished': health.now()})
        for sandbox in ('read-only', 'workspace-write'):
            write(path / 'worker.json', {'effective_sandbox': sandbox})
            for category in ('network', 'permissions'):
                result = dict(status='blocked', next_action=f'SYSTEM_BLOCKER[{category}]: access denied')
                self.assertFalse(health.report(self.queue, path, result))
                self.assertFalse(health.status(self.queue).get('paused', False))
        self.enqueue('independent')
        self.assertIsNotNone(dispatcher.claim(self.queue))
        write(path / 'worker.json', {'effective_sandbox': 'danger-full-access'})
        self.assertTrue(health.report(self.queue, path, result))
        self.assertTrue(health.status(self.queue)['paused'])

    def test_provider_usage_limit_pauses_queue_and_continuation_resumes_session(self):
        self.enqueue('other')
        path = dispatcher.claim(self.queue)
        write(path / 'receipt.json', {'exit_code': 1, 'finished': health.now()})
        (path / 'events.jsonl').write_text('{"type":"turn.failed","error":{"message":"other failure"}}\n')
        self.assertFalse(health.report(self.queue, path, dict(status='failed', next_action='')))
        self.enqueue('limited')
        path = dispatcher.claim(self.queue)
        write(path / 'receipt.json', {'exit_code': 1, 'finished': health.now()})
        (path / 'events.jsonl').write_text('{"type":"thread.started","thread_id":"abc"}\n'
                                           '{"type":"turn.failed","error":{"message":'
                                           '"You\'ve hit your usage limit. Try again at Nov 30th."}}\n')
        dispatcher.finish(self.queue, path)
        state = health.status(self.queue)
        self.assertTrue(state['paused'] and state['categories'] == ['provider'] and not state.get('manual'))
        self.assertTrue(health.tick(self.queue))  # the service hands it over: no board question
        self.assertEqual(health.read(self.queue / 'review-board.json', {})['decisions'], [])
        self.assertIn('limited', state['jobs'])
        self.assertIn('usage limit', state['reason'])
        self.assertEqual(state['sessions'], {'limited': 'abc'})
        with patch.object(health, 'disk_problem', return_value=''), patch.object(health, 'close'):
            health.resume(self.queue, state['decision_id'], 'Limit lifted')
        job = next(r for r in health.board_ledger.queue_rows(self.queue) if r.get('resumed_from') == 'limited')
        self.assertEqual(job['session']['thread'], 'abc')
        self.assertIn('Limit lifted', job['session']['prompt'])

    def limited(self, ident='limited'):
        self.enqueue(ident)
        path = dispatcher.claim(self.queue)
        write(path / 'receipt.json', {'exit_code': 1, 'finished': health.now()})
        (path / 'events.jsonl').write_text('{"type":"thread.started","thread_id":"abc"}\n'
                                           '{"type":"turn.failed","error":{"message":"You\'ve hit your usage limit. '
                                           'Upgrade to Plus, or try again at Nov 30th, 2026 2:31 PM."}}\n')
        dispatcher.finish(self.queue, path)
        return path

    def test_failover_hands_the_queue_to_the_session_and_takes_it_back(self):
        import board_failover as failover
        self.enqueue('running')
        dispatcher.claim(self.queue)  # another Codex worker still runs
        self.limited()
        self.assertFalse(failover.handover(self.queue))
        with health.board_ledger.ledger(self.queue) as tx:
            health.board_ledger.transition(tx, 'running', 'claimed', 'failed', result={'status': 'failed'})
        self.assertTrue(failover.handover(self.queue))
        self.assertTrue(failover.standby(self.queue))
        self.assertFalse(health.status(self.queue)['paused'])
        rows = health.board_ledger.queue_rows(self.queue)
        self.assertEqual([r['resumed_from'] for r in rows], ['limited'])
        events = [json.loads(l) for l in (self.queue / 'review-events.jsonl').read_text().splitlines()]
        self.assertEqual(events[-1]['kind'], 'queue-owner')
        self.assertEqual(events[-1]['owner'], 'agent')
        state = failover.state(self.queue)
        self.assertEqual(state['next_probe'], failover.retry_at(state['reason']))
        with self.assertRaises(ValueError):
            dispatcher.claim(self.queue)  # the dispatcher runs nothing while the session owns the queue
        with patch.object(failover, 'probe', return_value=False) as probe:
            self.assertFalse(failover.take_back(self.queue, 'codex', now=state['next_probe'] - 1))
            probe.assert_not_called()  # not before the reset time the refusal named
            self.assertFalse(failover.take_back(self.queue, 'codex', now=state['next_probe']))
        with patch.object(failover, 'probe', return_value=True):
            with health.board_ledger.ledger(self.queue) as tx:  # a session agent still works
                row = health.board_ledger.queued(tx)[0]
                health.board_ledger.transition(tx, row['id'], 'queued', 'claimed')
                health.board_ledger.transition(tx, row['id'], 'claimed', 'running')
            self.assertFalse(failover.take_back(self.queue, 'codex', now=10**12))
            self.assertTrue(failover.state(self.queue)['answered'])
            with health.board_ledger.ledger(self.queue) as tx:
                health.board_ledger.transition(tx, row['id'], 'running', 'done', result={'status': 'done'})
            self.assertTrue(failover.take_back(self.queue, 'codex', now=10**12))
        self.assertFalse(failover.standby(self.queue))
        self.assertFalse(failover.state(self.queue))
        with failover.board_queue.ownership(self.queue) as owner:
            self.assertEqual(owner['owner'], 'dispatcher')

    def test_owner_chosen_by_hand_is_not_standby(self):
        import board_failover as failover
        with failover.board_queue.ownership(self.queue) as owner:
            owner['owner'] = 'agent'
        self.assertFalse(failover.standby(self.queue))
        self.assertFalse(failover.take_back(self.queue, 'codex', now=10**12))

    def test_snapshot_continuation_preserves_original_evidence(self):
        self.job['input_mode'] = 'snapshot'
        path = self.completed('SYSTEM_BLOCKER[runtime]: worker runtime failed')
        original = dispatcher.snapshot_path(self.queue, 'first').read_bytes()
        for name in self.job['input_artifacts']:
            Path(name).unlink()
        health.tick(self.queue)
        self.answer()
        with patch.object(health, 'disk_problem', return_value=''):
            health.tick(self.queue)
        job = health.board_ledger.queue_rows(self.queue)[0]
        self.assertEqual(dispatcher.snapshot_path(self.queue, job['id']).read_bytes(), original)
        self.assertIsNotNone(dispatcher.claim(self.queue))
        health.report(self.queue, path, health.read(path / 'state.json', {}))
        self.assertFalse(health.status(self.queue)['paused'])

    def test_corrupt_accounting_does_not_lose_held_work(self):
        self.completed('SYSTEM_BLOCKER[disk]: full')
        health.tick(self.queue)
        self.answer()
        (self.queue / 'jobs.json').write_text('{broken\n')
        with patch.object(health, 'disk_problem', return_value=''), self.assertRaises(ValueError):
            health.tick(self.queue)
        self.assertTrue(health.public_status(self.queue)['paused'])  # an unreadable gate is a closed one
        self.assertEqual((self.queue / 'jobs.json').read_text(), '{broken\n')

    def test_failed_recheck_asks_again_without_requeue_or_answer_reuse(self):
        self.completed('SYSTEM_BLOCKER[disk]: ENOSPC')
        health.tick(self.queue)
        old = health.status(self.queue)['decision_id']
        self.answer()
        with patch.object(health, 'disk_problem', return_value='still full'):
            self.assertTrue(health.tick(self.queue))
            self.assertTrue(health.tick(self.queue))
        self.assertNotEqual(health.status(self.queue)['decision_id'], old)
        self.assertEqual(len(health.read(self.queue / 'review-board.json', {})['decisions']), 2)
        self.assertEqual(health.board_ledger.queue_rows(self.queue), [])

    def test_negative_answer_preserves_pause(self):
        self.completed('SYSTEM_BLOCKER[hasher]: hasher cannot start')
        health.tick(self.queue)
        self.answer('Оставить на паузе')
        self.assertTrue(health.tick(self.queue))

    def test_corrupt_state_fails_closed(self):
        self.enqueue()
        with health.board_ledger.ledger(self.queue) as tx:
            tx.set_meta('gate', {'paused': 'yes'})
        with self.assertRaises(ValueError):
            dispatcher.claim(self.queue)
        self.assertEqual(len(health.board_ledger.queue_rows(self.queue)), 1)

    def test_unconfirmed_worker_cannot_be_retried(self):
        self.enqueue()
        path = dispatcher.claim(self.queue)
        with self.assertRaises(ValueError):
            health.report(self.queue, path, dict(status='blocked', next_action='SYSTEM_BLOCKER[disk]: full'))

    def test_actual_filesystem_preflight_distinct_mounts_and_threshold(self):
        class Space:
            free = 19 * 2**30
            total = 100 * 2**30
        with patch.object(disk_space.shutil, 'disk_usage', return_value=Space()), patch.object(health.settings, 'get', return_value='20'):
            self.assertIn('19.0', health.disk_problem())
        Space.free = 20 * 2**30
        with patch.object(disk_space.shutil, 'disk_usage', return_value=Space()), patch.object(health.settings, 'get', return_value='20'):
            self.assertEqual(health.disk_problem(), '')


if __name__ == '__main__':
    unittest.main()
