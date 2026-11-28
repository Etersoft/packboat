#!/usr/bin/env python3
"""Offline checks: the buttons of the board run gita at once, as before; the automatic girar writes of the board
(chain gita deps, removal of test rebuild and group member tasks) are command jobs the dispatcher runs without a
model; the executor runs a request at most once."""

from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import settings
import board_external_actions as external
import board_event_execution as execution

external.OVERVIEW_SECONDS = 0  # the board's short memo would hide the markers the tests write


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, BIN / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


board = load('external_board', 'review-board.py')
dispatcher = load('external_dispatcher', 'board-dispatcher.py')
events = load('external_events', 'board-events.py')
agents = load('external_agents', 'board-agents.py')


def writes(command):
    """Whether COMMAND would change girar (read-only dry runs and status refreshes are fine)."""
    words = [str(w) for w in command]
    script = next((Path(w).name for w in words[1:2]), '')
    if words and Path(words[0]).name in ('gita', 'ssh', 'rpmbs'):
        return True
    if script == 'branch-watch.py':
        return any(w in words for w in ('send', 'resync', 'chain')) and '--dry-run' not in words
    if script == 'rdeps-task.py':
        return ('create' in words or 'cleanup' in words) and '--dry-run' not in words
    return False


class Recorder:
    def __init__(self, stdout=''):
        self.commands, self.stdout = [], stdout

    def run(self, command, *args, **kwargs):
        self.commands.append([str(c) for c in command])
        out = self.stdout(command) if callable(self.stdout) else self.stdout
        return subprocess.CompletedProcess(command, 0, out, '')


def journal(queue):
    path = queue / 'review-events.jsonl'
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def row(task, state='TESTED', branch='sisyphus'):
    return {'task': task, 'state': state, 'try': '1', 'branch': branch, 'subtasks': '[test-only] sample.git=1.0-alt1',
            'test_only': True, 'items': [{'pkgname': 'sample', 'approved_by': ['cas'], 'disapproved_by': []}], 'message': ''}


class Board(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=settings.tmp_dir())
        self.addCleanup(self.tmp.cleanup)
        self.queue = Path(self.tmp.name)
        (self.queue / 'evidence').mkdir()
        (self.queue / 'history').mkdir()
        self.board = board.Board(self.queue)
        self.rows = [row(1001), row(1002), row(2001, branch='p11')]
        self.recorder = Recorder()
        for mock in (patch.object(self.board, 'gita_ls', lambda force=False, wait=True: (self.rows, None)),
                     patch.object(self.board, 'review', lambda kind='tasks': []),
                     patch.object(self.board, 'refresh_after_change', lambda: None),
                     patch.object(board.subprocess, 'run', self.recorder.run),
                     patch.object(board, 'HISTORY', self.queue / 'history')):
            mock.start()
            self.addCleanup(mock.stop)

    def requests(self):
        return [e for e in journal(self.queue) if e['kind'] == external.KIND]

    def contract_of(self, event):
        line = json.dumps(event, ensure_ascii=False)
        record = {'sha256': execution.digest(line), 'line': 1, 'event': event, 'job_id': external.job_id(event)}
        return dispatcher.contract(execution.make_contract(self.queue, record))

    def test_buttons_run_gita_at_once(self):
        # a press is the user's decision: no job, gita right away with its output in the answer
        self.assertEqual(self.board.action(1002, 'run', 'again', 'lav')[0], 200)
        self.assertEqual(self.board.action(2001, 'rm', '', 'lav')[0], 200)
        self.assertEqual(self.recorder.commands, [['gita', 'run', '1002', '-m', 'again'], ['gita', 'rm', '2001']])
        self.assertEqual([e['kind'] for e in journal(self.queue)], ['run', 'rm'])
        self.assertEqual(self.requests(), [])

    def test_chain_is_a_command_job_and_a_failure_is_retried_a_few_times(self):
        self.board.branch_links = {2001: {'task': 2001}}

        def chain(records, rows, done=None, dry_run=False):
            self.assertTrue(dry_run)
            return [] if 1001 in (done or {}).get('2001', []) else [(2001, [1001], 0, [])]
        with patch.object(board.BRANCH, 'chain', chain):
            self.assertEqual(self.board.chain_jobs(), [2001])
            spec = self.contract_of(self.requests()[0])
            self.assertEqual(self.board.chain_jobs(), [])  # queued: not again
            for attempt in range(board.Board.CHAIN_TRIES):
                last = self.requests()[-1]['request']
                path = external.marker_path(self.queue, last)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps({'request': last, 'started': external.now(), 'finished': external.now(), 'rc': 1}))
                self.board.chain_jobs()
        self.assertEqual(len(self.requests()), board.Board.CHAIN_TRIES)  # failed ones again, then no more
        self.assertTrue(all(not writes(c) for c in self.recorder.commands))
        self.assertEqual(spec['authorized_actions'], ['girar-deps'])
        self.assertEqual(spec['external_request']['action'], 'girar-deps')
        self.assertEqual(spec['role_file'], str(external.EXECUTOR))

    def test_rdeps_cleanup_is_a_command_job(self):
        (self.queue / 'evidence/rdeps-tasks.json').write_text(json.dumps({'1001': {'task': 9001}}))
        self.recorder.stdout = lambda command: '[{"main": 1001, "task": 9001, "state": "DONE"}]' if 'cleanup' in command else ''
        self.board.rdeps_jobs()
        self.board.rdeps_jobs()
        self.assertEqual([(r['action'], r['trigger'], r['params']) for r in self.requests()],
                         [('rdeps-cleanup', 'auto', {'mains': [1001]})])
        self.assertTrue(all(not writes(c) for c in self.recorder.commands))
        self.assertEqual(self.contract_of(self.requests()[0])['authorized_actions'], ['task-remove'])

    def test_group_cleanup_is_a_command_job_once(self):
        by_task = {r['task']: r for r in self.rows}
        self.board.cleanup_group(3001, [1001, 1002], by_task)
        self.board.cleanup_group(3001, [1001, 1002], by_task)
        self.assertEqual([(r['action'], r['task'], r['params']) for r in self.requests()],
                         [('group-cleanup', 3001, {'tasks': [1001, 1002]})])
        self.assertEqual(self.recorder.commands, [])


class Contracts(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=settings.tmp_dir())
        self.addCleanup(self.tmp.cleanup)
        self.queue = Path(self.tmp.name)

    def spec(self, **change):
        event = {'at': 'x', 'kind': external.KIND, 'task': 7, **external.request('girar-deps', 7, deps=[5])}
        record = {'sha256': 'a' * 64, 'line': 1, 'event': event, 'job_id': 'event-exec-' + 'a' * 40}
        return dict(external.contract(self.queue, record, execution), **change)

    def test_one_action_and_the_executor_only(self):
        dispatcher.contract(self.spec())
        for bad in (dict(authorized_actions=['girar-deps', 'package-build']), dict(authorized_actions=['task-remove']),
                    dict(role_file=str(settings.roles_dir() / 'board-routing.md'))):
            with self.assertRaises(ValueError):
                dispatcher.contract(self.spec(**bad))
        with self.assertRaises(ValueError):  # the authorized action without its request
            dispatcher.contract({k: v for k, v in self.spec().items() if k != 'external_request'})

    def test_only_automatic_requests(self):
        with self.assertRaises(ValueError):
            external.request('girar-deps', 7, trigger='button')
        self.assertNotIn('commit', external.ACTIONS)

    def test_light_jobs_take_no_build_slot(self):
        self.assertTrue(dispatcher.light({'contract': self.spec()}))
        self.assertFalse(dispatcher.light({'contract': {'authorized_actions': ['package-build']}}))
        self.assertEqual([r['id'] for r in agents.running([{'id': 'a'}, {'id': 'b', 'light': True}])], ['a'])

    def test_result_kinds_are_done_by_the_board(self):
        self.assertLessEqual(external.RESULT_KINDS, events.DONE_BY_BOARD)
        self.assertNotIn(external.KIND, events.DONE_BY_BOARD)


class CommandJob(unittest.TestCase):
    """The dispatcher's supervisor runs the executor itself: no codex, the outcome from its exit code."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=settings.tmp_dir())
        self.addCleanup(self.tmp.cleanup)
        self.queue = Path(self.tmp.name)

    def job(self, code):
        event = {'at': external.now(), 'kind': external.KIND, 'task': 7, **external.request('girar-deps', 7, deps=[5])}
        record = {'sha256': 'c' * 64, 'line': 1, 'event': event, 'job_id': 'job-1'}
        spec = external.contract(self.queue, record, execution)
        path = self.queue / 'evidence/cli-jobs/job-1'
        path.mkdir(parents=True)
        ident = spec['external_request']['request']
        mark = external.marker_path(self.queue, ident)
        mark.parent.mkdir(parents=True, exist_ok=True)
        mark.write_text(json.dumps({'request': ident, 'started': 'x', 'finished': 'y', 'rc': code, 'output': 'gita said'}))
        seen = []

        class Child:
            pid = 1

            def wait(self):
                return code

        def popen(command, **kwargs):
            seen.append(command)
            return Child()
        with patch.object(dispatcher.subprocess, 'Popen', popen):
            dispatcher.supervise_command(path, {'contract': spec}, os.open(os.devnull, os.O_RDONLY))
        return seen, dispatcher.read(path / 'result.json'), dispatcher.read(path / 'receipt.json')

    def test_success_and_failure_without_a_model(self):
        seen, result, receipt = self.job(0)
        self.assertEqual(seen[0][1:3], [str(external.EXECUTOR), 'run'])
        self.assertEqual(Path(seen[0][0]).name.split('.')[0].rstrip('0123456789'), 'python')  # no codex/claude
        self.assertEqual((result['status'], receipt['exit_code'], receipt['command_exit']), ('done', 0, 0))
        dispatcher.validate_result(result)

    def test_failed_action_is_done_with_the_error(self):
        _, result, _ = self.job(1)
        self.assertEqual(result['status'], 'done')
        self.assertTrue(result['summary'].startswith('Ошибка'))

    def test_refused_is_blocked(self):
        _, result, _ = self.job(3)
        self.assertEqual(result['status'], 'blocked')


class Executor(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=settings.tmp_dir())
        self.addCleanup(self.tmp.cleanup)
        self.queue = Path(self.tmp.name)
        self.commands = []

    def add(self, action, task=7, trigger='auto', **params):
        record = {'at': external.now(), 'kind': external.KIND, 'task': task,
                  **external.request(action, task, None, trigger, **params)}
        with open(self.queue / 'review-events.jsonl', 'a') as stream:
            stream.write(json.dumps(record, ensure_ascii=False) + '\n')
        return record['request']

    def fake(self, code=0, out='ok'):
        def run(command, **kwargs):
            self.commands.append([str(c) for c in command])
            return subprocess.CompletedProcess(command, code, out, '')
        return patch.object(external.subprocess, 'run', run)

    def results(self):
        return [e for e in journal(self.queue) if e['kind'] != external.KIND]

    def test_runs_once(self):
        ident = self.add('girar-deps', deps=[5])
        with self.fake():
            self.assertEqual(external.execute(self.queue, ident), 0)
            self.assertEqual(external.execute(self.queue, ident), 3)
        self.assertEqual(len(self.commands), 1)
        self.assertEqual(self.commands[0][2:], ['chain', '--task', '7'])
        self.assertEqual([(r['kind'], r['rc'], r['request']) for r in self.results()], [('branch-chain', 0, ident)])

    def test_failure_is_final(self):
        ident = self.add('rdeps-cleanup', None, mains=[1001])
        with self.fake(code=1):
            self.assertEqual(external.execute(self.queue, ident), 1)
        self.assertEqual(self.commands[0][2:], ['cleanup', '1001', '--queue', str(self.queue)])
        self.assertEqual(external.status(self.queue, ident)['state'], 'finished')

    def test_unknown_or_interrupted_is_refused(self):
        with self.fake():
            self.assertEqual(external.execute(self.queue, 'girar-deps-7-x-abc'), 3)
        ident = self.add('girar-deps', deps=[5])
        path = external.marker_path(self.queue, ident)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({'request': ident, 'started': external.now(), 'pid': 999999999}))
        self.assertEqual(external.status(self.queue, ident)['state'], 'ambiguous')
        with self.fake():
            self.assertEqual(external.execute(self.queue, ident), 3)
        self.assertEqual(self.commands, [])

    def test_group_cleanup_removes_only_removable(self):
        ident = self.add('group-cleanup', 3001, tasks=[1001, 1002])
        removed = []
        with patch('girar_tasks.task_rows', lambda fresh=False: [row(1001), row(1002, state='DONE')]), \
                patch('girar_tasks.remove', lambda task, timeout=0, log=print: removed.append(task) or True):
            self.assertEqual(external.execute(self.queue, ident), 0)
        self.assertEqual(removed, [1001])
        self.assertEqual(self.results()[0]['kind'], 'group-cleanup')


class RdepsCleanup(unittest.TestCase):
    def test_dry_run_lists_only_and_writes_nothing(self):
        rdeps = load('external_rdeps', 'rdeps-task.py')
        with tempfile.TemporaryDirectory(dir=settings.tmp_dir()) as tmp:
            queue = Path(tmp)
            (queue / 'evidence').mkdir()
            records = {'1': {'task': 11}, '2': {'task': 22}, '3': {'task': 33, 'removed': 'x'}}
            (queue / 'evidence/rdeps-tasks.json').write_text(json.dumps(records))
            states = {1: 'DONE', 11: 'TESTED', 2: 'TESTED', 22: 'TESTED'}
            with patch.object(rdeps, 'task_info', lambda task: {'state': states.get(int(task))}), \
                    patch.object(rdeps, 'remove', lambda *a, **k: self.fail('dry run removed a task')), \
                    patch('builtins.print') as shown:
                self.assertEqual(rdeps.cleanup(queue, dry_run=True, as_json=True), 0)
            self.assertEqual(json.loads(shown.call_args.args[0]), [{'main': 1, 'task': 11, 'state': 'DONE'}])
            self.assertEqual(json.loads((queue / 'evidence/rdeps-tasks.json').read_text()), records)


if __name__ == '__main__':
    unittest.main()
