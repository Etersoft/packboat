#!/usr/bin/env python3
"""Offline dispatcher tests and a repeatable fake-worker pilot; never runs real Codex."""

from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import settings
import argparse
import hashlib
import importlib.util
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPT = BIN.joinpath('board-dispatcher.py').resolve()
BOARD = SCRIPT.with_name('board-agents.py')
SPEC = importlib.util.spec_from_file_location('dispatcher', SCRIPT)
dispatcher = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(dispatcher)

FAKE = '''#!/usr/bin/env python3
import json, pathlib, sys, time
args = sys.argv[1:]
result = pathlib.Path(args[args.index('--output-last-message') + 1])
directory = result.parent
prompt = sys.stdin.read()
(directory / 'captured.json').write_text(json.dumps({'argv': args, 'prompt': prompt}) + '\\n')
mode_file = pathlib.Path(args[args.index('--cd') + 1]) / 'mode'
mode = mode_file.read_text().strip() if mode_file.exists() else 'done'
print(json.dumps({'type': 'thread.started', 'thread_id': 'fake-thread'}), flush=True)
if mode == 'wait':
    while not (directory / 'release').exists():
        time.sleep(0.03)
if mode == 'invalid':
    result.write_text('broken JSON\\n')
elif mode != 'missing':
    result.write_text(json.dumps({'status': mode if mode in ('blocked', 'needs-input') else 'done',
        'summary': 'Fake worker completed', 'artifacts': [], 'checks': ['fake check'], 'next_action': ''}) + '\\n')
print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 17, 'output_tokens': 5}}), flush=True)
sys.exit(7 if mode == 'nonzero' else 0)
'''


def setup(directory):
    directory.mkdir(parents=True, exist_ok=True)
    cwd = directory / 'workspace $(touch INJECTED); with spaces'
    cwd.mkdir()
    role = directory / 'role with spaces.md'
    role.write_text('Inspect the named local input only. Do not modify packages.\n')
    artifact = cwd / 'input.txt'
    artifact.write_text('fake fixture\n')
    fake = directory / 'fake codex; harmless'
    fake.write_text(FAKE)
    fake.chmod(0o755)
    config = directory / 'settings.md'
    # the keys of the suite's own config (tests/test-board.sh: a fresh STATE_DIR) stay, these follow
    outer = Path(os.environ['PACKBOAT_CONFIG']).read_text() if os.environ.get('PACKBOAT_CONFIG') else ''
    config.write_text('AGENT_CONCURRENCY: 2\nAGENT_MAX_LOAD: 100000\nAGENT_MIN_MEM_GB: 0.001\n' + outer)
    spec = {'id': 'fake-pilot', 'description': 'Explicit fake-worker pilot', 'cwd': str(cwd),
            'role_file': str(role), 'prompt': 'Read input.txt; literal $(touch INJECTED) `false` -p is text.',
            'model': 'gpt-6-luna', 'reasoning_effort': 'low', 'sandbox': 'read-only',
            'allowed_scope': ['Read input.txt and return a structured report; no publication.'],
            'input_artifacts': [str(artifact)], 'expected_outcome': 'Report the input inspection.', 'packages': []}
    contract = directory / 'contract.json'
    contract.write_text(json.dumps(spec, indent=2) + '\n')
    return spec, fake, config, contract


def wait_for(predicate, seconds=10):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.03)
    raise AssertionError('timed out waiting for fake worker')


class DispatcherTest(unittest.TestCase):
    def setUp(self):
        # Use the inherited temporary workspace; no CLI path override.
        self.temp = tempfile.TemporaryDirectory(prefix='dispatcher-test-', dir=TEST_ROOT)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.spec, self.fake, config, self.contract = setup(self.root)
        self.env = dict(os.environ, PACKBOAT_CONFIG=str(config), PYTHONDONTWRITEBYTECODE='1')
        self.queue = self.root / 'queue'
        self.path = dispatcher.job_dir(self.queue, self.spec['id'])
        approval = patch.object(dispatcher.settings, 'get', side_effect=lambda key: {
            'PACKAGE_WORKER_APPROVAL_ROUTING': 'inherit', 'PACKAGE_WORKER_SANDBOX': 'workspace-write'}.get(key))
        approval.start()
        self.addCleanup(approval.stop)
        paths = patch.object(dispatcher.settings, 'get_list', return_value=[])
        paths.start()
        self.addCleanup(paths.stop)
        for key, value in (('limit', lambda: 2), ('busy_host', lambda: '')):
            p = patch.object(dispatcher.agents, key, value)
            p.start()
            self.addCleanup(p.stop)

    def cli(self, *args, script=SCRIPT):
        return subprocess.run([sys.executable, str(script), '--queue', str(self.queue), *args],
                              env=self.env, capture_output=True, text=True, timeout=15)

    def enqueue(self):
        dispatcher.enqueue(self.queue, self.spec)

    def test_diagnostic_uses_configured_runtime_without_package_authority(self):
        diagnostic = dict(self.spec, sandbox='workspace-write',
            role_file=str(dispatcher.settings.roles_dir() / 'board-blocker.md'),
            diagnostic_source={'job_id': 'original', 'event': 'a' * 64})
        diagnostic = dispatcher.contract(diagnostic)
        with patch.object(dispatcher.settings, 'get', side_effect=lambda key:
                          'danger-full-access' if key == 'PACKAGE_WORKER_SANDBOX' else None):
            argv = dispatcher.argv_for({'contract': diagnostic}, self.path, str(self.fake))
        self.assertEqual(argv[argv.index('--sandbox') + 1], 'danger-full-access')
        self.assertFalse(diagnostic.get('authorized_actions'))
        with self.assertRaises(ValueError):
            dispatcher.contract(dict(diagnostic, authorized_actions=['package-build']))

    def test_waiting_prerequisite_does_not_block_ready_job(self):
        waiting = dict(self.spec, id='waiting-branch', sandbox='workspace-write',
                       authorized_actions=['branch-send'], prerequisite_task=123)
        dispatcher.enqueue(self.queue, waiting)
        self.enqueue()
        with patch('girar_tasks.task_info', return_value={'repo': 'sisyphus', 'state': 'FAILED'}):
            selected = dispatcher.claim(self.queue)
        self.assertEqual(dispatcher.read(selected / 'job.json')['id'], self.spec['id'])
        self.assertEqual([j['id'] for j in dispatcher.board_ledger.queue_rows(self.queue)], ['waiting-branch'])

    def test_external_action_job_takes_no_build_slot(self):
        # an automatic girar write (board_external_actions.py: a command job) starts while the builds fill every place
        import board_external_actions as external
        event = {'at': 'x', 'kind': external.KIND, 'task': 7, **external.request('girar-deps', 7, deps=[5])}
        light = external.contract(self.queue, {'sha256': 'a' * 64, 'line': 1, 'event': event, 'job_id': 'light-1'}, None)
        self.enqueue()
        dispatcher.enqueue(self.queue, light)
        dispatcher.enqueue(self.queue, dict(light, id='light-2'))
        self.assertEqual(self.queued_ids()[:2], ['light-1', 'light-2'])  # to the head of the queue
        with patch.object(dispatcher.agents, 'limit', lambda: 0), patch.object(dispatcher.agents, 'busy_host', lambda: 'busy'):
            selected = dispatcher.claim(self.queue)
            self.assertEqual(selected.name, 'light-1')
            self.assertIsNone(dispatcher.claim(self.queue))  # EXTERNAL_ACTION_CONCURRENCY: one at a time
        self.assertEqual(self.queued_ids(), ['light-2', self.spec['id']])

    def run_job(self, mode='done'):
        (Path(self.spec['cwd']) / 'mode').write_text(mode + '\n')
        self.enqueue()
        return dispatcher.run(self.queue, None, str(self.fake))

    def test_session_resume_keeps_sandbox_policy_and_falls_back_without_session(self):
        thread = '01a1936b-0820-70f1-976f-4804511bf037'
        home = self.root / 'home'
        rollout = home / '.codex/sessions/2026/10/31' / f'rollout-2026-10-31T22-23-47-{thread}.jsonl'
        cache = self.root / 'cache'
        cache.mkdir()
        spec = dict(self.spec, sandbox='workspace-write', authorized_actions=['upstream-pr'])
        job = {'contract': spec, 'session': {'from': 'old', 'thread': thread, 'prompt': 'answer'}}
        with patch.object(dispatcher.Path, 'home', return_value=home), \
                patch.object(dispatcher.settings, 'get_list', return_value=[str(cache)]):
            fresh = dispatcher.argv_for(job, self.path, str(self.fake))
            self.assertNotIn('resume', fresh)  # no stored session: a fresh one
            rollout.parent.mkdir(parents=True)
            rollout.write_text('')
            argv = dispatcher.argv_for(job, self.path, str(self.fake))
            self.assertEqual(argv[1:3], ['exec', 'resume'])
            self.assertEqual(argv[-2:], [thread, '-'])
            self.assertNotIn('--sandbox', argv)
            self.assertIn('sandbox_mode="workspace-write"', argv)
            roots = next(a for a in argv if a.startswith('sandbox_workspace_write.writable_roots='))
            self.assertIn(str(cache.resolve()), roots)
            self.assertIn('--output-schema', argv)
            self.assertNotIn('resume', dispatcher.argv_for(dict(job, session=None), self.path, str(self.fake)))

    def test_explicit_write_roots_preserve_sandbox_and_readonly_jobs(self):
        cache = self.root / 'cache'
        cache.mkdir()
        with patch.object(dispatcher.settings, 'get_list', return_value=[str(cache), str(cache)]):
            spec = dict(self.spec, sandbox='workspace-write', authorized_actions=['upstream-pr'])
            argv = dispatcher.argv_for({'contract': spec}, self.path, str(self.fake))
            self.assertEqual(argv.count('--add-dir'), 1)
            self.assertEqual(argv[argv.index('--add-dir') + 1], str(cache.resolve()))
            self.assertEqual(argv[argv.index('--sandbox') + 1], 'workspace-write')
            readonly = dispatcher.argv_for({'contract': self.spec}, self.path, str(self.fake))
            self.assertNotIn('--add-dir', readonly)
        for value in (['/'], ['relative-path'], [str(self.root / 'absent')]):
            with self.subTest(value=value), patch.object(dispatcher.settings, 'get_list', return_value=value):
                with self.assertRaises(ValueError):
                    dispatcher.argv_for({'contract': spec}, self.path, str(self.fake))

    def test_success_scope_argv_usage(self):
        state, code = self.run_job()
        self.assertEqual((state['status'], code), ('done', 0))
        self.assertEqual(state['turn_usage'], [{'input_tokens': 17, 'output_tokens': 5}])
        captured = dispatcher.read(self.path / 'captured.json')
        argv = captured['argv']
        self.assertEqual(argv[0], 'exec')
        self.assertEqual(argv[-1], '-')
        self.assertEqual(argv[argv.index('--cd') + 1], self.spec['cwd'])
        self.assertEqual(argv[argv.index('--sandbox') + 1], 'read-only')
        self.assertTrue({'--json', '--output-schema', '--output-last-message'} <= set(argv))
        self.assertFalse({'resume', 'fork', '-p', '--ignore-rules', '--ignore-user-config',
                          '--dangerously-bypass-approvals-and-sandbox'} & set(argv))
        self.assertIn(self.spec['prompt'], captured['prompt'])
        self.assertIn(self.spec['allowed_scope'][0], captured['prompt'])
        self.assertFalse((Path(self.spec['cwd']) / 'INJECTED').exists())
        self.assertTrue(dispatcher.board_ledger.agent_rows(self.queue)[0]['done'])

    def test_package_root_launch_skips_only_git_presence_check(self):
        spec = dict(self.spec, sandbox='workspace-write', authorized_actions=['package-build'])
        with patch.object(dispatcher.settings, 'path', return_value=Path(spec['cwd'])):
            argv = dispatcher.argv_for({'contract': spec}, self.path, str(self.fake))
            self.assertIn('--skip-git-repo-check', argv)
            self.assertEqual(argv[argv.index('--sandbox') + 1], 'workspace-write')
            self.assertFalse({'--dangerously-bypass-approvals-and-sandbox', '--ignore-rules',
                              '--ignore-user-config'} & set(argv))
            # the rpmbs guard hooks run without TUI trust (lav, board codex-hooks-trust)
            self.assertIn('--dangerously-bypass-hook-trust', argv)
            self.assertEqual(argv[argv.index('--add-dir') + 1], str(dispatcher.settings.agents_dir()))
            # and STATE_DIR, its own repository: the queue, histories and the job's result file
            dirs = [argv[i + 1] for i, a in enumerate(argv) if a == '--add-dir']
            self.assertIn(str(Path(dispatcher.settings.state_dir()).resolve()), dirs)
            self.assertEqual(len(dirs), len(set(dirs)))
            generic = dispatcher.argv_for({'contract': self.spec}, self.path, str(self.fake))
            self.assertNotIn('--skip-git-repo-check', generic)
            self.assertIn('--dangerously-bypass-hook-trust', generic)
            self.assertNotIn('--add-dir', generic)
            readonly = dispatcher.argv_for({'contract': dict(spec, sandbox='read-only')}, self.path, str(self.fake))
            self.assertNotIn('--add-dir', readonly)
            checkout = dict(spec, cwd=str(Path(spec['cwd']) / 'package'))
            self.assertNotIn('--skip-git-repo-check', dispatcher.argv_for(
                {'contract': checkout}, self.path, str(self.fake)))

    def test_discovery_does_not_require_an_existing_package_checkout(self):
        spec = dict(self.spec, package_setup='discover')
        prompt = dispatcher.prompt_for({'contract': spec, 'role_text': 'Build the requested new package.'})
        self.assertIn('expected not to be a Git repository', prompt)
        self.assertIn('creating PACKAGE_ROOT/category/package', prompt)
        self.assertIn('Operator resume continues this original new-package scope', prompt)

    def test_package_scope_conflict_stops_before_checkout_or_model(self):
        self.enqueue()
        dispatcher.claim(self.queue)
        job = dispatcher.read(self.path / 'job.json')
        job['contract']['authorized_actions'] = ['package-build']
        dispatcher.write(self.path / 'job.json', job)
        outcome = dict(status='needs-input', summary='Removal bug', artifacts=[], checks=[], next_action='Ask operator')
        with patch.object(dispatcher.package_worker_context, 'prepare', return_value=({}, outcome)), \
                patch.object(dispatcher.package_checkout, 'prepare') as checkout, \
                patch.object(dispatcher.subprocess, 'Popen') as spawn:
            dispatcher.supervise(self.path, -1, str(self.fake))
        checkout.assert_not_called()
        spawn.assert_not_called()
        self.assertFalse(dispatcher.read(self.path / 'receipt.json')['model_started'])
        self.assertEqual(dispatcher.read(self.path / 'result.json')['status'], 'needs-input')

    def test_package_card_policy_reaches_existing_queued_prompt(self):
        self.enqueue()
        dispatcher.claim(self.queue)
        job = dispatcher.read(self.path / 'job.json')
        job['contract']['authorized_actions'] = ['package-build']
        dispatcher.write(self.path / 'job.json', job)
        with (self.root / 'lock').open('w') as lock, \
                patch.object(dispatcher.package_worker_context, 'prepare', return_value=({'request': 'card-only'}, None)), \
                patch.object(dispatcher.package_checkout, 'prepare', return_value=None):
            dispatcher.supervise(self.path, lock.fileno(), str(self.fake))
        prompt = dispatcher.read(self.path / 'captured.json')['prompt']
        self.assertIn('DO NOT read, search, summarize or reconstruct agent journals', prompt)
        self.assertIn('card-only', prompt)
        package_prompt = dispatcher.prompt_for(job)
        self.assertIn('Package-build includes the required local board records', package_prompt)
        self.assertIn('Posting bug comments', package_prompt)
        self.assertEqual(dispatcher.read(self.path / 'receipt.json')['exit_code'], 0)

    def test_automatic_approval_review_is_explicit_and_package_scoped(self):
        package = dict(self.spec, sandbox='workspace-write', authorized_actions=['package-build'])
        for spec in (self.spec, package):
            argv = dispatcher.argv_for({'contract': spec}, self.path, str(self.fake))
            self.assertNotIn('--approve-for-me', argv)
            self.assertIn('--sandbox', argv)
        opted_in = dict(package, approval_routing='automatic-review')
        self.assertEqual(dispatcher.contract(opted_in), opted_in)
        argv = dispatcher.argv_for({'contract': opted_in}, self.path, str(self.fake))
        self.assertIn('--approve-for-me', argv)
        self.assertNotIn('--sandbox', argv)  # These CLI options conflict.
        self.assertFalse({'--yolo', '--dangerously-bypass-approvals-and-sandbox',
                          '--ignore-rules', '--ignore-user-config', '-a'} & set(argv))
        for changes in ({'approval_routing': None}, {'approval_routing': 'never'},
                        {'sandbox': 'read-only'}, {'authorized_actions': []},
                        {'authorized_actions': ['bug-reply']}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                dispatcher.contract(dict(opted_in, **changes))

    def test_package_approval_default_never_changes_readonly_or_generic_jobs(self):
        package = dict(self.spec, sandbox='workspace-write', authorized_actions=['package-build'])
        with patch.object(dispatcher.settings, 'get', side_effect=lambda key: {
                'PACKAGE_WORKER_APPROVAL_ROUTING': 'automatic-review',
                'PACKAGE_WORKER_SANDBOX': 'workspace-write'}.get(key)):
            self.assertEqual(dispatcher.approval_routing(package), 'automatic-review')
            self.assertEqual(dispatcher.approval_routing(self.spec), 'inherit')
            self.assertEqual(dispatcher.approval_routing(dict(self.spec, sandbox='workspace-write')), 'inherit')
            self.assertEqual(dispatcher.approval_routing(dict(package, approval_routing='inherit')), 'inherit')
        with patch.object(dispatcher.settings, 'get', return_value='unsafe-mode'):
            with self.assertRaises(ValueError):
                dispatcher.argv_for({'contract': package}, self.path, str(self.fake))

    def test_full_access_requires_explicit_package_setting_and_preserves_research(self):
        package = dict(self.spec, sandbox='workspace-write', authorized_actions=['package-build'])
        with patch.object(dispatcher.settings, 'get', side_effect=lambda key: {
                'PACKAGE_WORKER_APPROVAL_ROUTING': 'inherit',
                'PACKAGE_WORKER_SANDBOX': 'danger-full-access'}.get(key)):
            argv = dispatcher.argv_for({'contract': package}, self.path, str(self.fake))
            self.assertEqual(argv[argv.index('--sandbox') + 1], 'danger-full-access')
            self.assertNotIn('--approve-for-me', argv)
            self.assertNotIn('--dangerously-bypass-approvals-and-sandbox', argv)
            self.assertEqual(dispatcher.effective_sandbox(self.spec), 'read-only')
            self.assertEqual(dispatcher.effective_sandbox(dict(self.spec, sandbox='workspace-write')),
                             'workspace-write')
            with self.assertRaises(ValueError):
                dispatcher.argv_for({'contract': dict(package, approval_routing='automatic-review')},
                                    self.path, str(self.fake))

    def test_prelaunch_access_records_failure_without_starting_model(self):
        import board_runtime_checks
        with patch.object(dispatcher, 'effective_sandbox', return_value='danger-full-access'), \
                patch.object(dispatcher, 'approval_routing', return_value='inherit'), \
                patch.object(board_runtime_checks, 'checks', side_effect=ValueError('DNS unavailable')):
            with self.assertRaisesRegex(OSError, 'before model launch'):
                dispatcher.prelaunch_access(self.spec, self.path, self.root)
        self.assertEqual(json.loads((self.path / 'result.json').read_text())['status'], 'blocked')
        self.assertEqual(json.loads((self.path / 'access-preflight.json').read_text())['status'], 'failed')

    def test_checkout_preflight_failure_does_not_pause_queue(self):
        import board_runtime_checks
        import board_queue_health
        with patch.object(dispatcher, 'effective_sandbox', return_value='danger-full-access'), \
                patch.object(dispatcher, 'approval_routing', return_value='inherit'), \
                patch.object(board_runtime_checks, 'checks', side_effect=
                             board_runtime_checks.CheckoutPreflightError('No configured Git remote')):
            with self.assertRaises(OSError):
                dispatcher.prelaunch_access(self.spec, self.path, self.root)
        result = json.loads((self.path / 'result.json').read_text())
        self.assertEqual(result['status'], 'blocked')
        self.assertNotIn('SYSTEM_BLOCKER', result['next_action'])
        self.assertFalse(board_queue_health.report(self.root, self.path, result))
        self.assertFalse((self.root / 'queue-health.json').exists())
        self.assertEqual(json.loads((self.path / 'access-preflight.json').read_text())['failure_scope'], 'checkout')

    def test_prelaunch_access_preserves_restricted_jobs(self):
        import board_runtime_checks
        with patch.object(board_runtime_checks, 'checks') as checks:
            dispatcher.prelaunch_access(self.spec, self.path, self.root)
            checks.assert_not_called()

    def test_prelaunch_hasher_failure_blocks_before_model(self):
        import board_runtime_checks
        with patch.object(dispatcher, 'effective_sandbox', return_value='danger-full-access'), \
                patch.object(dispatcher, 'approval_routing', return_value='inherit'), \
                patch.object(board_runtime_checks, 'checks'), \
                patch.object(board_runtime_checks, 'hasher_checks', side_effect=ValueError('Hasher chroot group')):
            with self.assertRaisesRegex(OSError, 'Hasher chroot group'):
                dispatcher.prelaunch_access(self.spec, self.path, self.root)
        self.assertEqual(json.loads((self.path / 'access-preflight.json').read_text())['status'], 'failed')

    def batch_jobs(self, modes):
        for index, mode in enumerate(modes):
            cwd = self.root / f'job-{index}'
            cwd.mkdir()
            (cwd / 'mode').write_text(mode + '\n')
            dispatcher.enqueue(self.queue, dict(self.spec, id=f'job-{index}', cwd=str(cwd)))

    def batch_cli(self, bound):
        return self.cli('batch', '--max-jobs', str(bound), '--codex', str(self.fake))

    def queued_ids(self):
        return [job['id'] for job in dispatcher.board_ledger.queue_rows(self.queue)]

    def test_batch_bound_includes_ordinary_jobs(self):
        self.batch_jobs(['done', 'done', 'done'])
        with dispatcher.board_ledger.ledger(self.queue) as tx:
            dispatcher.board_ledger.enqueue(tx, {'id': 'legacy', 'description': 'legacy', 'prompt': 'legacy'}, first=True)
        process = self.batch_cli(2)
        self.assertEqual(process.returncode, 0, process.stderr)
        result = json.loads(process.stdout)
        self.assertEqual(result['stop_reason'], 'max-jobs')
        self.assertEqual([item['id'] for item in result['results']], ['legacy', 'job-0'])
        self.assertEqual(self.queued_ids(), ['job-1', 'job-2'])
        for item in result['results']:
            self.assertEqual(item['status'], 'done')
            self.assertEqual(item['usage'], {'input_tokens': 17, 'output_tokens': 5})
            self.assertTrue((Path(item['evidence_path']) / 'receipt.json').exists())
            self.assertNotIn('prompt', item)
        self.assertFalse(dispatcher.job_dir(self.queue, 'job-2').exists())

    def test_batch_stops_with_partial_progress(self):
        for mode, status, code in [('blocked', 'blocked', 2), ('needs-input', 'needs-input', 3),
                                   ('nonzero', 'failed', 1), ('invalid', 'failed', 1)]:
            with self.subTest(mode=mode):
                self.queue = self.root / ('queue-' + mode)
                # Keep separate workspaces for these independently authorized queues.
                for index, outcome in enumerate(['done', mode, 'done']):
                    cwd = self.root / f'{mode}-{index}'
                    cwd.mkdir()
                    (cwd / 'mode').write_text(outcome + '\n')
                    dispatcher.enqueue(self.queue, dict(self.spec, id=f'job-{index}', cwd=str(cwd)))
                process = self.batch_cli(3)
                self.assertEqual(process.returncode, code, process.stderr)
                result = json.loads(process.stdout)
                self.assertEqual(result['stop_reason'], status)
                self.assertEqual([r['status'] for r in result['results']], ['done', status])
                self.assertEqual(self.queued_ids(), ['job-2'])
                self.assertFalse(dispatcher.job_dir(self.queue, 'job-2').exists())

    def test_batch_idle_capacity_and_host_load(self):
        self.assertEqual(json.loads(self.batch_cli(2).stdout)['stop_reason'], 'idle')
        self.batch_jobs(['done'])
        for key, value in [('limit', lambda: 0), ('busy_host', lambda: 'busy')]:
            with self.subTest(key=key), patch.object(dispatcher.agents, key, value):
                result, code = dispatcher.batch(self.queue, 2, str(self.fake))
                self.assertEqual((result['stop_reason'], code), ('idle', 4))
                self.assertEqual(self.queued_ids(), ['job-0'])
        result, code = dispatcher.batch(self.queue, 2, str(self.fake))
        self.assertEqual((result['stop_reason'], code), ('idle', 4))
        self.assertEqual([r['status'] for r in result['results']], ['done', 'idle'])

    def test_batch_invalid_bound_has_no_side_effects(self):
        for value in ('0', '-1', '1.5', 'bad'):
            with self.subTest(value=value):
                self.assertEqual(self.batch_cli(value).returncode, 2)
                self.assertFalse(self.queue.exists())
        self.assertEqual(self.cli('batch').returncode, 2)
        self.assertFalse(self.queue.exists())

    def test_batch_later_invalid_contract_preserves_results(self):
        self.batch_jobs(['done', 'done', 'done'])
        with dispatcher.board_ledger.ledger(self.queue) as tx:
            job = tx.job('job-1')
            job['contract']['cwd'] = str(self.root / 'absent')
            tx.put_job(job)
        process = self.batch_cli(3)
        self.assertEqual(process.returncode, 1)
        result = json.loads(process.stdout)
        self.assertEqual(result['stop_reason'], 'failed')
        self.assertEqual(result['results'][0]['id'], 'job-0')
        self.assertEqual(result['results'][1]['status'], 'failed')
        self.assertEqual(self.queued_ids(), ['job-1', 'job-2'])

    def test_batch_unconfirmed_completion_retains_reservation(self):
        self.batch_jobs(['done', 'done'])
        with patch.object(dispatcher.subprocess, 'Popen') as popen:
            popen.return_value.wait.return_value = 0  # Supervisor died without a receipt.
            result, code = dispatcher.batch(self.queue, 2, str(self.fake))
        self.assertEqual((result['stop_reason'], code), ('unconfirmed', 4))
        self.assertEqual(result['results'][0]['id'], 'job-0')
        self.assertFalse(dispatcher.board_ledger.agent_rows(self.queue)[0].get('done'))
        self.assertEqual(self.queued_ids(), ['job-1'])

    def test_batch_compact_usage_and_interruption(self):
        state = {'id': 'job-0', 'status': 'done', 'summary': 'x' * 1000,
                 'turn_usage': [{'input_tokens': 2}, {'input_tokens': 3, 'unexpected': 'x' * 1000}]}
        with patch.object(dispatcher, 'run', side_effect=[(state, 0), KeyboardInterrupt]):
            result, code = dispatcher.batch(self.queue, 3, str(self.fake))
        self.assertEqual((result['stop_reason'], code), ('interrupted', 130))
        self.assertEqual(result['results'][0]['usage'], {'input_tokens': 5})
        self.assertEqual(len(result['results'][0]['summary']), 240)

    def test_nonzero_never_success(self):
        state, code = self.run_job('nonzero')
        self.assertEqual((state['status'], state['exit_code'], code), ('failed', 7, 1))

    def test_worker_receives_current_preflight_without_reading_agent_journals(self):
        self.enqueue()
        passed = {'status': 'passed', 'checked_at': '2026-10-24T06:30:00+00:00',
                  'checks': ['hasher-priv user identities accessible']}
        path = dispatcher.claim(self.queue)
        with (path / 'execution.lock').open('a') as lock, patch.object(dispatcher, 'prelaunch_access',
                side_effect=lambda spec, path, checkout: dispatcher.write(path / 'access-preflight.json', passed)):
            self.assertEqual(dispatcher.supervise(path, lock.fileno(), str(self.fake)), 0)
        self.assertEqual(json.loads((path / 'result.json').read_text())['status'], 'done')
        prompt = json.loads((self.path / 'captured.json').read_text())['prompt']
        self.assertIn('hasher-priv user identities accessible', prompt)
        self.assertIn(passed['checked_at'], prompt)
        self.assertIn('run the required build/check through the normal slot selector', prompt)
        self.assertIn('rerun the relevant check in this attempt', prompt)

    def test_package_prompt_distinguishes_canonical_and_submission_remotes(self):
        spec = dict(self.spec, authorized_actions=['package-build'], prompt='Old recipe: gpull gear')
        prompt = dispatcher.prompt_for({'contract': spec, 'role_text': 'Package worker'})
        self.assertIn('For an existing package, run gpull -r gear', prompt)
        self.assertIn('git.alt/origin cannot substitute', prompt)
        self.assertIn('For a new package not yet published in Sisyphus, absence of gear is expected', prompt)
        self.assertIn('This supersedes unconditional gpull commands in older queued recipes', prompt)

    def test_queued_worker_uses_current_role_and_records_launch_text(self):
        self.enqueue()
        current = 'Read and search through altrepo; writes through gita.\n'
        Path(self.spec['role_file']).write_text(current)
        state, code = dispatcher.run(self.queue, None, str(self.fake))
        self.assertEqual((state['status'], code), ('done', 0))
        job = dispatcher.read(self.path / 'job.json')
        self.assertEqual(job['role_text'], current)
        self.assertEqual(job['role_sha256'], hashlib.sha256(current.encode()).hexdigest())
        prompt = (self.path / 'prompt.txt').read_text()
        self.assertIn('Specialist role (current at launch):\n' + current, prompt)

    def test_snapshots_survive_source_changes_and_removal(self):
        self.spec['input_mode'] = 'snapshot'
        first = Path(self.spec['input_artifacts'][0])
        original = 'original UTF-8: привет\r\n'
        first.write_bytes(original.encode('utf-8'))
        second = first.with_name('second.txt')
        second.write_text('second original\n')
        self.spec['input_artifacts'].append(str(second))
        self.enqueue()
        evidence = dispatcher.snapshot_path(self.queue, self.spec['id'])
        saved = evidence.read_bytes()
        first.write_text('replacement\n')
        second.unlink()
        Path(self.spec['role_file']).unlink()
        state, code = dispatcher.run(self.queue, None, str(self.fake))
        self.assertEqual((state['status'], code), ('done', 0))
        self.assertEqual(evidence.read_bytes(), saved)
        self.assertEqual(evidence.stat().st_mode & 0o222, 0)
        snapshots = dispatcher.read(self.path / 'job.json')['input_snapshots']
        self.assertEqual(snapshots[0], {'path': str(first), 'content': original,
            'size_bytes': len(original.encode('utf-8')),
            'sha256': hashlib.sha256(original.encode('utf-8')).hexdigest()})
        self.assertEqual(snapshots[1]['content'], 'second original\n')
        prompt = dispatcher.read(self.path / 'captured.json')['prompt']
        self.assertIn(json.dumps(original, ensure_ascii=False), prompt)
        self.assertNotIn('replacement', prompt)
        self.assertIn('unless required by applicable instructions', prompt)

    def test_snapshot_aggregate_exact_bound_and_overflow(self):
        self.spec['input_mode'] = 'snapshot'
        first = Path(self.spec['input_artifacts'][0])
        first.write_bytes(b'a' * (dispatcher.SNAPSHOT_LIMIT - 2))
        second = first.with_name('second.txt')
        second.write_bytes('я'.encode('utf-8'))
        self.spec['input_artifacts'].append(str(second))
        self.assertEqual(sum(s['size_bytes'] for s in dispatcher.snapshot_inputs(self.spec)),
                         dispatcher.SNAPSHOT_LIMIT)
        second.write_bytes('яя'.encode('utf-8'))
        with self.assertRaisesRegex(ValueError, 'exceed'):
            self.enqueue()
        self.assertFalse(dispatcher.snapshot_path(self.queue, self.spec['id']).exists())
        self.assertEqual(dispatcher.board_ledger.queue_rows(self.queue), [])

    def test_snapshot_rejects_binary_nonregular_and_missing_inputs(self):
        self.spec['input_mode'] = 'snapshot'
        artifact = Path(self.spec['input_artifacts'][0])
        for data in (b'\xff', b'text\0data', b'\x01text'):
            artifact.write_bytes(data)
            with self.subTest(data=data), self.assertRaises(ValueError):
                self.enqueue()
        artifact.unlink()
        for kind in ('missing', 'directory', 'fifo', 'symlink'):
            if kind == 'directory':
                artifact.mkdir()
            elif kind == 'fifo':
                os.mkfifo(artifact)
            elif kind == 'symlink':
                artifact.symlink_to(self.spec['role_file'])
            with self.subTest(kind=kind), self.assertRaises((ValueError, OSError)):
                self.enqueue()
            if kind == 'directory':
                artifact.rmdir()
            elif kind != 'missing':
                artifact.unlink()
        self.assertFalse(dispatcher.snapshot_path(self.queue, self.spec['id']).exists())

    def test_snapshot_tampering_fails_before_reservation(self):
        self.spec['input_mode'] = 'snapshot'
        self.enqueue()
        evidence = dispatcher.snapshot_path(self.queue, self.spec['id'])
        evidence.chmod(0o644)
        evidence.write_text('[]\n')
        with self.assertRaisesRegex(ValueError, 'hash mismatch'):
            dispatcher.claim(self.queue)
        self.assertFalse(self.path.exists())
        self.assertEqual(len(dispatcher.board_ledger.queue_rows(self.queue)), 1)

    def test_snapshot_requires_opt_in_and_read_only(self):
        for change in ({'input_mode': True}, {'input_mode': 'unknown'},
                       {'input_mode': 'snapshot', 'sandbox': 'workspace-write'}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                dispatcher.contract(dict(self.spec, **change))
        self.enqueue()
        queued = dispatcher.board_ledger.queue_rows(self.queue)[0]
        self.assertNotIn('snapshot_sha256', queued)
        self.assertFalse(dispatcher.snapshot_path(self.queue, self.spec['id']).exists())
        Path(self.spec['input_artifacts'][0]).unlink()
        with self.assertRaises(ValueError):
            dispatcher.claim(self.queue)

    def test_explicit_paths_mode_remains_compatible(self):
        self.spec['input_mode'] = 'paths'
        state, code = self.run_job()
        self.assertEqual((state['status'], code), ('done', 0))
        self.assertNotIn('input_snapshots', dispatcher.read(self.path / 'job.json'))

    def test_missing_executable_is_failure(self):
        self.enqueue()
        state, code = dispatcher.run(self.queue, None, str(self.root / 'absent-codex'))
        self.assertEqual((state['status'], state['exit_code'], code), ('failed', 127, 1))

    def test_invalid_result(self):
        state, code = self.run_job('invalid')
        self.assertEqual((state['status'], code), ('failed', 1))

    def test_missing_result(self):
        state, code = self.run_job('missing')
        self.assertEqual((state['status'], code), ('failed', 1))

    def test_blocked(self):
        state, code = self.run_job('blocked')
        self.assertEqual((state['status'], code), ('blocked', 2))

    def test_needs_input(self):
        state, code = self.run_job('needs-input')
        self.assertEqual((state['status'], code), ('needs-input', 3))

    def test_direct_job_reports_its_result_as_an_event(self):
        """A job queued without a board event tells the session how it ended (agent-result)."""
        self.run_job('blocked')
        events = [json.loads(line) for line in (self.queue / 'review-events.jsonl').read_text().splitlines()]
        self.assertEqual([(e['kind'], e['job'], e['status']) for e in events],
                         [('agent-result', self.spec['id'], 'blocked')])

    def test_explicit_owner_handover(self):
        self.enqueue()
        with self.assertRaisesRegex(ValueError, 'managed by dispatcher'):
            dispatcher.agents.take(self.queue)
        dispatcher.board_queue.transfer(self.queue, 'agent')
        with self.assertRaisesRegex(ValueError, 'managed by agent'):
            dispatcher.claim(self.queue)
        taken = dispatcher.agents.take(self.queue, max_start=1)
        self.assertEqual([j['id'] for j in taken], ['fake-pilot'])
        self.assertIn('Inspect the named local input', taken[0]['prompt'])
        self.assertEqual(self.queued_ids(), [])
        with self.assertRaisesRegex(ValueError, 'active workers'):
            dispatcher.board_queue.transfer(self.queue, 'dispatcher')

    def test_claim_normalizes_ordinary_jobs_and_preserves_decision(self):
        decision = {'id': 'operator-answer', 'answer': 'Build it'}
        with dispatcher.board_ledger.ledger(self.queue) as tx:
            dispatcher.board_ledger.enqueue(tx, {'id': 'ordinary', 'description': 'ordinary', 'prompt': 'Inspect inputs',
                                                 'decision': decision})
        path = dispatcher.claim(self.queue)
        job = dispatcher.read(path / 'job.json')
        self.assertEqual(job['contract']['prompt'], 'Inspect inputs')
        self.assertEqual(job['decision'], decision)
        self.assertEqual(dispatcher.board_ledger.agent_rows(self.queue)[0]['decision'], decision)
        self.assertEqual(self.queued_ids(), [])

    def test_owner_handover_refuses_live_service_and_corrupt_state(self):
        import fcntl
        service = self.queue / 'evidence/dispatcher-service'
        service.mkdir(parents=True)
        with (service / 'service.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(ValueError, 'Stop the dispatcher'):
                dispatcher.board_queue.transfer(self.queue, 'agent')
        (self.queue / 'jobs.json').write_text('broken JSON')
        with self.assertRaises(ValueError):
            dispatcher.board_queue.transfer(self.queue, 'agent')
        (self.queue / 'queue-owner.json').write_text('broken JSON')
        with self.assertRaises(ValueError):
            dispatcher.claim(self.queue)

    def test_corrupt_accounting_does_not_create_free_slots(self):
        self.enqueue()
        (self.queue / 'jobs.json').write_text('broken JSON\n')
        with self.assertRaises(ValueError):
            dispatcher.claim(self.queue)
        self.assertEqual((self.queue / 'jobs.json').read_text(), 'broken JSON\n')
        with self.assertRaises(ValueError):  # readers fail closed too: never an empty queue
            dispatcher.board_ledger.queue_rows(self.queue)

    def test_duplicate_enqueue_claim_and_legacy_mutations(self):
        self.enqueue()
        with self.assertRaises(ValueError):
            self.enqueue()
        self.assertNotEqual(self.cli('start', 'fake-pilot', '--description', 'overwrite', script=BOARD).returncode, 0)
        dispatcher.claim(self.queue)
        self.assertIsNone(dispatcher.claim(self.queue))
        with self.assertRaises(ValueError):
            self.enqueue()
        for args in [('done', 'fake-pilot'), ('start', 'fake-pilot', '--description', 'overwrite'),
                     ('enqueue', 'fake-pilot', '--description', 'overwrite', '--prompt-file', self.spec['role_file'])]:
            self.assertNotEqual(self.cli(*args, script=BOARD).returncode, 0)
        self.assertFalse(dispatcher.board_ledger.agent_rows(self.queue)[0].get('done'))
        result = self.cli('recover', 'fake-pilot')
        self.assertEqual(result.returncode, 4)

    def test_contract_rejects_unsafe_options_and_path_traversal(self):
        for key, value in [('id', '../escape'), ('model', '--bypass'), ('sandbox', 'danger-full-access'),
                           ('cwd', 'relative'), ('allowed_scope', []), ('reasoning_effort', 'low"\nx=true')]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                dispatcher.contract(dict(self.spec, **{key: value}))
        with self.assertRaises(ValueError):
            dispatcher.contract(dict(self.spec, extra_args=['--ignore-rules']))

    def test_interruption_keeps_slot_and_recovery_waits_for_worker(self):
        (Path(self.spec['cwd']) / 'mode').write_text('wait\n')
        self.enqueue()
        process = subprocess.Popen([sys.executable, str(SCRIPT), '--queue', str(self.queue), 'run',
                                    '--codex', str(self.fake)], env=self.env,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            wait_for(lambda: (self.path / 'captured.json').exists())
            # A second dispatcher cannot dispatch/recover this still-running worker.
            self.assertEqual(self.cli('run', '--codex', str(self.fake)).returncode, 4)
            batch = self.batch_cli(2)
            self.assertEqual(batch.returncode, 4)
            self.assertEqual(json.loads(batch.stdout)['stop_reason'], 'idle')
            process.kill()  # abrupt dispatcher death, not just the graceful handler
            process.communicate(timeout=5)
            self.assertFalse(dispatcher.board_ledger.agent_rows(self.queue)[0].get('done'))
            self.assertEqual(self.cli('recover', 'fake-pilot').returncode, 4)
        finally:
            (self.path / 'release').touch()
            if process.poll() is None:
                process.send_signal(signal.SIGTERM)
                process.communicate(timeout=5)
        wait_for(lambda: (self.path / 'receipt.json').exists())
        recovered = []

        def recover():
            result = self.cli('recover', 'fake-pilot')
            if result.returncode == 4:
                return False
            recovered.append(result)
            return True

        wait_for(recover)
        self.assertEqual(recovered[0].returncode, 0, recovered[0].stdout + recovered[0].stderr)
        self.assertTrue(dispatcher.board_ledger.agent_rows(self.queue)[0]['done'])

    def test_recovery_fails_job_whose_worker_was_killed(self):
        (Path(self.spec['cwd']) / 'mode').write_text('wait\n')
        self.enqueue()
        process = subprocess.Popen([sys.executable, str(SCRIPT), '--queue', str(self.queue), 'run',
                                    '--codex', str(self.fake)], env=self.env,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            wait_for(lambda: (self.path / 'captured.json').exists() and (self.path / 'worker.json').exists())
            worker = dispatcher.read(self.path / 'worker.json')
            # systemd-oomd kills the dispatcher with its supervisor and worker: nobody writes a receipt
            os.killpg(os.getpgid(worker['supervisor_pid']), signal.SIGKILL)
            process.kill()
            process.communicate(timeout=5)
        finally:
            (self.path / 'release').touch()
        result = []
        wait_for(lambda: result.append(self.cli('recover', 'fake-pilot')) or result[-1].returncode != 4)
        self.assertEqual(result[-1].returncode, 1, result[-1].stdout + result[-1].stderr)
        self.assertEqual(json.loads(result[-1].stdout)['status'], 'failed')
        self.assertEqual(dispatcher.read(self.path / 'receipt.json')['exit_code'], 137)
        self.assertTrue(dispatcher.board_ledger.agent_rows(self.queue)[0]['done'])


def pilot(directory):
    spec, fake, config, contract = setup(directory)
    env = dict(os.environ, PACKBOAT_CONFIG=str(config), PYTHONDONTWRITEBYTECODE='1')
    queue = directory / 'queue'
    for args in [('enqueue', str(contract)), ('run', '--codex', str(fake))]:
        result = subprocess.run([sys.executable, str(SCRIPT), '--queue', str(queue), *args],
                                env=env, capture_output=True, text=True, timeout=15)
        print(result.stdout, end='')
        if result.returncode:
            raise RuntimeError(result.stderr or result.stdout)
    print('Artifacts: ' + str(dispatcher.job_dir(queue, spec['id'])))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pilot-dir', type=Path, help='keep fake pilot artifacts here instead of running tests')
    args = parser.parse_args()
    TEST_ROOT = settings.tmp_dir()
    if not TEST_ROOT.is_dir():
        parser.error('TMPDIR must already exist')
    if args.pilot_dir:
        pilot(args.pilot_dir.resolve())
    else:
        unittest.main(argv=[sys.argv[0]], verbosity=2)
