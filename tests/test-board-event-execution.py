#!/usr/bin/env python3
"""Board events in the job ledger: handlers, the bounded path of an event, answers and repairs.

Jobs are finished through the ledger as the dispatcher or the session records them; one test runs
the real dispatcher service with the fake CLI.
"""
from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import settings
import board_ledger
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import board_event_execution as execution
import board_dispatcher_service as service

fixtures = execution.module('execution_fixtures', '../tests/test-board-dispatcher.py')


class EventTest(unittest.TestCase):
    def setUp(self):
        capacity = patch.object(execution.settings, 'get', wraps=execution.settings.get)
        configured = execution.settings.get
        self.repair_executor = 'coordinator'
        capacity.start().side_effect = lambda key: (self.repair_executor if key == 'INTERNAL_REPAIR_EXECUTOR'
                                                    else '2' if key == 'AGENT_CONCURRENCY' else configured(key))
        self.addCleanup(capacity.stop)
        # the handlers of events the main session takes by default are exercised here
        kinds = patch.object(execution.settings, 'get_list', wraps=execution.settings.get_list)
        listed = execution.settings.get_list
        kinds.start().side_effect = lambda key: [] if key == 'SESSION_EVENT_KINDS' else listed(key)
        self.addCleanup(kinds.stop)
        self.temp = tempfile.TemporaryDirectory(dir=TEST_ROOT, prefix='event-execution-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.spec, self.fake, self.config, _ = fixtures.setup(self.root)
        self.queue = self.root / 'queue'
        (self.queue / 'evidence').mkdir(parents=True)
        self.events = self.queue / 'review-events.jsonl'
        self.events.write_text('')
        self.watch = self.queue / 'evidence/events-watch.json'
        self.watch.write_text('{"seen": 0}\n')
        self.board()
        self.env = dict(os.environ, PACKBOAT_CONFIG=str(self.config))

    # fixtures

    def append(self, **event):
        with self.events.open('a') as stream:
            stream.write(json.dumps(event) + '\n')
        return event

    def reply(self, bug=123, package='sample'):
        event = dict(kind='bug-reply', package=package, bug=bug, text='Explicit reply', close=None, user='lav')
        path = self.queue / 'evidence/bug-fix.json'
        entries = json.loads(path.read_text()) if path.exists() else {}
        entries[str(bug)] = {'package': package, 'reply': {'status': 'requested', **{k: event[k] for k in ('text', 'close', 'user')}}}
        path.write_text(json.dumps(entries))
        return self.append(**event)

    def board(self, decisions=(), tasks=()):
        (self.queue / 'review-board.json').write_text(json.dumps({'decisions': list(decisions), 'tasks': list(tasks)}))

    def decisions(self):
        return json.loads((self.queue / 'review-board.json').read_text()).get('decisions', [])

    def answer(self, ident, text, answer_text=None):
        board = json.loads((self.queue / 'review-board.json').read_text())
        decision = next(d for d in board['decisions'] if d['id'] == ident)
        decision.update(answer=text, **({'answer_text': answer_text} if answer_text else {}))
        (self.queue / 'review-board.json').write_text(json.dumps(board))

    def tick(self):
        execution.tick(self.queue)
        return self.rows()

    def rows(self):
        with board_ledger.snapshot(self.queue) as view:
            return sorted(view.events(), key=lambda r: r['line'])

    def row(self, line=1):
        return next(r for r in self.rows() if r['line'] == line)

    def job(self, ident):
        with board_ledger.snapshot(self.queue) as view:
            return view.job(ident)

    def finish(self, ident, state, summary='', next_action='', executor='codex-cli'):
        """The worker of IDENT finished as the dispatcher (or the session) records it."""
        with board_ledger.ledger(self.queue) as tx:
            board_ledger.transition(tx, ident, 'queued', 'claimed', executor=executor)
            board_ledger.transition(tx, ident, 'claimed', 'running')
            board_ledger.transition(tx, ident, 'running', state, result={
                'status': state, 'summary': summary, 'next_action': next_action})

    def diagnosis(self, safe, owner='internal', reason='checked'):
        return json.dumps({'safe_to_resume': safe, 'reason': reason, 'intervention': 'fix it',
                           'intervention_owner': owner, 'evidence': ['looked at the trace']})

    def started(self):
        """A bug reply event whose first job is queued."""
        self.reply()
        execution.enable(self.queue, True)
        row = self.tick()[0]
        self.assertEqual((row['state'], row['step']), ('running', 'exec'))
        return row

    # handlers

    def upstream_request(self):
        fix = {'package': 'example', 'title': 'Fix compiler error', 'project': 'https://example.org',
               'bugs': [], 'status': 'pr-requested', 'patch': 'fix.patch'}
        self.board(tasks=[{'task': 123, 'upstream': [fix]}])
        return {'sha256': 'a' * 64, 'line': 1, 'job_id': 'upstream-example',
                'event': dict(kind='upstream-pr', task=123, index=0, user='operator', pr=None,
                              **{k: fix[k] for k in ('title', 'project', 'bugs')})}

    def test_upstream_request_has_only_explicit_pr_authority(self):
        record = self.upstream_request()
        contract = fixtures.dispatcher.contract(execution.make_contract(self.queue, record))
        self.assertEqual(contract['authorized_actions'], ['upstream-pr'])
        self.assertEqual(contract['packages'], ['example'])
        self.assertIn('docs/upstream-pr-task.md', contract['prompt'])

    def test_upstream_rejects_missing_authority_changed_entry_and_existing_pr(self):
        for key, value in [('user', None), ('index', -1), ('index', True),
                           ('title', 'Different patch'), ('project', 'Different project'),
                           ('pr', 'https://example.org/pull/1')]:
            with self.subTest(key=key):
                record = self.upstream_request()
                record['event'][key] = value
                with self.assertRaises(ValueError):
                    execution.make_contract(self.queue, record)

    def test_request_authority_ignores_only_scheduling_reservations(self):
        event = self.reply()
        record = {'event': event, 'job_id': 'source', 'sha256': 'a' * 64, 'line': 1}
        with board_ledger.ledger(self.queue) as tx:
            board_ledger.register(tx, {'id': 'own-repair', 'packages': ['sample']})
        with self.assertRaises(execution.PackageReserved):
            execution.make_contract(self.queue, record)
        self.assertEqual(execution.make_contract(self.queue, record, check_reservations=False)['packages'], ['sample'])
        (self.queue / 'evidence/bug-fix.json').write_text('{}')
        with self.assertRaises(ValueError):
            execution.make_contract(self.queue, record, check_reservations=False)

    def test_multi_package_card_uses_only_configured_single_source_checkout(self):
        checkout = self.root / 'sample'
        checkout.mkdir()
        event = {'kind': 'rework', 'task': 12, 'text': 'Fix condition', 'user': 'lav'}
        self.append(**event)
        self.board(tasks=[{'task': 12, 'history': ['sample', 'sample-lib'], 'dirs': [str(checkout)]}])
        record = {'event': event, 'job_id': 'source-check', 'sha256': 'a' * 64, 'line': 1}
        with patch.object(execution.settings, 'package_dir', return_value=checkout):
            self.assertEqual(execution.make_contract(self.queue, record)['packages'], ['sample'])
        with patch.object(execution.settings, 'package_dir', return_value=self.root / 'elsewhere'):
            with self.assertRaisesRegex(ValueError, 'unambiguous'):
                execution.make_contract(self.queue, record)

    def test_rework_of_a_task_without_card_takes_its_girar_package(self):
        checkout = self.root / 'sample'
        checkout.mkdir()
        event = {'kind': 'rework', 'task': 13, 'text': 'Recheck', 'user': 'lav'}
        self.append(**event)
        self.board(tasks=[])
        record = {'event': event, 'job_id': 'no-card', 'sha256': 'a' * 64, 'line': 1}
        items = [{'pkgname': 'sample', 'type': 'repo'}]
        with patch('girar_tasks.task_info', return_value={'items': items}), \
                patch.object(execution.settings, 'package_dir', return_value=checkout):
            self.assertEqual(execution.make_contract(self.queue, record)['packages'], ['sample'])
        with patch('girar_tasks.task_info', return_value={'items': items + [{'pkgname': 'other', 'type': 'repo'}]}):
            self.assertEqual(execution.rework_names(self.queue, event), ['sample', 'other'])

    def test_session_event_kinds_go_to_the_session(self):
        self.reply()
        execution.enable(self.queue, True)
        with patch.object(execution.settings, 'get_list', return_value=['bug-reply']):
            row = self.tick()[0]
        self.assertEqual((row['state'], row['jobs']), ('session', []))

    def test_reply_authority_and_scope(self):
        self.started()
        contract = self.job(execution.exec_id(self.row()['sha']))['contract']
        self.assertEqual(contract['authorized_actions'], ['bug-reply'])
        self.assertIn('never retry a mutation', contract['prompt'])
        self.assertEqual(contract['sandbox'], 'workspace-write')

    def test_package_contract_workspace_and_prompt(self):
        self.append(kind='ftbfs-fix', package='sample', user='lav', text='fix', evr='1-alt1')
        (self.queue / 'evidence/ftbfs-fix.json').write_text(json.dumps({
            'sample': {'status': 'requested', 'user': 'lav', 'text': 'fix', 'evr': '1-alt1'}}))
        execution.enable(self.queue, True)
        with patch.object(execution.settings, 'package_dir', return_value=Path(self.spec['cwd'])):
            row = self.tick()[0]
        contract = self.job(row['jobs'][0])['contract']
        self.assertEqual(contract['cwd'], self.spec['cwd'])
        self.assertEqual(contract['authorized_actions'], ['package-build'])
        self.assertIn('Никогда `gita commit` и `rpmbs -G`', contract['prompt'])
        self.assertIn('--source-event ' + row['sha'], contract['prompt'])
        self.assertIn('**Указание пользователя:** «fix»', contract['prompt'])
        self.assertEqual(contract['reasoning_effort'], 'high')

    def test_rework_prompt_resends_into_same_task(self):
        record = {'sha256': 'a' * 64, 'line': 7, 'job_id': 'event-exec-x'}
        event = {'kind': 'rework', 'task': 438178, 'package': 'sample', 'text': 'drop patch', 'user': 'lav'}
        prompt, scope = execution.worker_prompts.package_prompt(
            'rework', 'sample', event, record, self.queue, Path('/repo'), 'update')
        self.assertIn('`rpmbs -B -a 438178 -F`', prompt)
        self.assertIn('Для src.rpm используй `rpmbs -B -a 438178 -S`', prompt)
        self.assertIn('`gita run --test-only 438178`', prompt)
        self.assertNotIn('rpmbs -B -u', prompt)
        self.assertIn('git merge-base --is-ancestor gear/sisyphus HEAD', prompt)
        self.assertIn('пропусти `gpull -r gear` и продолжай работу', prompt)
        self.assertIn('--task 438178', prompt)

    def test_free_text_answer_is_a_package_instruction(self):
        event = {'kind': 'decision', 'id': 'check-order-96-result', 'title': 'sample: результат',
                 'answer': 'свой ответ', 'text': 'Сделай NMU', 'packages': ['sample'], 'user': 'lav'}
        decision = {'id': 'check-order-96-result', 'answer': 'свой ответ', 'answer_text': 'Сделай NMU',
                    'source_job': 'research', 'packages': ['sample']}
        self.board([decision])
        record = {'event': event, 'sha256': 'a' * 64, 'line': 3, 'job_id': 'event-exec-x'}
        with patch.object(execution.settings, 'package_dir', return_value=Path(self.spec['cwd'])):
            contract = execution.make_contract(self.queue, record)
        self.assertEqual(contract['packages'], ['sample'])
        self.assertIn('«Сделай NMU»', contract['prompt'])
        for bad in ({'id': 'blocker-x'}, {'text': ''}, {'packages': ['a', 'b']}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                execution.make_contract(self.queue, dict(record, event=dict(event, **bad)))

    # the path of an event

    def test_done_job_closes_the_event_and_an_idle_tick_writes_nothing(self):
        row = self.started()
        self.assertEqual(self.job(row['jobs'][0])['event'], row['sha'])
        ledger_file = self.queue / 'jobs.json'
        before = ledger_file.stat().st_mtime_ns
        self.tick()
        self.assertEqual(ledger_file.stat().st_mtime_ns, before)
        self.finish(row['jobs'][0], 'done', 'Ответ отправлен')
        row = self.tick()[0]
        self.assertEqual((row['state'], row['reason']), ('done', 'Ответ отправлен'))
        self.assertFalse(execution.pending(self.events.read_text().strip(), 1, 0, {
            r['sha256']: r for r in execution.projection(self.queue)['records']}))

    def test_compact_projection_keeps_event_state_without_reading_usage(self):
        self.started()
        full = execution.projection(self.queue)
        with patch.object(execution, 'journal_usage', side_effect=AssertionError('unexpected journal read')):
            compact = execution.projection(self.queue, include_usage=False)
        self.assertTrue(full['records'])
        self.assertEqual(compact['records'], [
            {key: value for key, value in row.items() if key not in ('usage', 'usage_source')}
            for row in full['records']
        ])

    def test_checkout_preparation_failure_is_a_repair_not_a_question(self):
        row = self.started()
        self.finish(row['jobs'][0], 'failed', 'worker exit 127: ' + execution.CHECKOUT_FAILED + ': Uncommitted')
        row = self.tick()[0]
        self.assertEqual((row['state'], row['budget']['diagnostics']), ('repair', 0))
        self.assertEqual(self.decisions(), [])

    def test_approved_action_outside_the_contract_goes_to_the_session(self):
        """An approved upstream message the worker may not send is the session's work, not a new question."""
        row = self.started()
        self.finish(row['jobs'][0], 'needs-input', 'patch ready, sending is not in the contract',
                    execution.SESSION_ACTION + ' send the OpenMP patch to the SourceForge tracker')
        row = self.tick()[0]
        self.assertEqual(row['state'], 'session')
        self.assertIn('SourceForge', row['reason'])
        self.assertEqual(self.decisions(), [])

    SIGNING = execution.gpg_cache.MARKER + ' {"dir": "/pkg/sample", "task": 123, "command": "rpmbs -B -u"}'

    def gpg(self, cached):
        """The signing cache as the check would see it (GPG_SIGN_CHECK is off in the test config)."""
        return patch.object(execution.gpg_cache, 'refresh', return_value={'cached': cached})

    def test_signing_failure_waits_without_question_and_resumes_when_cached(self):
        row = self.started()
        job = row['jobs'][0]
        directory = self.queue / 'evidence/cli-jobs' / job
        directory.mkdir(parents=True, exist_ok=True)
        (directory / 'state.json').write_text(json.dumps({'thread_id': 'gpg-thread'}))
        self.finish(job, 'needs-input', 'Собрано и проверено, отправка упала на подписи', self.SIGNING)
        with self.gpg(False):
            row = self.tick()[0]
            self.assertEqual(row['state'], 'waiting-gpg')
            self.assertEqual((row['gpg']['job'], row['gpg']['command'], row['gpg']['task']), (job, 'rpmbs -B -u', '123'))
            self.assertEqual(self.tick()[0]['state'], 'waiting-gpg')  # not cached: it keeps waiting
        self.assertEqual(self.decisions(), [])  # no «выполни rpmbs -G» question
        self.assertEqual(row['budget'], {'diagnostics': 0, 'resumes': 0, 'granted': 0})
        record = next(r for r in execution.projection(self.queue)['records'] if r['line'] == 1)
        self.assertEqual(record['triage']['status'], 'waiting-gpg')
        self.assertFalse(execution.pending(self.events.read_text().strip(), 1, 0, {record['sha256']: record}))
        with self.gpg(True):
            row = self.tick()[0]
        self.assertEqual((row['state'], row['step']), ('running', 'resume'))
        self.assertEqual(row['budget'], {'diagnostics': 0, 'resumes': 0, 'granted': 0})  # nothing spent
        self.assertNotIn('gpg_resume', row)
        resumed = self.job(row['jobs'][-1])
        self.assertEqual(resumed['session']['thread'], 'gpg-thread')
        self.assertIn('passphrase is cached now', resumed['session']['prompt'])
        self.assertIn('`rpmbs -B -u`', resumed['contract']['prompt'])
        self.finish(row['jobs'][-1], 'done', 'Отправлено в задачу 123')
        self.assertEqual(self.tick()[0]['state'], 'done')

    def test_blocked_on_signing_also_waits_and_retry_sends_again(self):
        row = self.started()
        self.finish(row['jobs'][0], 'blocked', 'not ready for batch signing', self.SIGNING)
        with self.gpg(None):
            self.assertEqual(self.tick()[0]['state'], 'waiting-gpg')
            execution.retry(self.queue, '1')
            row = self.tick()[0]
        self.assertEqual((row['state'], row['step']), ('running', 'resume'))
        self.assertIn('passphrase is cached now', self.job(row['jobs'][-1])['contract']['prompt'])

    def test_signing_resume_that_cannot_start_is_not_settled_silently(self):
        """Once cached, a resume whose request looks superseded goes to repair (on the board), not linked."""
        row = self.started()
        self.finish(row['jobs'][0], 'needs-input', 'Отправка упала на подписи', self.SIGNING)
        with self.gpg(False):
            self.assertEqual(self.tick()[0]['state'], 'waiting-gpg')
        with self.gpg(True), patch.object(execution, 'make_contract',
                                          side_effect=ValueError('Build order superseded or no longer actionable')):
            row = self.tick()[0]
        self.assertEqual(row['state'], 'repair')
        self.assertIn('Подпись закеширована', row['reason'])

    def test_signing_wait_of_a_direct_job_resumes_its_contract(self):
        """A job the session queued itself reports agent-result: the line waits for the signature, not the session."""
        execution.enable(self.queue, True)
        contract = dict(self.spec, id='direct-gpg', packages=['sample'], prompt='Original task.')
        directory = self.queue / 'evidence/cli-jobs/direct-gpg'
        directory.mkdir(parents=True)
        (directory / 'job.json').write_text(json.dumps({'contract': contract}))
        (directory / 'state.json').write_text(json.dumps({'thread_id': 'direct-thread'}))
        with board_ledger.ledger(self.queue) as tx:
            board_ledger.enqueue(tx, {'id': 'direct-gpg', 'description': 'Direct', 'packages': ['sample']})
        self.finish('direct-gpg', 'needs-input', 'Отправка упала на подписи', self.SIGNING)
        self.append(kind='agent-result', task=None, job='direct-gpg', description='Direct', packages=['sample'],
                    status='needs-input', summary='Отправка упала на подписи', next_action=self.SIGNING)
        with self.gpg(False):
            row = self.tick()[0]
        self.assertEqual((row['state'], row['gpg']['job'], row['packages']), ('waiting-gpg', 'direct-gpg', ['sample']))
        with self.gpg(True):
            row = self.tick()[0]
        self.assertEqual((row['state'], row['step']), ('running', 'resume'))
        job = self.job(row['jobs'][-1])
        self.assertIn('после подписи', job['description'])
        self.assertIn('Original task.', job['contract']['prompt'])
        self.assertEqual(job['session']['thread'], 'direct-thread')

    def direct_package_failure(self, action='package-build'):
        self.repair_executor = 'agent'
        execution.enable(self.queue, True)
        spec = dict(self.spec, id='direct', packages=['sample'], sandbox='workspace-write',
                    authorized_actions=[action])
        directory = self.queue / 'evidence/cli-jobs/direct'
        directory.mkdir(parents=True)
        (directory / 'job.json').write_text(json.dumps({'contract': spec}))
        with board_ledger.ledger(self.queue) as tx:
            board_ledger.enqueue(tx, {'id': 'direct', 'description': 'Direct', 'packages': ['sample']})
        self.finish('direct', 'blocked', 'check failed')
        return self.append(kind='agent-result', job='direct', packages=['sample'], status='blocked',
                           summary='check failed', next_action='')

    def test_failed_direct_package_job_diagnosed_once_before_resume(self):
        event = self.direct_package_failure()
        self.append(**event, at='again')
        row, duplicate = self.tick()
        self.assertEqual(duplicate['state'], 'session')
        self.assertEqual(row['step'], 'diagnose')
        self.assertEqual(execution.attempt(row), 'direct')
        self.finish(row['jobs'][-1], 'done', 'verified', self.diagnosis(True))
        row = self.tick()[0]
        self.assertEqual(row['step'], 'resume')
        job = self.job(row['jobs'][-1])
        self.assertEqual(job['contract']['authorized_actions'], ['package-build'])
        self.assertIn(self.spec['prompt'], job['contract']['prompt'])

    def stalled_package(self):
        self.direct_package_failure()
        self.finish(self.tick()[0]['jobs'][-1], 'done', 'ok', self.diagnosis(True))
        ident = self.tick()[0]['jobs'][-1]
        self.saved = self.queue / 'evidence/cli-jobs' / ident / 'job.json'
        self.saved.parent.mkdir(parents=True)
        self.saved.write_text(json.dumps({'contract': self.job(ident)['contract']}))
        self.finish(ident, 'blocked', 'worker stopped')
        self.assertEqual(self.tick()[0]['state'], 'repair')
        (self.queue / 'queue-owner.json').write_text('{"owner":"dispatcher"}')
        self.watch.write_text(json.dumps({'heartbeat': execution.now()}))

    def offline(self):
        from datetime import datetime, timedelta, timezone
        clock = patch.object(execution, 'now', return_value=(
            datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat())
        clock.start()
        self.addCleanup(clock.stop)

    def test_offline_fallback_once_after_verified_diagnosis(self):
        self.stalled_package()
        self.assertEqual(self.tick()[0]['state'], 'repair')
        self.offline()
        row = self.tick()[0]
        ident = row['fallback_job']
        spec = self.job(ident)['contract']
        self.assertEqual(spec['model'], 'gpt-6-astra')
        self.assertFalse(spec.get('authorized_actions'))
        self.assertEqual(self.tick()[0]['jobs'], row['jobs'])
        self.finish(ident, 'done', 'safe', self.diagnosis(True))
        row = self.tick()[0]
        resume = row['fallback_resume']
        spec = self.job(resume)['contract']
        self.assertEqual(spec['authorized_actions'], ['package-build'])
        self.assertEqual(spec['model'], 'gpt-6-astra')
        self.assertEqual(row['budget']['resumes'], 1)
        self.assertEqual(self.tick()[0]['jobs'], row['jobs'])
        self.finish(resume, 'failed', 'still broken')
        self.assertEqual(self.tick()[0]['state'], 'repair')
        self.assertEqual(self.tick()[0]['jobs'], row['jobs'])

    def test_offline_fallback_requires_matching_contract_and_no_question(self):
        self.stalled_package()
        self.offline()
        self.board([{'id': 'wait', 'packages': ['sample']}])
        self.assertEqual(self.tick()[0]['state'], 'repair')
        self.board()
        self.saved.write_text('{}')
        self.assertEqual(self.tick()[0]['state'], 'repair')

    def test_offline_fallback_requires_verified_safe_result(self):
        self.stalled_package()
        self.offline()
        ident = self.tick()[0]['fallback_job']
        self.finish(ident, 'done', 'unknown', self.diagnosis(False))
        self.assertEqual(self.tick()[0]['state'], 'repair')
        self.assertEqual(self.tick()[0]['jobs'][-1], ident)

    def test_fallback_does_not_run_on_busy_package_or_in_coordinator_mode(self):
        self.stalled_package()
        self.offline()
        with patch.object(execution, 'reserved', return_value={'sample'}):
            self.assertEqual(self.tick()[0]['state'], 'repair')
        self.repair_executor = 'coordinator'
        self.assertEqual(self.tick()[0]['state'], 'repair')

    def test_fallback_checks_event_age_and_disable_switch(self):
        self.stalled_package()
        self.watch.write_text('{"heartbeat":"2020-01-01T00:00:00Z"}')
        self.assertEqual(self.tick()[0]['state'], 'repair')
        self.offline()
        with patch.object(execution.settings, 'get', return_value='0'):
            self.assertIsNone(execution.fallback_cutoff(self.queue))

    def test_fallback_ignores_publication_contract(self):
        self.stalled_package()
        self.offline()
        saved = json.loads(self.saved.read_text())
        saved['contract']['authorized_actions'] = ['upstream-pr']
        self.saved.write_text(json.dumps(saved))
        self.assertEqual(self.tick()[0]['state'], 'repair')

    def test_returning_coordinator_cancels_queued_fallback(self):
        self.stalled_package()
        self.offline()
        ident = self.tick()[0]['fallback_job']
        self.watch.write_text(json.dumps({'heartbeat': execution.now()}))
        self.assertEqual(self.tick()[0]['state'], 'repair')
        self.assertEqual(self.job(ident)['state'], 'dropped')

    def test_no_fallback_with_live_coordinator_or_manual_queue(self):
        self.stalled_package()
        self.offline()
        for watch in ({}, {'heartbeat': 'invalid'}, {'heartbeat': execution.now()}):
            self.watch.write_text(json.dumps(watch))
            self.assertEqual(self.tick()[0]['state'], 'repair')
        self.watch.write_text(json.dumps({'heartbeat': board_ledger.now()}))
        (self.queue / 'queue-owner.json').write_text('{"owner":"agent"}')
        self.assertEqual(self.tick()[0]['state'], 'repair')

    def test_fallback_rechecks_question_before_continuation(self):
        self.stalled_package()
        self.offline()
        ident = self.tick()[0]['fallback_job']
        self.finish(ident, 'done', 'safe', self.diagnosis(True))
        self.board([{'id': 'wait', 'packages': ['sample']}])
        self.assertEqual(self.tick()[0]['state'], 'repair')

    def test_direct_publication_failure_is_never_replayed(self):
        self.direct_package_failure('upstream-pr')
        self.assertEqual(self.tick()[0]['state'], 'session')

    def test_busy_package_keeps_internal_repair_pending(self):
        self.internal_fault()
        with patch.object(execution, 'reserved', return_value={'sample'}):
            self.assertEqual(self.tick()[0]['state'], 'repair')
        self.assertEqual(self.tick()[0]['step'], 'repair')

    def test_plain_agent_result_still_goes_to_the_session(self):
        execution.enable(self.queue, True)
        self.append(kind='agent-result', task=None, job='direct-x', description='Direct', packages=['sample'],
                    status='needs-input', summary='Вопрос на доске', next_action='sample-q')
        with self.gpg(True):
            self.assertEqual(self.tick()[0]['state'], 'session')

    def test_failure_gets_one_diagnostic_one_resume_then_repair(self):
        row = self.started()
        self.finish(row['jobs'][0], 'blocked', 'lavtomate refused')
        row = self.tick()[0]
        diagnose = row['jobs'][-1]
        self.assertEqual((row['state'], row['step']), ('running', 'diagnose'))
        self.assertTrue(diagnose.startswith('event-diagnose-'))
        self.assertIn('board-blocker.md', self.job(diagnose)['contract']['role_file'])
        self.finish(diagnose, 'done', 'checked', self.diagnosis(True))
        row = self.tick()[0]
        resume = row['jobs'][-1]
        self.assertEqual((row['state'], row['step'], row['budget']['resumes']), ('running', 'resume', 1))
        self.assertIn('This continues the request', self.job(resume)['contract']['prompt'])
        self.finish(resume, 'failed', 'again')
        row = self.tick()[0]
        # no third model run, and no empty «done - continue» question to the user: the main session repairs
        self.assertEqual(row['state'], 'repair')
        self.assertIn('again', row['reason'])
        self.assertEqual(self.decisions(), [])
        self.assertEqual(len(row['jobs']), 3)

    def test_external_wait_is_deferred_not_repaired(self):
        row = self.started()
        self.finish(row['jobs'][0], 'blocked', 'waits for #437587')
        self.tick()
        self.finish(self.row()['jobs'][-1], 'done', 'checked', self.diagnosis(False, 'external', 'task not committed'))
        row = self.tick()[0]
        self.assertEqual(row['state'], 'deferred')
        self.assertIn('fix it', row['reason'])
        self.assertEqual(self.decisions(), [])

    def test_free_answer_buys_one_diagnostic_and_its_resume(self):
        row = self.started()
        self.finish(row['jobs'][0], 'failed', 'broken')
        self.tick()
        self.finish(self.row()['jobs'][-1], 'done', 'checked', self.diagnosis(False, 'user', 'needs a choice'))
        row = self.tick()[0]
        self.assertEqual(row['state'], 'waiting-human')
        question = self.decisions()[-1]
        self.assertIn('needs a choice', question['text'])
        self.answer(question['id'], 'свой ответ', 'Используй ветку p11')
        row = self.tick()[0]
        self.assertEqual((row['step'], row['budget']), ('diagnose', {'diagnostics': 2, 'resumes': 0, 'granted': 1}))
        self.assertIn('Используй ветку p11', self.job(row['jobs'][-1])['contract']['prompt'])
        self.finish(row['jobs'][-1], 'done', 'checked', self.diagnosis(True))
        row = self.tick()[0]
        self.assertEqual((row['step'], row['budget']['resumes']), ('resume', 0))  # the answer authorized it

    def test_answer_preserves_bumped_priority_across_repeated_questions(self):
        row = self.started()
        with board_ledger.ledger(self.queue) as tx:
            board_ledger.enqueue(tx, {'id': 'ordinary'})
            board_ledger.update_job(tx, row['jobs'][-1], priority=board_ledger.top_priority(tx) + 1)
            board_ledger.enqueue(tx, {'id': 'newer-first'}, first=True)
        for question in ('first-q', 'second-q'):
            job = row['jobs'][-1]
            self.board([{'id': question, 'source_event': row['sha'], 'source_job': job}])
            self.finish(job, 'needs-input', 'Waiting for an answer')
            self.tick()
            self.answer(question, 'Continue')
            row = self.tick()[0]
            with board_ledger.snapshot(self.queue) as view:
                self.assertEqual([j['id'] for j in board_ledger.queued(view)],
                                 ['newer-first', row['jobs'][-1], 'ordinary'])

    def test_worker_question_is_adopted_and_its_answer_resumes(self):
        row = self.started()
        job = row['jobs'][0]
        self.board([{'id': 'sample-acl', 'title': 'NMU?', 'source_event': row['sha'], 'source_job': job}])
        self.finish(job, 'needs-input', 'Нужен ответ про NMU')
        row = self.tick()[0]
        self.assertEqual((row['state'], row['decision_id']), ('waiting-human', 'sample-acl'))
        self.assertEqual(len(self.decisions()), 1)  # no second question
        self.tick()
        self.answer('sample-acl', 'NMU')
        row = self.tick()[0]
        self.assertEqual((row['state'], row['step']), ('running', 'resume'))
        self.tick()
        self.assertEqual(self.row()['answers'], ['sample-acl'])
        self.assertEqual(self.job(row['jobs'][-1])['priority'], 0)

    def test_answer_missing_from_the_board_is_taken_from_the_journal(self):
        """The answered question left the board (archive move) before the tick: the event journal has it."""
        row = self.started()
        job = row['jobs'][0]
        self.board([{'id': 'sample-acl', 'title': 'NMU?', 'source_event': row['sha'], 'source_job': job}])
        self.finish(job, 'needs-input', 'Нужен ответ про NMU')
        self.tick()
        self.board([])
        self.append(kind='decision', id='sample-acl', answer='NMU', text='', user='lav')
        row = next(r for r in self.tick() if r['line'] == 1)
        self.assertEqual((row['state'], row['step']), ('running', 'resume'))

    def test_answer_to_a_direct_job_question_resumes_that_job(self):
        """A job the session queued itself asked on the board: the answer queues its contract again."""
        execution.enable(self.queue, True)
        contract = dict(self.spec, id='direct-1', packages=['sample'], prompt='Original task.')
        directory = self.queue / 'evidence/cli-jobs/direct-1'
        directory.mkdir(parents=True)
        (directory / 'job.json').write_text(json.dumps({'contract': contract}))
        with board_ledger.ledger(self.queue) as tx:
            board_ledger.enqueue(tx, {'id': 'direct-1', 'description': 'Direct', 'packages': ['sample']}, first=True)
        self.finish('direct-1', 'needs-input', 'Вопрос на доске')
        self.board([{'id': 'direct-q', 'title': 'Как быть?', 'packages': ['sample'], 'source_job': 'direct-1',
                     'answer': 'Так'}])
        self.append(kind='decision', id='direct-q', answer='Так', text='', packages=['sample'], user='lav')
        row = self.tick()[0]
        self.assertEqual(row['state'], 'running')
        job = self.job(row['jobs'][-1])
        self.assertNotEqual(job['id'], 'direct-1')
        self.assertEqual(job['priority'], 1)
        self.assertIn('по ответу «Так»', job['description'])
        prompt = json.dumps(job, ensure_ascii=False)
        self.assertIn('Original task.', prompt)
        self.assertIn('The user answered its board question direct-q', prompt)
        self.assertNotIn('session', job)  # direct-1 left no Codex thread to continue

    def test_answer_to_a_direct_job_question_continues_its_codex_session(self):
        execution.enable(self.queue, True)
        contract = dict(self.spec, id='direct-2', packages=['sample'], prompt='Original task.')
        directory = self.queue / 'evidence/cli-jobs/direct-2'
        directory.mkdir(parents=True)
        (directory / 'job.json').write_text(json.dumps({'contract': contract}))
        with board_ledger.ledger(self.queue) as tx:
            board_ledger.enqueue(tx, {'id': 'direct-2', 'description': 'Direct', 'packages': ['sample']})
        self.finish('direct-2', 'needs-input', 'Вопрос на доске')
        state = json.loads((directory / 'state.json').read_text()) if (directory / 'state.json').exists() else {}
        (directory / 'state.json').write_text(json.dumps(dict(state, thread_id='abc')))
        self.board([{'id': 'direct-q2', 'title': 'Как быть?', 'packages': ['sample'], 'source_job': 'direct-2',
                     'answer': 'Так'}])
        self.append(kind='decision', id='direct-q2', answer='Так', text='Подробнее', packages=['sample'], user='lav')
        job = self.job(self.tick()[0]['jobs'][-1])
        self.assertEqual(job['session']['thread'], 'abc')
        self.assertEqual(job['session']['from'], 'direct-2')
        self.assertIn('Так — Подробнее', job['session']['prompt'])

    def test_answer_to_a_pruned_job_question_reads_its_evidence(self):
        execution.enable(self.queue, True)
        directory = self.queue / 'evidence/cli-jobs/direct-3'
        directory.mkdir(parents=True)
        (directory / 'job.json').write_text(json.dumps({'contract': dict(self.spec, id='direct-3', packages=['sample'])}))
        (directory / 'state.json').write_text(json.dumps({'status': 'needs-input', 'thread_id': 'def'}))
        self.board([{'id': 'direct-q3', 'title': 'Как?', 'packages': ['sample'], 'source_job': 'direct-3', 'answer': 'Так'}])
        self.append(kind='decision', id='direct-q3', answer='Так', text='', packages=['sample'], user='lav')
        job = self.job(self.tick()[0]['jobs'][-1])
        self.assertIn('по ответу «Так»', job['description'])
        self.assertEqual(job['session']['thread'], 'def')

    def test_worker_waiting_for_an_existing_card_question_asks_nothing_new(self):
        """The worker names a question another job put on the card: the event waits for it."""
        row = self.started()
        job = row['jobs'][0]
        self.board([{'id': 'sample-check-r1', 'title': 'Проверка', 'task': 4242, 'packages': ['sample']}])
        self.finish(job, 'needs-input', 'Ждёт ручной проверки', 'Ответьте на карточку `sample-check-r1`')
        row = self.tick()[0]
        self.assertEqual((row['state'], row['decision_id']), ('waiting-human', 'sample-check-r1'))
        self.assertEqual(len(self.decisions()), 1)  # no «Нужен ответ» question
        self.answer('sample-check-r1', 'Проверено')
        row = self.tick()[0]
        self.assertEqual((row['state'], row['step']), ('running', 'resume'))

    def internal_fault(self):
        original = self.started()['jobs'][0]
        self.finish(original, 'blocked', 'internal error')
        self.finish(self.tick()[0]['jobs'][-1], 'blocked', 'checked', self.diagnosis(False))
        self.assertEqual(self.tick()[0]['state'], 'repair')
        self.repair_executor = 'agent'
        return original

    def test_repair_backlog_waits_for_question_and_requires_independent_verification(self):
        original = self.internal_fault()
        self.board([{'id': 'choice', 'packages': ['sample']}])
        self.assertEqual(self.tick()[0]['state'], 'repair')
        self.answer('choice', 'resolved')
        row = self.tick()[0]
        self.assertEqual(row['step'], 'repair')
        repair = row['jobs'][-1]
        spec = self.job(repair)['contract']
        self.assertNotIn('authorized_actions', spec)
        self.assertTrue(spec['role_file'].endswith('/board-internal-repair.md'))
        self.assertEqual(self.tick()[0]['jobs'], row['jobs'])
        self.finish(repair, 'done', 'fixed', self.diagnosis(True))
        row = self.tick()[0]
        self.assertEqual(row['step'], 'diagnose')
        self.assertEqual(execution.attempt(row), original)
        verify = self.job(row['jobs'][-1])['contract']
        self.assertIn(repair, verify['prompt'])
        self.assertEqual(verify['diagnostic_source']['job_id'], original)
        self.finish(row['jobs'][-1], 'done', 'verified', self.diagnosis(True))
        row = self.tick()[0]
        self.assertEqual((row['step'], row['budget']['resumes']), ('resume', 1))
        self.finish(row['jobs'][-1], 'failed', 'still broken')
        self.assertEqual(self.tick()[0]['state'], 'repair')
        self.assertEqual(self.tick()[0]['jobs'], row['jobs'])

    def test_repair_does_not_loop_or_continue_without_proof(self):
        self.internal_fault()
        row = self.tick()[0]
        self.finish(row['jobs'][-1], 'done', 'no evidence')
        self.assertEqual(self.tick()[0]['state'], 'repair')
        self.assertEqual(self.tick()[0]['jobs'], row['jobs'])

    def test_repair_negative_verification_stays_visible(self):
        self.internal_fault()
        self.finish(self.tick()[0]['jobs'][-1], 'done', 'fixed', self.diagnosis(True))
        row = self.tick()[0]
        self.finish(row['jobs'][-1], 'blocked', 'unsafe', self.diagnosis(False))
        self.assertEqual(self.tick()[0]['state'], 'repair')
        self.assertEqual(self.tick()[0]['jobs'], row['jobs'])

    def test_internal_fault_waits_for_the_session_and_retry_resumes(self):
        row = self.started()
        self.finish(row['jobs'][0], 'blocked', 'sandbox denied lavtomate')
        self.tick()
        self.finish(self.row()['jobs'][-1], 'done', 'checked', self.diagnosis(False, 'internal', 'approvals unavailable'))
        row = self.tick()[0]
        self.assertEqual((row['state'], row['reason']), ('repair', 'approvals unavailable'))
        records = {r['sha256']: r for r in execution.projection(self.queue)['records']}
        self.assertTrue(execution.pending(self.events.read_text().strip(), 1, 100, records))
        waiter = execution.module('execution_waiter', 'board-events.py')
        found = waiter.events(self.queue, 100)
        self.assertEqual(found[0][1]['execution']['state'], 'repair')
        execution.retry(self.queue, '1', note='lavtomate approvals fixed')
        row = self.tick()[0]
        self.assertEqual((row['state'], row['step']), ('running', 'resume'))
        self.assertIn('lavtomate approvals fixed', self.job(row['jobs'][-1])['contract']['prompt'])
        with self.assertRaisesRegex(ValueError, 'running'):
            execution.close(self.queue, row['sha'][:12], 'done by hand')

    def test_close_finishes_and_closes_the_open_question(self):
        row = self.started()
        self.finish(row['jobs'][0], 'needs-input', 'Вопрос')
        self.tick()
        self.assertEqual(len(self.decisions()), 1)
        execution.close(self.queue, '1', 'Сделано вручную')
        self.assertEqual(self.row()['state'], 'done')
        self.assertEqual(self.decisions(), [])

    def test_question_is_asked_again_after_a_crash(self):
        row = self.started()
        self.finish(row['jobs'][0], 'needs-input', 'Вопрос')
        with patch.object(execution, 'ask', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.tick()
        self.assertEqual(self.decisions(), [])
        self.assertTrue(self.row()['question'])
        self.tick()
        self.assertEqual(len(self.decisions()), 1)
        self.assertNotIn('question', self.row())

    def test_rework_scope_question_starts_the_chosen_package(self):
        card = {'task': 7, 'history': ['one', 'two'], 'packages': ['one 1 -> 2', 'two 1 -> 2']}
        self.board(tasks=[card])
        self.append(kind='rework', task=7, text='fix', user='lav')
        execution.enable(self.queue, True)
        row = self.tick()[0]
        self.assertEqual((row['state'], row['decision_id']), ('waiting-human', execution.scope_decision_id(row['sha'])))
        self.assertEqual(self.decisions()[0]['options'], ['one', 'two', execution.DEFER])
        self.answer(row['decision_id'], 'two')
        with patch.object(execution.settings, 'package_dir', return_value=Path(self.spec['cwd'])):
            row = self.tick()[0]
        self.assertEqual((row['state'], row['package_choice']), ('running', 'two'))
        self.assertEqual(self.job(row['jobs'][0])['packages'], ['two'])

    def test_rework_scope_free_answer_names_or_defaults_the_package(self):
        card = {'task': 7, 'history': ['one', 'two'], 'packages': ['one 1 -> 2', 'two 1 -> 2']}
        self.board(tasks=[card])
        self.append(kind='rework', task=7, text='fix', user='lav')
        execution.enable(self.queue, True)
        row = self.tick()[0]
        self.answer(row['decision_id'], 'свой ответ', 'Оба пакета, решение одинаковое')
        with patch.object(execution.settings, 'package_dir', return_value=Path(self.spec['cwd'])):
            row = self.tick()[0]
        self.assertEqual((row['state'], row['package_choice']), ('running', 'one'))
        self.assertIn('Оба пакета', self.job(row['jobs'][0])['contract']['prompt'])

    def test_defer_answer_stops_the_event(self):
        row = self.started()
        self.finish(row['jobs'][0], 'needs-input', 'Вопрос')
        self.tick()
        self.answer(self.decisions()[0]['id'], execution.DEFER)
        self.assertEqual(self.tick()[0]['state'], 'deferred')

    def test_unhandled_reminder_and_answers_to_event_questions(self):
        row = self.started()
        self.finish(row['jobs'][0], 'needs-input', 'Вопрос')
        self.tick()
        question = self.decisions()[0]
        self.answer(question['id'], execution.DEFER)
        self.append(kind='decision', id=question['id'], answer=execution.DEFER, user='lav')
        self.append(kind='unknown', user='lav', text='send anything')
        self.append(kind='stuck', items=[{'line': 1}])
        rows = self.tick()
        self.assertEqual([r['state'] for r in rows], ['deferred', 'linked', 'session', 'linked'])
        self.assertEqual(rows[1]['links'], [{'line': 1}])
        records = {r['sha256']: r for r in execution.projection(self.queue)['records']
                   + execution.session_records(self.queue)}
        lines = self.events.read_text().splitlines()
        self.assertTrue(execution.pending(lines[2], 3, 2, records))  # the session's
        self.assertTrue(execution.pending(lines[2], 3, 3, records))  # past the cursor too, until closed
        execution.close(self.queue, 3, 'handled')
        records = {r['sha256']: r for r in execution.projection(self.queue)['records']
                   + execution.session_records(self.queue)}
        self.assertFalse(execution.pending(lines[2], 3, 3, records))
        self.assertFalse(execution.pending(lines[3], 4, 0, records))

    def test_confirmed_reply_retires_the_event_and_its_reminders(self):
        event = self.reply()
        self.append(kind='stuck', items=[{'line': 1}])
        self.append(kind='stuck', items=[{'line': 2}])
        self.append(kind='stuck', items=[{'line': 1}, {'line': 999}])
        execution.enable(self.queue, True)
        row = self.tick()[0]
        self.finish(row['jobs'][0], 'needs-input', 'Вопрос')
        self.tick()
        path = self.queue / 'evidence/bug-fix.json'
        data = json.loads(path.read_text())
        data['123'].update(replied='now')
        data['123']['reply'].update(status='posted', posted_at='now', text='Different reply')
        path.write_text(json.dumps(data))
        self.assertEqual(self.tick()[0]['state'], 'waiting-human')
        data['123']['reply']['text'] = event['text']
        path.write_text(json.dumps(data))
        self.assertEqual({r['line']: r['state'] for r in self.tick()}, {1: 'done', 2: 'done', 3: 'done', 4: 'linked'})
        self.assertEqual(self.decisions(), [])  # the moot question is closed

    def test_identical_lines_are_one_event_and_disabled_starts_nothing(self):
        self.reply()
        self.reply()
        self.tick()
        self.assertFalse(execution.root(self.queue).exists())
        execution.enable(self.queue, False)
        self.assertEqual(self.tick(), [])
        execution.enable(self.queue, True)
        self.assertEqual(len(self.tick()), 1)

    def test_same_package_waits_without_spending(self):
        self.reply(1)
        self.reply(2)
        execution.enable(self.queue, True)
        rows = self.tick()
        self.assertEqual([r['state'] for r in rows], ['running', 'open'])
        self.finish(rows[0]['jobs'][0], 'done')
        self.assertEqual([r['state'] for r in self.tick()], ['done', 'running'])

    def test_job_waiting_for_its_task_does_not_hold_the_package(self):
        card = {'task': 123, 'history': ['sample'], 'comment': 'fix CVE-2026-12345'}
        self.board(tasks=[card])
        self.append(kind='security-branches', task=123, missing=[{'package': 'sample', 'branch': 'p11'}], user='lav')
        self.reply()
        execution.enable(self.queue, True)
        self.assertEqual([r['state'] for r in self.tick()], ['running', 'running'])
        self.reply(124)
        rows = self.tick()
        self.assertEqual((rows[2]['state'], rows[2]['reason']), ('open', 'Ждёт: пакет занят другим заданием'))

    def test_paused_gate_stops_the_executor(self):
        self.reply()
        execution.enable(self.queue, True)
        with board_ledger.ledger(self.queue) as tx:
            tx.set_meta('gate', {'paused': True})
        self.assertEqual(self.tick(), [])

    def test_environment_continuation_works_on_the_event(self):
        import board_queue_health as health
        row = self.started()
        job = self.job(row['jobs'][0])
        old = dict(board_ledger.legacy_queue_row(job), id=job['id'])
        self.finish(row['jobs'][0], 'blocked', 'SYSTEM_BLOCKER[disk]: full')
        state = {'paused': True, 'decision_id': health.PREFIX + 'test', 'jobs': {old['id']: old}}
        with board_ledger.ledger(self.queue) as tx:
            health.continuations(tx, self.queue, state, 'disk freed')
        row = self.tick()[0]
        self.assertEqual(row['state'], 'running')
        self.assertTrue(row['jobs'][-1].startswith('resume-'))
        self.assertEqual(self.job(row['jobs'][-1])['event'], row['sha'])
        self.assertEqual(row['budget']['diagnostics'], 0)

    def test_source_question_holds_the_dependent_job(self):
        card = {'task': 123, 'history': ['sample'], 'comment': 'fix CVE-2026-12345'}
        self.board([{'id': 'node', 'task': 123}], [card])
        self.append(kind='security-branches', task=123, missing=[{'package': 'sample', 'branch': 'p11'}], user='lav')
        execution.enable(self.queue, True)
        row = self.tick()[0]
        self.assertEqual((row['state'], row['jobs']), ('open', []))
        self.assertIn('node', row['reason'])
        self.answer('node', 'Ждать')
        row = self.tick()[0]
        self.assertEqual(row['state'], 'running')
        with board_ledger.ledger(self.queue) as tx:
            board_ledger.update_job(tx, row['jobs'][0], priority=7)
        self.board([{'id': 'node', 'task': 123, 'answer': 'Ждать'}, {'id': 'second', 'task': 123}], [card])
        row = self.tick()[0]
        self.assertEqual(row['state'], 'open')
        self.assertEqual(self.job(row['jobs'][0])['state'], 'dropped')
        self.board([{'id': 'second', 'task': 123, 'answer': 'ok'}], [card])
        row = self.tick()[0]
        self.assertEqual((row['state'], len(row['jobs'])), ('running', 2))
        self.assertEqual(self.job(row['jobs'][-1])['priority'], 7)

    def test_branch_notification_shares_the_security_transfer(self):
        card = {'task': 123, 'history': ['sample'], 'comment': 'fix CVE-2026-12345'}
        self.board(tasks=[card, dict(card, task=124, comment='')])
        missing = [{'package': 'sample', 'branch': 'p11'}]
        self.append(kind='security-branches', task=123, missing=missing, user='lav')
        self.append(kind='branch-bug-sends', task=123, missing=missing)
        self.append(kind='branch-bug-sends', task=124, missing=missing)
        execution.enable(self.queue, True)
        rows = self.tick()
        self.assertEqual(rows[1]['state'], 'linked')
        self.assertEqual(rows[2]['state'], 'waiting-human')  # another task: the operator chooses the transfer
        self.assertEqual(rows[2]['decision_id'], 'branch-plan-' + rows[2]['sha'][:24])

    def test_session_owned_queue_takes_event_jobs_and_reports_outcomes(self):
        agents = execution.module('execution_agents', 'board-agents.py')
        row = self.started()
        import board_queue
        board_queue.transfer(self.queue, 'agent')
        with patch.object(agents, 'busy_host', return_value=''), patch.object(agents, 'limit', return_value=2):
            taken = agents.take(self.queue)
        self.assertEqual([j['id'] for j in taken], row['jobs'])
        self.assertIn('--outcome done|needs-input|blocked|failed', taken[0]['prompt'])
        self.assertEqual(taken[0]['model'], 'opus')
        done = subprocess.run([sys.executable, str(Path(agents.__file__)), '--queue', str(self.queue), 'done', row['jobs'][0],
                               '--outcome', 'needs-input', '--summary', 'Нужен ответ'],
                              env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        row = self.tick()[0]
        self.assertEqual((row['state'], row['reason']), ('waiting-human', 'Нужен ответ'))

    def test_unmigrated_receipts_stop_the_executor(self):
        self.reply()
        execution.enable(self.queue, True)
        (execution.root(self.queue) / 'receipts').mkdir()
        with self.assertRaisesRegex(ValueError, 'not migrated'):
            execution.tick(self.queue)
        self.assertEqual(self.rows(), [])

    def test_corrupt_ledger_fails_closed(self):
        self.started()
        (self.queue / 'jobs.json').write_text('broken')
        with self.assertRaises(ValueError):
            execution.tick(self.queue)
        self.assertIn('error', execution.projection(self.queue))

    def test_link_existing_branch_submission(self):
        from board_event_resolution import link_branch
        self.append(kind='branch-bug-sends', task=123, missing=[{'package': 'example', 'branch': 'c11f1'}])
        execution.enable(self.queue, True)
        self.board(tasks=[{'task': 124}])
        with patch.object(execution, 'cannot_start'):  # keep it never started
            self.tick()
        source = dict(repo='sisyphus', state='DONE', owner='operator',
                      subtasks={'100': dict(pkgname='example', version='1', release='alt2')})
        target = dict(source, repo='c11f1', state='FAILED')
        with patch('girar_tasks.task_full', side_effect=lambda task: source if task == 123 else target):
            self.assertFalse(link_branch(self.queue, ['1', '124'])['applied'])
            self.assertTrue(link_branch(self.queue, ['1', '124'], apply=True)['applied'])
        self.assertEqual(self.row()['state'], 'linked')
        with patch('girar_tasks.task_full', side_effect=lambda task: source if task == 123 else target):
            target['subtasks'] = {'100': dict(pkgname='example', version='1', release='alt1')}
            with self.assertRaises(ValueError):
                link_branch(self.queue, ['1', '124'], apply=True)

    def test_real_fake_worker_finishes_the_event(self):
        self.reply()
        self.reply(124, 'other')
        execution.enable(self.queue, True)
        self.tick()
        run = lambda command: subprocess.run(  # noqa: E731
            [sys.executable, str(service.SCRIPT), '--queue', str(self.queue), command,
             '--codex', str(self.fake), '--interval', '0.1'], env=self.env, capture_output=True, text=True, timeout=15)
        self.addCleanup(lambda: run('stop'))
        self.assertEqual(run('start').returncode, 0)
        fixtures.wait_for(lambda: all(r['state'] == 'done' for r in self.rows()), seconds=20)
        self.assertEqual(run('stop').returncode, 0)
        for record in execution.projection(self.queue)['records']:
            self.assertEqual(record['usage']['input_tokens'], 17)
        waiter = execution.module('execution_pending_test', 'board-events.py')
        self.assertEqual(waiter.events(self.queue, 2), [])


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    args, remaining = parser.parse_known_args()
    TEST_ROOT = settings.tmp_dir()
    TEST_ROOT.mkdir(parents=True, exist_ok=True)
    unittest.main(argv=[sys.argv[0]] + remaining)
