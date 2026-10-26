#!/usr/bin/env python3
"""Offline durable event execution tests, using the real supervisor and fake CLI."""
import settings
import board_ledger
import argparse
import fcntl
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

fixtures = execution.module('execution_fixtures', 'test-board-dispatcher.py')


def record_sha(execution, queue):
    return next(iter(execution.records(queue).values()))['sha256']


class ExecutionTest(unittest.TestCase):
    def test_repair_projection_tracks_actual_work_without_hiding_failure(self):
        from board_event_status import category
        self.reply()
        execution.enable(self.queue, True)
        execution.tick(self.queue)
        record = next(iter(execution.records(self.queue).values()))
        for status, key in [('queued', 'job_id'), ('waiting-package', 'waiting_job_id')]:
            with self.subTest(status=status):
                record.update(status='failed', triage={'status': 'internal-repair-pending',
                                                      'repair': {'status': status, key: 'repair-worker'}})
                execution.save(self.queue, record)
                execution.atomic(self.queue / 'agent-queue.json', [{'id': 'repair-worker'}])
                projected = execution.projection(self.queue)['records'][0]
                self.assertEqual(category({}, 1, 0, projected, set()), 'queued')
                self.assertEqual(projected['status'], 'failed')
                execution.atomic(self.queue / 'agent-queue.json', [])
                path = self.queue / 'evidence/cli-jobs/repair-worker/state.json'
                execution.atomic(path, {'status': 'running'})
                projected = execution.projection(self.queue)['records'][0]
                self.assertEqual(category({}, 1, 0, projected, set()), 'running')
                execution.atomic(path, {'status': 'done', 'finished': 'now'})
                projected = execution.projection(self.queue)['records'][0]
                self.assertEqual(category({}, 1, 0, projected, set()), 'failed')

    def upstream_request(self):
        fix = {'package': 'example', 'title': 'Fix compiler error', 'project': 'https://example.org',
               'bugs': [], 'status': 'pr-requested', 'patch': 'fix.patch'}
        execution.atomic(self.queue / 'review-board.json', {'tasks': [{'task': 123, 'upstream': [fix]}]})
        return {'sha256': 'a' * 64, 'line': 1, 'job_id': 'upstream-example',
                'event': dict(kind='upstream-pr', task=123, index=0, user='operator', pr=None,
                              **{k: fix[k] for k in ('title', 'project', 'bugs')})}

    def test_link_existing_branch_submission_preserves_failed_task(self):
        from board_event_resolution import link_branch
        record = dict(sha256='a' * 64, line=1, job_id='branch-notification', status='blocked',
                      event=dict(kind='branch-bug-sends', task=123,
                                 missing=[{'package': 'example', 'branch': 'c11f1'}]))
        execution.save(self.queue, record)
        execution.atomic(self.queue / 'review-board.json', {'tasks': [{'task': 124}]})
        source = dict(repo='sisyphus', state='DONE', owner='operator',
                      subtasks={'100': dict(pkgname='example', version='1', release='alt2')})
        target = dict(source, repo='c11f1', state='FAILED')
        with patch('girar_tasks.task_full', side_effect=lambda task: source if task == 123 else target):
            result = link_branch(self.queue, ['branch-notification', '124'], execution, True)
            self.assertTrue(result['applied'])
            self.assertEqual(execution.records(self.queue)[record['sha256']]['status'], 'linked')
            self.assertEqual(target['state'], 'FAILED')
            target['subtasks'] = {'100': dict(pkgname='example', version='1', release='alt1')}
            with self.assertRaises(ValueError):
                link_branch(self.queue, ['branch-notification', '124'], execution, True)
            target['subtasks'] = source['subtasks']
            source['subtasks']['100']['tag_id'] = 'b' * 40
            target['subtasks'] = {'100': dict(pkgname='example', tag_id='b' * 40)}
            self.assertTrue(link_branch(self.queue, ['branch-notification', '124'], execution)['links'])
            target['subtasks']['100']['tag_id'] = 'c' * 40
            with self.assertRaises(ValueError):
                link_branch(self.queue, ['branch-notification', '124'], execution, True)
            source['state'] = 'FAILED'
            with self.assertRaises(ValueError):
                link_branch(self.queue, ['branch-notification', '124'], execution, True)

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
        record = self.upstream_request()
        board = json.loads((self.queue / 'review-board.json').read_text())
        board['tasks'][0]['upstream'][0]['pr'] = 'https://example.org/pull/1'
        execution.atomic(self.queue / 'review-board.json', board)
        with self.assertRaises(ValueError):
            execution.make_contract(self.queue, record)

    def test_never_started_upstream_request_acquires_handler_once(self):
        record = self.upstream_request()
        record.update(status='blocked', reason='No authorized deterministic handler for this event kind')
        execution.save(self.queue, record)
        execution.enable(self.queue, True)
        execution.tick(self.queue)
        self.assertEqual(execution.records(self.queue)[record['sha256']]['status'], 'queued')
        execution.tick(self.queue)
        self.assertEqual(len(json.loads((self.queue / 'agent-queue.json').read_text())), 1)

    def test_only_actual_queued_probe_changes_event_category(self):
        from board_event_status import category
        self.reply()
        execution.enable(self.queue, True)
        execution.tick(self.queue)
        record = next(iter(execution.records(self.queue).values()))
        record.update(status='blocked', triage={'runtime_preflight': {'job_id': 'probe'}})
        execution.save(self.queue, record)
        def projected():
            return execution.projection(self.queue)['records'][0]
        self.assertEqual(category({}, 1, 0, projected(), set()), 'blocked')
        execution.atomic(self.queue / 'agent-queue.json', [{'id': 'probe'}])
        self.assertEqual(category({}, 1, 0, projected(), set()), 'queued')
        execution.atomic(self.queue / 'agent-queue.json', [])
        self.assertEqual(category({}, 1, 0, projected(), set()), 'blocked')
        execution.atomic(self.queue / 'evidence/cli-jobs/probe/state.json', {'status': 'running'})
        self.assertEqual(category({}, 1, 0, projected(), set()), 'running')
        execution.atomic(self.queue / 'evidence/cli-jobs/probe/state.json', {'status': 'done', 'finished': 'now'})
        self.assertEqual(category({}, 1, 0, projected(), set()), 'blocked')

    def setUp(self):
        # These tests isolate the original execution/startup lifecycle. The automatic
        # blocker handoff and answer loop have their own integration tests.
        triage = patch.object(execution, 'advance_triage')
        triage.start()
        self.addCleanup(triage.stop)
        capacity = patch.object(execution.settings, 'get', wraps=execution.settings.get)
        configured = execution.settings.get
        capacity.start().side_effect = lambda key: '2' if key == 'AGENT_CONCURRENCY' else configured(key)
        self.addCleanup(capacity.stop)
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
        self.original_watch = self.watch.read_bytes()
        self.env = dict(os.environ, ALT_PACKAGING_AGENTS_CONFIG=str(self.config))
        self.addCleanup(lambda: self.cli('stop'))

    def test_environment_continuation_preserves_event_and_retires_old_triage(self):
        self.reply()
        execution.enable(self.queue, True)
        execution.tick(self.queue)
        record = next(iter(execution.records(self.queue).values()))
        old = record['job_id']
        record.update(status='blocked', triage={'status': 'blocked'}, finished='before')
        execution.save(self.queue, record)
        job = json.loads((self.queue / 'agent-queue.json').read_text())[0]
        job['id'] = 'resumed-example'
        job['contract']['id'] = job['id']
        execution.atomic(self.queue / 'agent-queue.json', [job])
        execution.atomic(self.queue / 'queue-health.json', {'paused': True, 'resumed_jobs': {old: job['id']}})
        execution.tick(self.queue)
        self.assertEqual(execution.records(self.queue)[record['sha256']]['job_id'], old)
        execution.atomic(self.queue / 'queue-health.json', {'paused': False, 'resumed_jobs': {old: job['id']}})
        execution.tick(self.queue)
        updated = execution.records(self.queue)[record['sha256']]
        self.assertEqual(updated['job_id'], job['id'])
        self.assertEqual(updated['status'], 'queued')
        self.assertNotIn('triage', updated)
        self.assertEqual(updated['prior_attempts'][0]['job_id'], old)
        execution.tick(self.queue)
        self.assertEqual(len(execution.records(self.queue)[record['sha256']]['prior_attempts']), 1)
        self.assertEqual(len(json.loads((self.queue / 'agent-queue.json').read_text())), 1)

    def test_finished_repair_does_not_reserve_capacity(self):
        dispatcher = fixtures.dispatcher
        path = dispatcher.job_dir(self.queue, 'finished-repair')
        path.mkdir(parents=True)
        record = {'status': 'blocked', 'triage': {'repair': {
            'status': 'queued', 'job_id': 'finished-repair'}}}
        with patch.object(dispatcher.agents, 'limit', return_value=1):
            self.assertTrue(execution.capacity_full(self.queue, {'event': record}, dispatcher))
            (path / 'receipt.json').write_text('{"finished": "now"}\n')
            self.assertTrue(execution.capacity_full(self.queue, {'event': record}, dispatcher))
            (path / 'state.json').write_text('{"finished": "now", "status": "done"}\n')
            self.assertFalse(execution.capacity_full(self.queue, {'event': record}, dispatcher))

    def test_superseded_diagnostic_only_counts_actual_reservations(self):
        dispatcher = fixtures.dispatcher
        record = {'status': 'done', 'triage': {
            'status': 'queued', 'job_id': 'obsolete-diagnostic'}}
        with patch.object(dispatcher.agents, 'limit', return_value=1):
            self.assertFalse(execution.capacity_full(self.queue, {'event': record}, dispatcher))
            for name in ('agent-queue.json', 'agents.json'):
                path = self.queue / name
                path.write_text('[{"id": "obsolete-diagnostic"}]\n')
                self.assertTrue(execution.capacity_full(self.queue, {'event': record}, dispatcher))
                path.write_text('[]\n')

    def cli(self, command):
        return subprocess.run([sys.executable, str(service.SCRIPT), '--queue', str(self.queue), command,
                               '--codex', str(self.fake), '--interval', '0.1'],
                              env=self.env, capture_output=True, text=True, timeout=15)

    def append(self, **event):
        with self.events.open('a') as stream:
            stream.write(json.dumps(event) + '\n')

    def reply(self, bug=123):
        event = dict(kind='bug-reply', package='sample', bug=bug, text='Explicit reply', close=None, user='lav')
        path = self.queue / 'evidence/bug-fix.json'
        entries = json.loads(path.read_text()) if path.exists() else {}
        entries[str(bug)] = {'package': 'sample', 'reply': {'status': 'requested', **{k: event[k] for k in ('text', 'close', 'user')}}}
        path.write_text(json.dumps(entries))
        self.append(**event)
        return event

    def test_independent_events_fill_capacity_and_defer_same_package(self):
        self.reply(1)
        self.reply(2)
        entries = json.loads((self.queue / 'evidence/bug-fix.json').read_text())
        entries['2']['package'] = 'other'
        execution.atomic(self.queue / 'evidence/bug-fix.json', entries)
        events = [json.loads(line) for line in self.events.read_text().splitlines()]
        events[1]['package'] = 'other'
        self.events.write_text(''.join(json.dumps(event) + '\n' for event in events))
        self.reply(3)
        execution.enable(self.queue, True)
        execution.tick(self.queue)
        rows = json.loads((self.queue / 'agent-queue.json').read_text())
        self.assertEqual({row['packages'][0] for row in rows}, {'sample', 'other'})
        self.assertEqual(len(execution.records(self.queue)), 2)

    def test_full_capacity_does_not_prevent_recording_answers(self):
        self.append(kind='decision', id='blocker-existing', answer='Proceed', user='lav')
        execution.enable(self.queue, True)
        with patch.object(execution, 'capacity_full', return_value=True):
            execution.tick(self.queue)
        record = next(iter(execution.records(self.queue).values()))
        self.assertEqual(record['event']['id'], 'blocker-existing')
        self.assertEqual(record['status'], 'blocked')
        self.assertFalse((self.queue / 'agent-queue.json').exists())

    def test_request_authority_ignores_only_scheduling_reservations(self):
        event = self.reply()
        record = {'event': event, 'job_id': 'source', 'sha256': 'a' * 64, 'line': 1}
        execution.atomic(self.queue / 'agents.json', [{'id': 'own-repair', 'packages': ['sample']}])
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
        execution.atomic(self.queue / 'review-board.json', {'tasks': [
            {'task': 12, 'history': ['sample', 'sample-lib'], 'dirs': [str(checkout)]}]})
        record = {'event': event, 'job_id': 'source-check', 'sha256': 'a' * 64, 'line': 1}
        with patch.object(execution.settings, 'package_dir', return_value=checkout):
            self.assertEqual(execution.make_contract(self.queue, record)['packages'], ['sample'])
        with patch.object(execution.settings, 'package_dir', return_value=self.root / 'elsewhere'):
            with self.assertRaisesRegex(ValueError, 'unambiguous'):
                execution.make_contract(self.queue, record)

    def test_disabled_unknown_and_stuck(self):
        self.append(kind='unknown', user='lav', text='send anything')
        self.append(kind='stuck', items=[{'line': 1, 'job': 'original'}])
        execution.tick(self.queue)
        self.assertFalse(execution.root(self.queue).exists())
        execution.enable(self.queue, True)
        execution.tick(self.queue)
        records = list(execution.records(self.queue).values())
        self.assertEqual({r['status'] for r in records}, {'blocked', 'linked'})
        self.assertFalse((self.queue / 'agent-queue.json').exists())
        linked = next(r for r in records if r['status'] == 'linked')
        self.assertEqual(linked['links'], [{'line': 1, 'job': 'original'}])
        self.assertEqual(self.watch.read_bytes(), self.original_watch)

    def test_reply_authority_and_scope(self):
        event = self.reply()
        execution.enable(self.queue, True)
        execution.tick(self.queue)
        record = next(iter(execution.records(self.queue).values()))
        contract = record['contract']
        self.assertEqual(contract['authorized_actions'], ['bug-reply'])
        self.assertIn('DONE', contract['prompt'])
        self.assertIn('never retry a mutation', contract['prompt'])
        self.assertNotIn('package-build', contract['authorized_actions'])
        self.assertEqual(contract['sandbox'], 'workspace-write')
        event['text'] = 'Different unauthorized text'
        self.append(**event)
        # Complete first fake reservation only in fixture, then evaluate changed request.
        execution.atomic(self.queue / 'evidence/cli-jobs' / record['job_id'] / 'state.json',
                         {'finished': 'now', 'status': 'done'})
        (self.queue / 'agent-queue.json').write_text('[]')
        execution.tick(self.queue)
        blocked = [r for r in execution.records(self.queue).values() if r['status'] == 'blocked']
        self.assertEqual(len(blocked), 1)
        self.assertIn('matching requested reply', blocked[0]['reason'])

    def test_crash_before_and_after_enqueue(self):
        self.reply()
        execution.enable(self.queue, True)
        dispatcher = execution.module('crash_dispatcher', 'board-dispatcher.py')
        real_module = execution.module
        with patch.object(execution, 'module', side_effect=lambda name, filename: dispatcher if filename == 'board-dispatcher.py' else real_module(name, filename)):
            with patch.object(dispatcher, 'enqueue', side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    execution.tick(self.queue)
            self.assertEqual(next(iter(execution.records(self.queue).values()))['status'], 'intent')
            original = dispatcher.enqueue
            def crash_after(*args):
                original(*args)
                raise KeyboardInterrupt
            with patch.object(dispatcher, 'enqueue', side_effect=crash_after):
                with self.assertRaises(KeyboardInterrupt):
                    execution.tick(self.queue)
            execution.tick(self.queue)
            execution.tick(self.queue)
        queued = json.loads((self.queue / 'agent-queue.json').read_text())
        self.assertEqual(len(queued), 1)
        self.assertEqual(next(iter(execution.records(self.queue).values()))['status'], 'queued')

    def test_real_fake_worker_restart_dedup_and_usage(self):
        event = self.reply()
        self.append(**event)  # identical content is one action
        self.reply(124)
        execution.enable(self.queue, True)
        execution.tick(self.queue)
        self.assertEqual(len(json.loads((self.queue / 'agent-queue.json').read_text())), 1)
        self.assertEqual(self.cli('start').returncode, 0)
        def all_done():
            records = execution.records(self.queue)
            return len(records) == 2 and all(r['status'] == 'done' for r in records.values())
        fixtures.wait_for(all_done, seconds=15)
        self.assertEqual(self.cli('stop').returncode, 0)
        ids = set(execution.records(self.queue))
        self.assertEqual(self.cli('start').returncode, 0)
        fixtures.wait_for(lambda: service.get_service_status(self.queue).get('status') == 'running')
        self.assertEqual(self.cli('stop').returncode, 0)
        self.assertEqual(set(execution.records(self.queue)), ids)
        for record in execution.projection(self.queue)['records']:
            self.assertEqual(record['usage']['input_tokens'], 17)
            job = self.queue / 'evidence/cli-jobs' / record['job_id']
            self.assertTrue((job / 'receipt.json').exists())
        self.assertEqual(self.watch.read_bytes(), self.original_watch)
        events = execution.module('execution_pending_test', 'board-events.py')
        self.assertEqual(events.events(self.queue), [])

    def test_failed_never_retries_and_seen_cannot_hide_blocker(self):
        self.reply()
        execution.enable(self.queue, True)
        execution.tick(self.queue)
        record = next(iter(execution.records(self.queue).values()))
        execution.atomic(self.queue / 'evidence/cli-jobs' / record['job_id'] / 'state.json',
                         {'finished': 'now', 'status': 'failed', 'summary': 'Uncertain external mutation'})
        execution.tick(self.queue)
        execution.tick(self.queue)
        self.assertEqual(next(iter(execution.records(self.queue).values()))['status'], 'failed')
        self.assertTrue(execution.pending(self.events.read_text().strip(), 1, 100, execution.records(self.queue)))
        self.assertEqual(len(json.loads((self.queue / 'agent-queue.json').read_text())), 1)

    def test_package_contract_workspace_and_missing_authority(self):
        self.append(kind='ftbfs-fix', package='sample', user='lav', text='fix', evr='1-alt1')
        (self.queue / 'evidence/ftbfs-fix.json').write_text(json.dumps({
            'sample': {'status': 'requested', 'user': 'lav', 'text': 'fix', 'evr': '1-alt1'}}))
        execution.enable(self.queue, True)
        with patch.object(execution.settings, 'package_dir', return_value=Path(self.spec['cwd'])):
            execution.tick(self.queue)
        contract = next(iter(execution.records(self.queue).values()))['contract']
        self.assertEqual(contract['cwd'], self.spec['cwd'])
        self.assertEqual(contract['authorized_actions'], ['package-build'])
        self.assertIn('точная команда и ошибка', contract['prompt'])
        self.assertIn('сама по себе не значит, что пароль истёк', contract['prompt'])
        self.assertIn('выполни `! rpmbs -G`', contract['prompt'])
        self.assertIn('есть неотвеченный такой же вопрос — используй его', contract['prompt'])
        self.assertIn('при новой ошибке — новый вопрос', contract['prompt'])
        self.assertIn('Никогда `gita commit` и `rpmbs -G`', contract['prompt'])
        self.assertIn('Отдельный `gpush` не нужен и запрещён', contract['prompt'])
        self.assertIn('rpmbs -B -u', contract['prompt'])
        self.assertIn('--source-event ' + record_sha(execution, self.queue), contract['prompt'])
        self.assertEqual(contract['reasoning_effort'], 'medium')
        self.assertNotIn('Для Node', contract['prompt'])
        dispatcher = execution.module('authority_dispatcher', 'board-dispatcher.py')
        generic = dispatcher.prompt_for({'contract': self.spec, 'role_text': 'role'})
        self.assertIn('forbidden unless authorized_actions explicitly permits', generic)
        with self.assertRaises(ValueError):
            dispatcher.contract(dict(self.spec, authorized_actions=['publish']))

    def test_rework_prompt_resends_into_same_task(self):
        record = {'sha256': 'a' * 64, 'line': 7, 'job_id': 'event-exec-x'}
        event = {'kind': 'rework', 'task': 438178, 'package': 'sample', 'text': 'drop patch', 'user': 'lav'}
        prompt, scope = execution.worker_prompts.package_prompt(
            'rework', 'sample', event, record, self.queue, Path('/repo'), 'update')
        self.assertIn('`rpmbs -B -a 438178 -F`', prompt)
        self.assertIn('Новую задачу (`rpmbs -B -u`) не создавай', prompt)
        self.assertIn('--task 438178', prompt)
        self.assertIn('переделку', scope)
        node, _ = execution.worker_prompts.package_prompt(
            'ftbfs-fix', 'node24', dict(event, package='node24'), record, self.queue, Path('/repo'), 'update')
        self.assertIn('Для Node', node)

    def board(self, decisions=(), tasks=()):
        (self.queue / 'review-board.json').write_text(json.dumps({'decisions': list(decisions), 'tasks': list(tasks)}))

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
        self.assertEqual(contract['authorized_actions'], ['package-build'])
        self.assertIn('«Сделай NMU»', contract['prompt'])
        for change in ({'source_event': 'b' * 64}, {'answer_text': 'Другое'}):
            with self.subTest(change=change):
                self.board([dict(decision, **change)])
                with self.assertRaises(ValueError):
                    execution.make_contract(self.queue, record)
        self.board([decision])
        for bad in ({'id': 'blocker-x'}, {'text': ''}, {'packages': ['a', 'b']}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                execution.make_contract(self.queue, dict(record, event=dict(event, **bad)))

    def test_rework_scope_comes_from_board_answer(self):
        card = {'task': 7, 'history': ['one', 'two'], 'packages': ['one 1 -> 2', 'two 1 -> 2']}
        event = {'kind': 'rework', 'task': 7, 'text': 'fix', 'user': 'lav'}
        self.append(**event)
        record = {'event': event, 'sha256': 'c' * 64, 'line': 1, 'job_id': 'event-exec-y'}
        self.board(tasks=[card])
        with self.assertRaisesRegex(ValueError, 'Missing unambiguous package scope'):
            execution.make_contract(self.queue, record)
        self.board([{'id': execution.scope_decision_id(record), 'answer': 'two'}], [card])
        with patch.object(execution.settings, 'package_dir', return_value=Path(self.spec['cwd'])):
            self.assertEqual(execution.make_contract(self.queue, record)['packages'], ['two'])
        choice = {'id': 'source-correction', 'source_event': record['sha256'], 'task': 7,
                  'answer': 'custom', 'answer_text': 'Fix the section in one', 'answered_at': 'now'}
        self.board([{'id': execution.scope_decision_id(record), 'answer': 'two'}, choice], [card])
        record['source_override'] = {'package': 'one', 'decision_id': choice['id'],
                                    **{k: choice[k] for k in ('answer', 'answer_text', 'answered_at')}}
        with patch.object(execution.settings, 'package_dir', return_value=Path(self.spec['cwd'])):
            self.assertEqual(execution.make_contract(self.queue, record)['packages'], ['one'])
            record['source_override']['answered_at'] = 'older'
            with self.assertRaisesRegex(ValueError, 'choice changed'):
                execution.make_contract(self.queue, record)

    def test_intents_do_not_take_capacity(self):
        dispatcher = execution.module('capacity_dispatcher', 'board-dispatcher.py')
        intents = {str(n): {'status': 'intent', 'job_id': f'job-{n}'} for n in range(3)}
        with patch.object(dispatcher.agents, 'limit', return_value=1):
            self.assertFalse(execution.capacity_full(self.queue, intents, dispatcher))
            intents['0']['status'] = 'queued'
            self.assertTrue(execution.capacity_full(self.queue, intents, dispatcher))

    def test_linked_stuck_is_not_pending(self):
        self.append(kind='stuck', items=[{'line': 1, 'task': 42}])
        execution.enable(self.queue, True)
        execution.tick(self.queue)
        receipts = execution.records(self.queue)
        self.assertFalse(execution.pending(self.events.read_text().strip(), 1, 100, receipts))

    def test_confirmed_reply_retires_only_matching_reminder_chain(self):
        event = self.reply()
        self.append(kind='stuck', items=[{'line': 1}])
        self.append(kind='stuck', items=[{'line': 2}])
        self.append(kind='stuck', items=[{'line': 1}, {'line': 999}])
        execution.enable(self.queue, True)
        execution.tick(self.queue)
        saved = execution.records(self.queue)
        original = next(r for r in saved.values() if r['line'] == 1)
        original.update(status='blocked', reason='worker failed')
        execution.save(self.queue, original)
        log = self.events.read_bytes()
        evidence = self.queue / 'evidence/bug-fix.json'
        data = json.loads(evidence.read_text())
        entry = data['123']
        entry['replied'] = 'now'
        entry['reply'].update(status='posted', posted_at='now', text='Different reply')
        execution.atomic(evidence, data)
        execution.enable(self.queue, False)
        execution.tick(self.queue)
        self.assertEqual(execution.records(self.queue)[original['sha256']]['status'], 'blocked')
        entry['reply']['text'] = event['text']
        execution.atomic(evidence, data)
        execution.tick(self.queue)
        statuses = {r['line']: r['status'] for r in execution.records(self.queue).values()}
        self.assertEqual(statuses, {1: 'done', 2: 'done', 3: 'done', 4: 'linked'})
        resolved = execution.records(self.queue)[original['sha256']]
        self.assertEqual(resolved['resolution']['previous_status'], 'blocked')
        self.assertEqual(self.events.read_bytes(), log)
        self.assertEqual(self.watch.read_bytes(), self.original_watch)

    def startup_fixture(self):
        self.addCleanup(patch.stopall)
        patch.object(execution.settings, 'package_dir', return_value=None).start()
        original_path = execution.settings.path
        patch.object(execution.settings, 'path', side_effect=lambda name: Path(self.spec['cwd'])
                     if name == 'PACKAGE_ROOT' else original_path(name)).start()
        self.append(kind='ftbfs-fix', package='sample', user='lav', text='fix', evr='1-alt1')
        (self.queue / 'evidence/ftbfs-fix.json').write_text(json.dumps({
            'sample': {'status': 'requested', 'user': 'lav', 'text': 'fix', 'evr': '1-alt1'}}))
        execution.enable(self.queue, True)
        execution.tick(self.queue)
        record = next(iter(execution.records(self.queue).values()))
        ident = record['job_id']
        dispatcher = execution.module('fixture_recovery_dispatcher', 'board-dispatcher.py')
        directory = dispatcher.job_dir(self.queue, ident)
        directory.mkdir(parents=True)
        job = json.loads((self.queue / 'agent-queue.json').read_text())[0]
        execution.atomic(directory / 'job.json', job)
        command = dispatcher.argv_for(job, directory, 'codex')
        command.remove('--skip-git-repo-check')
        if '--add-dir' in command:
            index = command.index('--add-dir')
            del command[index:index + 2]
        worker = {'started': 'start', 'pid': 123, 'supervisor_pid': 122, 'argv': command}
        execution.atomic(directory / 'worker.json', worker)
        execution.atomic(directory / 'receipt.json', dict(worker, finished='finish', exit_code=1))
        execution.atomic(directory / 'state.json', {'id': ident, 'status': 'failed', 'exit_code': 1,
                                                   'finished': 'finish', 'thread_id': None, 'turn_usage': []})
        (directory / 'stderr.log').write_text(execution.ARG0_WARNING + '\n' + execution.TRUST_FAILURE + '\n')
        (directory / 'events.jsonl').write_bytes(b'')
        self.worker_finished(ident, 'failed', directory)
        execution.tick(self.queue)
        return execution.records(self.queue)[record['sha256']], directory

    def worker_finished(self, ident, status, directory=None, finished='finish'):
        """The dispatcher claimed IDENT and its worker finished, as the ledger records it."""
        with board_ledger.ledger(self.queue) as tx:
            board_ledger.transition(tx, ident, 'queued', 'claimed', executor='codex-cli',
                                    cli_directory=str(directory or self.queue / 'evidence/cli-jobs' / ident))
            board_ledger.transition(tx, ident, 'claimed', 'running')
            board_ledger.transition(tx, ident, 'running', status, finished_at=finished, result={'status': status})

    def test_startup_recovery_audit_and_dedup(self):
        record, directory = self.startup_fixture()
        before = {p.name: p.read_bytes() for p in directory.iterdir()}
        inspected = execution.recover_startup(self.queue, [record['job_id']])
        self.assertFalse(inspected['applied'])
        self.assertEqual(execution.records(self.queue)[record['sha256']], record)
        self.assertEqual(json.loads((self.queue / 'agent-queue.json').read_text()), [])
        result = execution.recover_startup(self.queue, [record['job_id']], apply=True)
        retry = execution.records(self.queue)[record['sha256']]
        self.assertEqual(retry['prior_attempts'], [record])
        self.assertEqual(retry['status'], 'queued')
        self.assertEqual(retry['job_id'], result['jobs'][0]['job_id'])
        self.assertNotEqual(retry['job_id'], record['job_id'])
        self.assertEqual({p.name: p.read_bytes() for p in directory.iterdir()}, before)
        execution.tick(self.queue)
        self.assertEqual(len(json.loads((self.queue / 'agent-queue.json').read_text())), 1)
        with self.assertRaises(ValueError):
            execution.recover_startup(self.queue, [record['job_id']], apply=True)
        self.assertEqual(self.watch.read_bytes(), self.original_watch)

    def test_startup_recovery_rejects_ambiguous_evidence(self):
        record, directory = self.startup_fixture()
        for name, content in [('events.jsonl', b'{"type":"thread.started"}\n'),
                              ('events.jsonl', b'partial'), ('result.json', b''),
                              ('stderr.log', (execution.TRUST_FAILURE + '\nother error\n').encode()),
                              ('receipt.json', b'{}'), ('worker.json', b'{}'),
                              ('state.json', b'{"status":"blocked"}')]:
            path = directory / name
            original = path.read_bytes() if path.exists() else None
            with self.subTest(name=name, content=content):
                path.write_bytes(content)
                with self.assertRaises((ValueError, KeyError)):
                    execution.recover_startup(self.queue, [record['job_id']], apply=True)
                if original is None:
                    path.unlink()
                else:
                    path.write_bytes(original)
        self.assertEqual(execution.records(self.queue)[record['sha256']], record)
        self.assertEqual(json.loads((self.queue / 'agent-queue.json').read_text()), [])

    def test_recovery_intents_wait_and_revalidate(self):
        record, directory = self.startup_fixture()
        execution.recover_startup(self.queue, [record['job_id']], apply=True)
        retry = execution.records(self.queue)[record['sha256']]
        event = dict(record['event'], package='second')
        raw = json.dumps(event)
        waiting = dict(retry, sha256=execution.digest(raw), event=event,
                       job_id='second-startup-retry', status='intent')
        execution.save(self.queue, waiting)
        execution.tick(self.queue)
        self.assertEqual(execution.records(self.queue)[waiting['sha256']]['status'], 'blocked')
        self.assertEqual(len(json.loads((self.queue / 'agent-queue.json').read_text())), 1)
        self.worker_finished(retry['job_id'], 'done')
        execution.atomic(self.queue / 'evidence/cli-jobs' / retry['job_id'] / 'state.json',
                         {'finished': 'later', 'status': 'done'})
        execution.tick(self.queue)
        execution.tick(self.queue)
        # No matching current request for second: a saved recovery intent grants no stale authority.
        self.assertEqual(execution.records(self.queue)[waiting['sha256']]['status'], 'blocked')
        self.assertEqual(json.loads((self.queue / 'agent-queue.json').read_text()), [])

    def test_startup_recovery_guards_intent_busy_and_scope(self):
        record, directory = self.startup_fixture()
        ident = record['job_id']
        with (self.queue / '.cli-dispatch.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(ValueError, 'busy'):
                execution.recover_startup(self.queue, [ident], apply=True)
        with board_ledger.ledger(self.queue) as tx:
            board_ledger.enqueue(tx, {'id': 'other', 'packages': ['sample']})
        with self.assertRaisesRegex(ValueError, 'reserved'):
            execution.recover_startup(self.queue, [ident], apply=True)
        with board_ledger.ledger(self.queue) as tx:
            board_ledger.transition(tx, 'other', 'queued', 'dropped')
        (self.queue / 'evidence/ftbfs-fix.json').write_text('{}')
        with self.assertRaisesRegex(ValueError, 'superseded'):
            execution.recover_startup(self.queue, [ident], apply=True)
        self.events.write_text('changed\n')
        with self.assertRaisesRegex(ValueError, 'event evidence'):
            execution.recover_startup(self.queue, [ident], apply=True)
        record['event']['kind'] = 'bug-reply'
        execution.save(self.queue, record)
        with self.assertRaisesRegex(ValueError, 'failed package'):
            execution.recover_startup(self.queue, [ident], apply=True)

    def test_startup_recovery_resumes_crash_before_enqueue(self):
        record, directory = self.startup_fixture()
        dispatcher = execution.module('recovery_crash_dispatcher', 'board-dispatcher.py')
        real_module = execution.module
        with patch.object(execution, 'module', side_effect=lambda name, filename: dispatcher
                          if filename == 'board-dispatcher.py' else real_module(name, filename)):
            with patch.object(dispatcher, 'enqueue', side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    execution.recover_startup(self.queue, [record['job_id']], apply=True)
            self.assertEqual(execution.records(self.queue)[record['sha256']]['status'], 'intent')
            execution.tick(self.queue)
            execution.tick(self.queue)
        self.assertEqual(len(json.loads((self.queue / 'agent-queue.json').read_text())), 1)
        self.assertEqual(execution.records(self.queue)[record['sha256']]['prior_attempts'], [record])

    def test_corruption_fails_closed(self):
        self.reply()
        execution.enable(self.queue, True)
        execution.tick(self.queue)
        record = next(iter(execution.records(self.queue).values()))
        (execution.root(self.queue) / 'receipts' / (record['sha256'] + '.json')).write_text('broken')
        with self.assertRaises(ValueError):
            execution.tick(self.queue)
        self.assertIn('error', execution.projection(self.queue))

    def test_invalid_accounting_stops_execution(self):
        self.reply()
        execution.enable(self.queue, True)
        (self.queue / 'agents.json').write_text('[null]')
        with self.assertRaisesRegex(ValueError, 'Invalid dispatcher accounting'):
            execution.tick(self.queue)
        self.assertFalse(execution.records(self.queue))

    def test_disabled_reconciles_completed_worker(self):
        self.reply()
        execution.enable(self.queue, True)
        execution.tick(self.queue)
        record = next(iter(execution.records(self.queue).values()))
        execution.enable(self.queue, False)
        execution.atomic(self.queue / 'evidence/cli-jobs' / record['job_id'] / 'state.json',
                         {'finished': 'now', 'status': 'done'})
        self.append(kind='unknown', user='lav')
        execution.tick(self.queue)
        records = execution.records(self.queue)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[record['sha256']]['status'], 'done')

    def test_orphan_directory_does_not_claim_running(self):
        self.reply()
        execution.enable(self.queue, True)
        execution.tick(self.queue)
        record = next(iter(execution.records(self.queue).values()))
        directory = self.queue / 'evidence/cli-jobs' / record['job_id']
        directory.mkdir(parents=True)
        (self.queue / 'agent-queue.json').write_text('[]')
        execution.tick(self.queue)
        self.assertEqual(execution.records(self.queue)[record['sha256']]['status'], 'reserved')
        self.assertEqual(json.loads((self.queue / 'agent-queue.json').read_text()), [])
        execution.atomic(directory / 'state.json', {'finished': 'now', 'status': 'done'})
        execution.tick(self.queue)
        self.assertEqual(execution.records(self.queue)[record['sha256']]['status'], 'done')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    args, remaining = parser.parse_known_args()
    TEST_ROOT = settings.tmp_dir()
    TEST_ROOT.mkdir(parents=True, exist_ok=True)
    unittest.main(argv=[sys.argv[0]] + remaining)
