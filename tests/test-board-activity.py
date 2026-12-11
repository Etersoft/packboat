#!/usr/bin/env python3
"""Live activity and cumulative spend regressions, using only synthetic worker events."""
from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import json
from pathlib import Path
import os
import tempfile
import threading
import unittest
from unittest.mock import patch

import board_activity as activity


class ActivityTest(unittest.TestCase):
    def setUp(self):
        root = Path(os.environ['TMPDIR']) / 'claude'
        root.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=root, prefix='board-activity-')
        self.addCleanup(self.tmp.cleanup)
        self.queue = Path(self.tmp.name).resolve()
        self.addCleanup(activity._CACHE.clear)

    def write(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value) + '\n')

    def job(self, ident, usage=None, packages=None, status='done'):
        path = self.queue / 'evidence/cli-jobs' / ident
        self.write(path / 'job.json', {'id': ident, 'packages': packages or ['example']})
        self.write(path / 'state.json', {'id': ident, 'status': status,
                   **({'turn_usage': [usage]} if usage else {})})
        (path / 'events.jsonl').write_text('')
        return path

    def events(self, path, *events):
        with (path / 'events.jsonl').open('a') as out:
            for event in events:
                out.write(json.dumps(event) + '\n')

    def test_live_command_completes_and_next_stage_changes(self):
        path = self.job('one', status='running')
        self.events(path, {'type': 'item.started', 'item': {
            'id': 'command', 'type': 'command_execution', 'command': 'rpmbsh -i'}})
        first = activity.activity(self.queue, 'one')
        self.assertEqual(first['stage'], 'Сборка в hasher')
        self.events(path, {'type': 'item.completed', 'item': {
            'id': 'command', 'type': 'command_execution', 'command': 'rpmbsh -i', 'exit_code': 0}},
            {'type': 'item.started', 'item': {
            'id': 'test', 'type': 'command_execution', 'command': '"$STAPEL_DIR"/bin/package-docker-test.sh example'}})
        result = activity.activity(self.queue, 'one')
        self.assertEqual(result['stage'], 'Проверка пакета')
        self.assertEqual(len(result['actions']), 2)
        self.assertEqual(result['actions'][0]['status'], 'completed')

    def test_never_exposes_command_arguments_messages_reasoning_or_output(self):
        path = self.job('safe')
        self.events(path, {'type': 'item.completed', 'item': {'id': 'cmd',
            'type': 'command_execution', 'command': 'echo SECRET', 'aggregated_output': 'SECRET', 'exit_code': 1}},
            {'type': 'item.completed', 'item': {'id': 'thought', 'type': 'reasoning', 'text': 'SECRET'}},
            {'type': 'item.completed', 'item': {'id': 'msg', 'type': 'agent_message', 'text': 'SECRET'}})
        result = activity.activity(self.queue, 'safe')
        self.assertNotIn('SECRET', json.dumps(result))
        private = activity.activity(self.queue, 'safe', detailed=True)
        self.assertIn('echo SECRET', private['actions'][0]['detail'])
        self.assertNotIn('reasoning', json.dumps(private))
        self.assertEqual(private['actions'][1]['detail'], 'SECRET')
        self.assertEqual(result['actions'][0]['status'], 'failed')
        self.assertEqual(len(result['actions']), 2)

    def test_all_attempts_once_final_usage_preferred_and_unknown_retained(self):
        self.job('build', {'input_tokens': 100, 'cached_input_tokens': 40, 'output_tokens': 10})
        path = self.job('review', {'input_tokens': 200, 'cached_input_tokens': 70, 'output_tokens': 20})
        self.events(path, {'type': 'turn.completed', 'usage': {'input_tokens': 9999}})
        self.job('retry', status='running')
        from ledger_fixture import seed
        seed(self.queue, [{'id': 'build', 'packages': ['example'], 'done': 'today'},
                          {'id': 'retry', 'packages': ['example'], 'executor': 'codex-cli'}])
        first = activity.snapshot(self.queue)
        second = activity.snapshot(self.queue)
        self.assertEqual(len(first['jobs']), 3)
        self.assertEqual(first['jobs'], second['jobs'])
        self.assertEqual(sum(j['usage']['input_tokens'] or 0 for j in first['jobs']), 300)
        self.assertEqual(next(j for j in first['jobs'] if j['id'] == 'retry')['usage_source'], 'unknown')
        self.assertIn('retry', first['live'])

    def test_live_usage_updates_and_partial_last_line_is_ignored(self):
        path = self.job('live', status='running')
        (path / 'events.jsonl').write_text('{"type":"turn.completed","usage":')
        self.assertEqual(activity.snapshot(self.queue)['jobs'][0]['usage_source'], 'unknown')
        (path / 'events.jsonl').write_text(json.dumps({'type': 'turn.completed', 'usage': {
            'input_tokens': 50, 'cached_input_tokens': 20, 'output_tokens': 5}}) + '\n')
        activity._CACHE[str(self.queue)]['at'] = 0
        self.assertEqual(activity.snapshot(self.queue)['jobs'][0]['usage']['input_tokens'], 50)

    def test_slow_history_refresh_keeps_serving_live_data(self):
        self.job('live', status='running')
        from ledger_fixture import seed
        seed(self.queue, [{'id': 'live', 'packages': ['example'], 'executor': 'codex-cli'}])
        initial = activity.snapshot(self.queue)
        cached = activity._CACHE[str(self.queue)]
        cached['at'] = 0
        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()
        refresh = activity.refresh_history

        def delayed_refresh(*args):
            started.set()
            try:
                release.wait(5)
                refresh(*args)
            finally:
                finished.set()

        with patch.object(activity, 'refresh_history', side_effect=delayed_refresh) as worker:
            try:
                first = activity.snapshot(self.queue, background=True)
                self.assertTrue(started.wait(5))
                second = activity.snapshot(self.queue, background=True)
                self.assertEqual(first['jobs'], initial['jobs'])
                self.assertEqual(second['jobs'], first['jobs'])
                self.assertIn('live', second['live'])
                worker.assert_called_once()
            finally:
                release.set()
                self.assertTrue(finished.wait(5))

    def test_cli_count_requires_spawn_and_excludes_runtime_scripts(self):
        path = self.job('launched')
        self.write(path / 'worker.json', {'pid': 123, 'started': '2026-10-24T08:00:00Z'})
        self.job('prelaunch-failure', status='failed')
        probe = self.job('probe')
        metadata = json.loads((probe / 'job.json').read_text())
        metadata['contract'] = {'runtime_preflight': {'source_job': 'launched'}}
        self.write(probe / 'job.json', metadata)
        self.write(probe / 'worker.json', {'pid': 124})
        jobs = activity.snapshot(self.queue)['jobs']
        self.assertEqual(sum(j.get('cli_calls', 0) for j in jobs), 1)

    def test_external_symlink_and_path_traversal_rejected(self):
        path = self.job('safe')
        (path / 'events.jsonl').unlink()
        (path / 'events.jsonl').symlink_to('/etc/passwd')
        self.assertEqual(activity.activity(self.queue, 'safe')['actions'], [])
        self.assertEqual(activity.activity(self.queue, '../unsafe')['actions'], [])
        (path / 'job.json').unlink()
        (path / 'job.json').symlink_to('/etc/passwd')
        self.assertEqual(activity.snapshot(self.queue)['jobs'], [])


if __name__ == '__main__':
    unittest.main()
