#!/usr/bin/env python3
"""Offline tests; all subprocess workers are local fake executables."""
from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import settings
import argparse
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

import board_dispatcher_service as service

spec = importlib.util.spec_from_file_location('fixtures', Path(__file__).with_name('test-board-dispatcher.py'))
fixtures = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixtures)


class ServiceTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=TEST_ROOT, prefix='service-test-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.contract, self.fake, config, _ = fixtures.setup(self.root)
        self.queue = self.root / 'queue'
        self.env = dict(os.environ, PACKBOAT_CONFIG=str(config))
        self.addCleanup(lambda: self.cli('stop'))

    def cli(self, command):
        return subprocess.run([sys.executable, str(service.SCRIPT), '--queue', str(self.queue), command,
                               '--codex', str(self.fake), '--interval', '0.1'],
                              env=self.env, capture_output=True, text=True, timeout=15)

    def enqueue(self, ident, mode='done', packages=None):
        cwd = self.root / ident
        cwd.mkdir()
        (cwd / 'mode').write_text(mode + '\n')
        fixtures.dispatcher.enqueue(self.queue, dict(self.contract, id=ident, cwd=str(cwd), packages=packages or []))
        return self.queue / 'evidence/cli-jobs' / ident

    def test_independent_overlap_same_package_and_restart(self):
        a = self.enqueue('overlap-a', 'wait', ['one'])
        b = self.enqueue('overlap-b', 'wait', ['two'])
        blocked = self.enqueue('same-package-reconcile', packages=['one'])
        paths = (a, b)
        self.addCleanup(lambda: [(p / 'release').touch() for p in paths if p.exists()])
        self.assertEqual(self.cli('start').returncode, 0)
        fixtures.wait_for(lambda: all((p / 'captured.json').exists() for p in paths))
        self.assertEqual(set(service.get_dashboard(self.queue)['active_jobs']), {'overlap-a', 'overlap-b'})
        self.assertFalse(blocked.exists())
        self.assertEqual(self.cli('stop').returncode, 0)
        # Kill only this test's dispatcher; the inherited per-job lock and worker survive.
        import signal
        os.kill(service.read(a / 'state.json')['dispatcher_pid'], signal.SIGKILL)
        self.assertEqual(self.cli('start').returncode, 0)
        self.assertFalse(blocked.exists())
        (a / 'release').touch()
        fixtures.wait_for(lambda: service.read(blocked / 'state.json', {}).get('status') == 'done')
        self.assertFalse((b / 'receipt.json').exists())
        self.assertEqual(service.read(a / 'state.json')['status'], 'done')
        (b / 'release').touch()
        fixtures.wait_for(lambda: service.read(b / 'state.json', {}).get('status') == 'done')

    def test_ordinary_enqueue_is_consumed_by_service(self):
        prompt = self.root / 'ordinary.txt'
        prompt.write_text('Inspect this bounded fixture.\n')
        result = subprocess.run([sys.executable, str(fixtures.BOARD), '--queue', str(self.queue),
                                 'enqueue', 'ordinary', '--description', 'Ordinary enqueue',
                                 '--prompt-file', str(prompt), '--type', 'general-purpose'],
                                env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.cli('start').returncode, 0)
        path = self.queue / 'evidence/cli-jobs/ordinary'
        fixtures.wait_for(lambda: service.read(path / 'state.json', {}).get('status') == 'done')
        self.assertEqual(service.board_ledger.queue_rows(self.queue), [])
        self.assertIn('Inspect this bounded fixture.', service.read(path / 'captured.json')['prompt'])

    def test_service_refuses_agent_owned_queue(self):
        fixtures.dispatcher.board_queue.transfer(self.queue, 'agent')
        self.enqueue('queued')
        self.assertNotEqual(self.cli('start').returncode, 0)
        self.assertEqual(len(service.board_ledger.queue_rows(self.queue)), 1)

    def test_environment_pause_survives_service_restart_until_operator_answer(self):
        health = service.board_queue_health
        path = self.enqueue('paused-job')
        with health.guard(self.queue) as state:
            health.pause(state, 'Disk full: free space and confirm recovery')
        service.atomic(self.queue / 'review-board.json', {'decisions': []})
        self.assertEqual(self.cli('start').returncode, 0)
        fixtures.wait_for(lambda: bool(service.read(self.queue / 'review-board.json')['decisions']))
        self.assertFalse(path.exists())
        self.assertEqual(self.cli('stop').returncode, 0)
        self.assertEqual(self.cli('start').returncode, 0)
        self.assertTrue(service.get_dashboard(self.queue)['queue_health']['paused'])
        self.assertFalse(path.exists())
        with fixtures.dispatcher.locked(self.queue / 'review-board.json', {}) as board:
            board['decisions'][0]['answer'] = health.RESUME
        fixtures.wait_for(lambda: service.read(path / 'state.json', {}).get('status') == 'done')
        self.assertFalse(health.status(self.queue)['paused'])

    def test_sequence_failure_and_invalid_row(self):
        a = self.enqueue('a', 'nonzero', ['pkg'])
        b = self.enqueue('b', packages=['one', 'two'])
        with fixtures.dispatcher.board_ledger.ledger(self.queue) as tx:
            fixtures.dispatcher.board_ledger.enqueue(tx, {'id': 'legacy', 'description': 'legacy'})
        self.assertEqual(self.cli('start').returncode, 0)
        fixtures.wait_for(lambda: service.read(b / 'state.json', {}).get('status') == 'done'
                          and service.read(a / 'state.json', {}).get('status') == 'failed')
        dashboard = service.get_dashboard(self.queue)
        self.assertEqual(service.read(a / 'state.json')['status'], 'failed')
        self.assertEqual(dashboard['coverage']['measured_jobs'], 2)
        self.assertEqual(dashboard['usage']['input_tokens'], 34)
        self.assertIsNone(dashboard['usage']['cached_input_tokens'])
        self.assertTrue(any(p['packages'] == ['one', 'two'] and p['attribution'] == 'shared' for p in dashboard['packages']))
        self.assertEqual(len(service.board_ledger.queue_rows(self.queue)), 1)
        self.assertNotIn('prompt', json.dumps(dashboard))

    def test_stop_preserves_worker_and_restart_recovers(self):
        path = self.enqueue('waiter', 'wait')
        self.assertEqual(self.cli('start').returncode, 0)
        fixtures.wait_for(lambda: (path / 'captured.json').exists())
        first = service.read(service.root(self.queue) / 'state.json')
        self.assertEqual(self.cli('start').returncode, 0)
        self.assertEqual(service.read(service.root(self.queue) / 'state.json')['pid'], first['pid'])
        self.assertEqual(self.cli('stop').returncode, 0)
        self.assertFalse(service.board_ledger.agent_rows(self.queue)[0].get('done'))
        self.assertFalse((path / 'receipt.json').exists())
        (path / 'release').touch()
        fixtures.wait_for(lambda: (path / 'receipt.json').exists())
        self.assertEqual(self.cli('start').returncode, 0)
        fixtures.wait_for(lambda: service.board_ledger.agent_rows(self.queue)[0].get('done'))

    def test_busy_capacity_eventually_dispatches(self):
        path = self.enqueue('capacity')
        from ledger_fixture import seed
        seed(self.queue, [{'id': 'slot1', 'started': fixtures.dispatcher.agents.now()},
                          {'id': 'slot2', 'started': fixtures.dispatcher.agents.now()}])
        self.assertEqual(self.cli('start').returncode, 0)
        time.sleep(0.7)
        self.assertFalse(path.exists())
        with service.board_ledger.ledger(self.queue) as tx:
            for ident in ('slot1', 'slot2'):
                service.board_ledger.transition(tx, ident, 'running', 'done', result={'summary': 'freed'})
        fixtures.wait_for(lambda: service.read(path / 'state.json', {}).get('status') == 'done')

    def test_interrupted_dispatcher_receipt_recovery(self):
        path = self.enqueue('recover', 'wait')
        process = subprocess.Popen([sys.executable, str(service.DISPATCHER), '--queue', str(self.queue),
                                    'run', '--codex', str(self.fake)],
                                   env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        fixtures.wait_for(lambda: (path / 'captured.json').exists())
        process.terminate()
        process.wait(timeout=5)
        (path / 'release').touch()
        fixtures.wait_for(lambda: (path / 'receipt.json').exists())
        self.assertFalse(service.board_ledger.agent_rows(self.queue)[0].get('done'))
        self.assertEqual(self.cli('start').returncode, 0)
        fixtures.wait_for(lambda: service.board_ledger.agent_rows(self.queue)[0].get('done'))
        self.assertEqual(service.read(path / 'state.json')['status'], 'done')

    def test_capture_is_bounded(self):
        import io
        target = self.root / 'capture.log'
        service.capture_output(io.BytesIO(b'x' * (service.LIMIT + 500)), target)
        self.assertEqual(target.stat().st_size, service.LIMIT)

    def test_unrelated_pid_is_not_signalled(self):
        path = service.root(self.queue)
        path.mkdir(parents=True)
        service.atomic(path / 'state.json', {'pid': os.getpid(), 'start_ticks': service.identity(os.getpid()), 'token': 'wrong'})
        self.assertEqual(self.cli('stop').returncode, 0)
        self.assertEqual(service.get_dashboard(self.queue)['status'], 'stopped')

    def test_usage_final_preferred_partial_live_and_unknown(self):
        path = self.queue / 'evidence/cli-jobs/test'
        path.mkdir(parents=True)
        (path / 'events.jsonl').write_text(json.dumps({'type': 'turn.completed', 'usage': {
            'input_tokens': 10, 'cached_input_tokens': 4, 'output_tokens': 2}}) + '\n{"type":')
        self.assertEqual(service.usage_for(path, {})[0]['input_tokens'], 10)
        usage, source = service.usage_for(path, {'turn_usage': [{'input_tokens': 20, 'cached_input_tokens': 7, 'output_tokens': 3}]})
        self.assertEqual((usage['input_tokens'], source), (20, 'final'))
        self.assertEqual(service.usage_for(self.root, {}), (dict.fromkeys(service.KEYS), 'unknown'))


class JournalTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=TEST_ROOT, prefix='journal-test-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.queue = self.root / 'queue'
        self.directory = self.queue / 'evidence/cli-jobs'
        self.directory.mkdir(parents=True)

    def evidence(self, ident, **changes):
        path = self.directory / ident
        path.mkdir()
        job = {'id': ident, 'packages': ['a', 'b'], 'contract': {'prompt': 'inspect ' + 'x' * 500,
                'model': 'actual-model'}, 'role_text': 'SECRET_ROLE', 'input_snapshots': ['SECRET_SNAPSHOT']}
        state = {'id': ident, 'status': 'done', 'started': '2026-10-22T10:00:00+03:00',
                 'finished': '2026-10-22T10:00:12+03:00', 'turn_usage': [{'input_tokens': 20, 'output_tokens': 3}]}
        state.update(changes)
        service.atomic(path / 'job.json', job)
        service.atomic(path / 'state.json', state)
        return path

    def test_pagination_beyond_dashboard_and_stable_ties(self):
        for number in reversed(range(37)):
            self.evidence(f'job-{number:02}')
        first = service.get_agent_history(self.queue, 0, 20)
        second = service.get_agent_history(self.queue, 20, 20)
        self.assertEqual(first['total'], 37)
        self.assertTrue(first['has_more'])
        self.assertFalse(second['has_more'])
        self.assertEqual([r['id'] for r in first['jobs'] + second['jobs']], [f'job-{n:02}' for n in range(37)])
        record = first['jobs'][0]
        self.assertEqual(record['duration_seconds'], 12)
        self.assertEqual(record['model'], 'actual-model')
        self.assertEqual(record['attribution'], 'shared')
        self.assertEqual(len(record['task_preview']), 320)
        self.assertIsNone(record['usage']['cached_input_tokens'])
        self.assertNotIn('SECRET', json.dumps(first))
        self.assertEqual(service.get_agent_history(self.queue, 100, 10)['jobs'], [])
        for offset, limit in ((-1, 10), (0, 101), (True, 5), (0, 0), ('1', 3)):
            with self.assertRaises(ValueError):
                service.get_agent_history(self.queue, offset, limit)

    def test_malformed_symlinks_fifo_and_mismatched_id(self):
        external = self.root / 'outside'
        external.mkdir()
        service.atomic(external / 'state.json', {'id': 'external', 'status': 'done'})
        (self.directory / 'external').symlink_to(external, target_is_directory=True)
        path = self.evidence('bad')
        (path / 'state.json').write_text('broken JSON')
        (path / 'job.json').unlink()
        os.mkfifo(path / 'job.json')
        path = self.evidence('mismatch', id='other')
        self.assertEqual(service.get_agent_history(self.queue)['total'], 0)
        path = self.evidence('safe', started=[], finished='not a date', turn_usage=[None])
        (path / 'events.jsonl').symlink_to(external / 'state.json')
        record = service.get_agent_history(self.queue)['jobs'][0]
        self.assertIsNone(record['started'])
        self.assertIsNone(record['finished'])
        self.assertEqual(record['usage_source'], 'unknown')

    def test_legacy_only_known_metadata_and_no_success_inference(self):
        self.evidence('cli')
        from ledger_fixture import seed
        seed(self.queue, [
            {'id': 'cli', 'executor': 'codex-cli'},
            {'id': 'legacy', 'description': 'Known task', 'started': '2026-10-21T10:00:00Z',
             'done': '2026-10-21T10:00:02Z'},
            {'id': 'known', 'agent': 'Recorded Agent', 'model': 'Recorded Model', 'outcome': 'failed',
             'done': '2026-10-21T11:00:00Z'}])
        records = {r['id']: r for r in service.get_agent_history(self.queue)['jobs']}
        self.assertEqual(len(records), 3)
        self.assertEqual(records['legacy']['status'], 'completed')
        self.assertIsNone(records['legacy']['model'])
        self.assertIsNone(records['legacy']['agent'])
        self.assertEqual(records['legacy']['task_source'], 'description')
        self.assertEqual(records['known']['model'], 'Recorded Model')
        self.assertEqual(records['known']['status'], 'failed')

    def test_events_are_bounded_sanitized_and_usage_prefers_final(self):
        path = self.evidence('events')
        (path / 'events.jsonl').write_text(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 999}}) + '\n')
        directory = service.root(self.queue)
        directory.mkdir()
        log = directory / 'lifecycle.jsonl'
        with log.open('w') as stream:
            for index in range(60):
                stream.write(json.dumps({'time': '2026-10-22T10:00:01Z', 'event': 'dispatch_exited',
                                        'job_id': 'events', 'exit_code': 0, 'prompt': 'SECRET_PROMPT'}) + '\n')
            stream.write('{"partial":')
        record = service.get_agent_history(self.queue)['jobs'][0]
        self.assertEqual(len(record['events']), 50)
        self.assertEqual(record['events_total'], 62)
        self.assertEqual(record['usage']['input_tokens'], 20)
        self.assertEqual(record['usage_source'], 'final')
        self.assertNotIn('SECRET_PROMPT', json.dumps(record))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    args = parser.parse_args()
    TEST_ROOT = settings.tmp_dir()
    unittest.main(argv=[sys.argv[0]])
