#!/usr/bin/env python3
"""Offline queue transitions, evidence retention and dispatcher ownership."""

from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import settings
import importlib.util
import io
import json
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from board_dispatcher_service import get_agent_history

spec = importlib.util.spec_from_file_location('board_agents', BIN.joinpath('board-agents.py'))
board = importlib.util.module_from_spec(spec)
spec.loader.exec_module(board)


class Lifecycle(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='board-lifecycle-', dir=settings.tmp_dir())
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        board.board_queue.transfer(self.directory, 'agent')
        self.prompt = self.directory / 'prompt.txt'
        self.prompt.write_text('Complete this task.\n')
        for name, value in (('busy_host', ''), ('limit', 4)):
            mock = patch.object(board, name, return_value=value)
            mock.start()
            self.addCleanup(mock.stop)

    def command(self, *args):
        with (
            patch.object(sys, 'argv', ['board-agents.py', '--queue', str(self.directory), *args]),
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()),
        ):
            return board.main()

    def enqueue(self, ident='job'):
        self.command(
            'enqueue',
            ident,
            '--description',
            ident,
            '--prompt-file',
            str(self.prompt),
            '--model',
            'gpt-6-astra',
            '--type',
            'general-purpose',
            '--package',
            'sample',
        )

    def rows(self, name):
        import board_ledger
        return board_ledger.agent_rows(self.directory) if name == 'agents.json' else board_ledger.queue_rows(self.directory)

    def test_queued_only_completion_preserves_evidence_and_other_jobs(self):
        self.enqueue()
        self.enqueue('other')
        original = self.rows('agent-queue.json')[0]
        self.assertEqual(self.command('done', 'job'), 0)
        agent = self.rows('agents.json')[0]
        self.assertTrue(agent['done'])
        self.assertNotIn('started', agent)
        self.assertEqual(self.command('list'), 0)
        record = get_agent_history(self.directory)['jobs'][0]
        self.assertEqual(record['status'], 'completed')
        self.assertIsNone(record['started'])
        self.assertIsNone(record['duration_seconds'])
        self.assertEqual(record['finished'], agent['done'])
        self.assertEqual({k: agent[k] for k in original}, original)
        self.assertEqual([j['id'] for j in self.rows('agent-queue.json')], ['other'])
        with patch.object(board, 'now', return_value='2099-01-01T00:00:00+00:00'):
            self.assertEqual(self.command('done', 'job'), 0)  # repeating completion rewrites nothing
        self.assertEqual(self.rows('agents.json')[0], agent)

    def test_start_consumes_queue_preserves_metadata_and_done_does_not_relaunch(self):
        self.enqueue()
        original = self.rows('agent-queue.json')[0]
        self.assertEqual(self.command('start', 'job', '--description', 'working'), 0)
        self.assertEqual(self.rows('agent-queue.json'), [])
        agent = self.rows('agents.json')[0]
        for key in ('model', 'type', 'prompt', 'queued', 'packages'):
            self.assertEqual(agent[key], original[key])
        self.assertEqual(self.command('done', 'job', '--next'), 0)
        self.assertTrue(self.rows('agents.json')[0]['done'])
        self.assertEqual(self.rows('agent-queue.json'), [])

    def test_running_with_stale_queue_copy_completion(self):
        self.command('start', 'job', '--description', 'working')
        self.command('note', 'job', 'Completed checks')
        self.enqueue()
        self.enqueue('other')
        before = self.rows('agents.json')[0]
        self.command('done', 'job', '--next', '--max-start', '0')
        agent = self.rows('agents.json')[0]
        self.assertEqual({k: agent[k] for k in before}, before)
        self.assertEqual(agent['prompt'], self.prompt.read_text())
        self.assertTrue(agent['done'])
        self.assertEqual([j['id'] for j in self.rows('agent-queue.json')], ['other'])

    def test_refused_start_keeps_queue(self):
        self.enqueue()
        before = self.rows('agent-queue.json')
        with patch.object(board, 'limit', return_value=0):
            self.assertEqual(self.command('start', 'job', '--description', 'working'), 4)
        self.assertEqual(self.rows('agent-queue.json'), before)
        self.assertEqual(self.rows('agents.json'), [])

    def test_stale_queue_copy_is_never_launched_twice(self):
        self.command('start', 'job', '--description', 'working')
        self.enqueue()
        self.assertEqual(self.rows('agent-queue.json'), [])
        self.assertEqual([a['id'] for a in self.rows('agents.json')], ['job'])

    def test_cli_ownership_in_either_file_blocks_start_and_done(self):
        for filename, state in (('agents.json', 'running'), ('agent-queue.json', 'queued')):
            for command in ('start', 'done'):
                with self.subTest(filename=filename, command=command):
                    # The dispatcher's reservation, written the way the dispatcher writes it.
                    with board.board_ledger.ledger(self.directory) as tx:
                        tx.put_job({'id': 'cli', 'executor': 'codex-cli', 'state': state, 'packages': [],
                                    'queued_at': '2026-10-26T00:00:00+00:00', 'started_at': '2026-10-26T00:00:00+00:00'})
                    before = {name: self.rows(name) for name in ('agents.json', 'agent-queue.json')}
                    args = ['--description', 'working'] if command == 'start' else []
                    with self.assertRaisesRegex(SystemExit, 'board-dispatcher.py'):
                        self.command(command, 'cli', *args)
                    self.assertEqual({name: self.rows(name) for name in before}, before)

    def test_research_is_refused_only_for_the_dispatcher_queue(self):
        args = ('enqueue', 'study', '--description', 'study', '--prompt-file', str(self.prompt), '--kind', 'research')
        board.board_queue.transfer(self.directory, 'dispatcher')
        self.assertEqual(self.command(*args), 2)
        self.assertEqual(self.rows('agent-queue.json'), [])
        board.board_queue.transfer(self.directory, 'agent')
        self.command(*args)
        self.assertEqual([j['id'] for j in self.rows('agent-queue.json')], ['study'])

    def test_package_job_without_type_is_refused_for_the_dispatcher_queue(self):
        args = ('enqueue', 'pkg', '--description', 'pkg', '--prompt-file', str(self.prompt), '--package', 'sample')
        board.board_queue.transfer(self.directory, 'dispatcher')
        self.assertEqual(self.command(*args), 2)
        self.assertEqual(self.rows('agent-queue.json'), [])
        self.command(*args, '--type', 'update')
        self.assertEqual([j['id'] for j in self.rows('agent-queue.json')], ['pkg'])

    def test_unknown_completion_fails_without_creating_record(self):
        self.enqueue('other')
        with self.assertRaisesRegex(SystemExit, 'no agent missing'):
            self.command('done', 'missing')
        self.assertEqual(self.rows('agents.json'), [])
        self.assertEqual([j['id'] for j in self.rows('agent-queue.json')], ['other'])


    def test_live_cli_worker_is_not_stale(self):
        job = self.directory / 'evidence/cli-jobs/x'
        job.mkdir(parents=True)
        agent = {'id': 'x', 'executor': 'codex-cli'}
        (job / 'worker.json').write_text(json.dumps({'pid': 1}))
        self.assertFalse(board.cli_worker_alive(agent, self.directory))
        import os
        with patch.object(Path, 'read_bytes', return_value=f'codex\0{job}/result.json\0'.encode()):
            (job / 'worker.json').write_text(json.dumps({'pid': os.getpid()}))
            self.assertTrue(board.cli_worker_alive(agent, self.directory))
            self.assertFalse(board.cli_worker_alive({'id': 'x'}, self.directory))


if __name__ == '__main__':
    unittest.main()
