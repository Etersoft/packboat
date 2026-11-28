#!/usr/bin/env python3
"""Offline checkout bootstrap regressions; no network, builds, or real package writes."""
from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import settings
import fcntl
import errno
import importlib.util
import json
import shutil
import os
import sys
import time
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import package_checkout as checkout

module = importlib.util.spec_from_file_location('dispatcher', BIN.joinpath('board-dispatcher.py'))
dispatcher = importlib.util.module_from_spec(module)
module.loader.exec_module(dispatcher)


class CheckoutTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='checkout-test-', dir=settings.tmp_dir())
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.root = self.base / 'packages'
        self.root.mkdir()
        self.ebu = self.base / 'ebu'
        (self.ebu / 'bin').mkdir(parents=True)
        (self.ebu / 'bin/rpmgp').touch()
        functions = self.ebu / 'share/eterbuild/functions'
        functions.mkdir(parents=True)
        for name in ('spec', 'gear'):
            shutil.copyfile(Path('/srv/lav/Projects/git/etersoft-build-utils/share/eterbuild/functions') / name, functions / name)
        self.spec = dict(id='test', packages=['sample'], cwd=str(self.root), sandbox='workspace-write',
                         authorized_actions=['package-build'], model='test', reasoning_effort='low')
        self.log = (self.base / 'log').open('w+')
        self.addCleanup(self.log.close)
        for name, value in (
            ('path', lambda key: {'PACKAGE_ROOT': self.root, 'EBU_DIR': self.ebu}[key]),
            ('get_list', lambda key: []), ('get_map', lambda key: {'native': 'main', 'python': 'python'}),
            ('package_dir', lambda name: None)):
            patcher = patch.object(checkout.settings, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.source = patch.object(checkout, 'source_for', return_value={'source': 'gear', 'evidence': 'fixture'})
        self.source_mock = self.source.start()
        self.addCleanup(self.source.stop)
        self.presence = patch.object(checkout, 'in_sisyphus', return_value=False)
        self.presence_mock = self.presence.start()
        self.addCleanup(self.presence.stop)
        (self.base / 'run').mkdir()
        runtime = patch.dict(os.environ, XDG_RUNTIME_DIR=str(self.base / 'run'))
        runtime.start()
        self.addCleanup(runtime.stop)
        self.real_run = subprocess.run

    def repo(self, path, name='sample', kind='gears'):
        path.mkdir(parents=True)
        def git(*args):
            self.real_run(['git', '-C', str(path), *args], check=True, capture_output=True)
        git('init')
        (path / (name + '.spec')).write_text('Name: ' + name + '\n')
        git('add', '.')
        git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-m', 'Fixture')
        git('remote', 'add', 'gear', f'https://git.altlinux.org/{kind}/s/sample.git')
        return path

    def clone(self, args, stage, env, log, timeout=600):
        if args[:2] == ['git', 'fetch']:
            return 1  # offline: synchronize() falls back to gpull
        if args == ['gpull', '-r', 'gear']:
            self.assertTrue((Path(stage) / '.git').is_dir())
            return 0
        self.assertEqual(args[1:], ['-g', 'sample'])
        self.repo(Path(stage) / 'sample', kind=self.kind)
        return 0

    def test_local_tag_clobbered_by_gear_is_kept_aside(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = lambda *a, cwd: subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', *a],
                                                 cwd=cwd, check=True, capture_output=True)
            gear, local = Path(tmp, 'gear'), Path(tmp, 'local')
            for repo in (gear, local):
                repo.mkdir()
                run('init', '-q', cwd=repo)
                run('commit', '-q', '--allow-empty', '-m', repo.name, cwd=repo)
                run('tag', '1.0-alt1', cwd=repo)
            run('remote', 'add', 'gear', str(gear), cwd=local)
            with open(os.devnull, 'w') as log:
                self.assertTrue(checkout.keep_clobbered_tags(local, log))
                self.assertFalse(checkout.keep_clobbered_tags(local, log))
            self.assertEqual(checkout.git(local, 'log', '-1', '--format=%s', 'local/1.0-alt1'), 'local')
            self.assertEqual(checkout.git(local, 'tag', '-l', '1.0-alt1'), '')

    def test_new_package_discovery_does_not_assume_existing_alt_source(self):
        self.spec['package_setup'] = 'discover'
        self.assertIsNone(checkout.prepare(self.spec, self.log))
        self.source_mock.assert_not_called()
        self.spec['cwd'] = str(self.root / 'main/sample')
        with self.assertRaises(checkout.CheckoutError):
            checkout.prepare(self.spec, self.log)

    def test_differently_named_spec_uses_ebu_and_remote(self):
        path = self.repo(self.root / 'other/sample', name='python-old-name')
        self.assertEqual(checkout.validate(path, 'sample', [self.root]), path)

    def test_nfs_exclusive_install_and_existing_target(self):
        source = self.repo(self.base / 'source/sample')
        target = self.root / 'sample'
        with patch.object(checkout, 'install', side_effect=OSError(errno.EINVAL, 'NFS')):
            checkout.place_checkout(source, target)
            self.assertEqual(checkout.validate(target, 'sample', [self.root]), target)
            with self.assertRaises(FileExistsError):
                checkout.place_checkout(source, target)

    def test_incomplete_copy_is_not_reused(self):
        source = self.repo(self.base / 'source/sample')
        target = self.root / 'sample'
        with patch.object(checkout.shutil, 'copyfileobj', side_effect=OSError('interrupted')):
            with self.assertRaises(OSError):
                checkout.copy_exclusive(source, target)
        self.assertTrue((target / '.packboat-checkout-incomplete').exists())

    def test_clone_timeout_kills_descendant(self):
        pidfile = self.base / 'pid'
        script = self.base / 'child.py'
        script.write_text("import os, signal, time, pathlib\npid = os.fork()\nif pid == 0:\n signal.signal(signal.SIGTERM, signal.SIG_IGN)\n pathlib.Path(" + repr(str(pidfile)) + ").write_text(str(os.getpid()))\n time.sleep(60)\nelse:\n time.sleep(60)\n")
        with self.assertRaisesRegex(checkout.CheckoutError, 'process group stopped'):
            checkout.run_clone([sys.executable, str(script)], self.base, os.environ.copy(), self.log, timeout=1)
        pid = int(pidfile.read_text())
        for _ in range(30):
            stat = Path(f'/proc/{pid}/stat')
            if not stat.exists() or stat.read_text().split()[2] == 'Z':
                break
            time.sleep(.05)
        else:
            self.fail('clone descendant survived timeout')

    def test_clone_both_proven_sources(self):
        self.presence_mock.return_value = True
        for kind in ('gears', 'srpms'):
            with self.subTest(kind=kind):
                self.kind = kind
                self.source_mock.return_value['source'] = 'gear' if kind == 'gears' else 'srpm'
                with patch.object(checkout, 'run_clone', side_effect=self.clone):
                    target = checkout.prepare(self.spec, self.log)
                self.assertEqual(target, self.root / 'main/sample')
                import project_index
                self.assertEqual(project_index.search(self.root, 'sample', exact=True), ['main/sample'])
                target.rename(self.base / kind)

    def test_reuse_preserves_dirty_files(self):
        path = self.repo(self.root / 'other/sample')
        (path / 'user-file').write_text('keep\n')
        with patch.object(checkout.settings, 'package_dir', return_value=path):
            self.assertEqual(checkout.prepare(self.spec, self.log), path)
        self.source_mock.assert_not_called()
        self.assertEqual((path / 'user-file').read_text(), 'keep\n')

    def test_existing_package_pulls_gear_before_return(self):
        path = self.repo(self.root / 'other/sample')
        self.presence_mock.return_value = True
        with patch.object(checkout.settings, 'package_dir', return_value=path), \
                patch.object(checkout, 'run_clone', return_value=0) as run:
            self.assertEqual(checkout.prepare(self.spec, self.log), path)
        self.assertEqual(run.call_args.args[:2], (['gpull', '-r', 'gear'], path))

    def test_new_package_with_submission_remote_does_not_pull(self):
        path = self.repo(self.root / 'other/sample')
        checkout.git(path, 'remote', 'rename', 'gear', 'git.alt')
        checkout.git(path, 'remote', 'set-url', 'git.alt', 'git.alt:/people/lav/packages/sample.git')
        with patch.object(checkout.settings, 'package_dir', return_value=path), \
                patch.object(checkout, 'run_clone') as run:
            self.assertEqual(checkout.prepare(self.spec, self.log), path)
        run.assert_not_called()

    def test_existing_package_missing_gear_fails_without_submission_fallback(self):
        path = self.repo(self.root / 'other/sample')
        checkout.git(path, 'remote', 'rename', 'gear', 'git.alt')
        self.presence_mock.return_value = True
        with patch.object(checkout, 'run_clone', return_value=1) as run:
            with self.assertRaisesRegex(checkout.CheckoutError, 'gear is missing'):
                checkout.synchronize(path, 'sample', self.log)
        self.assertEqual([c.args[0] for c in run.call_args_list], [['gremote', '-o']])

    def test_existing_package_missing_gear_adds_it_with_gremote(self):
        path = self.repo(self.root / 'other/sample')
        checkout.git(path, 'remote', 'rename', 'gear', 'git.alt')
        self.presence_mock.return_value = True

        def run_clone(argv, cwd, env, log, timeout):
            if argv == ['gremote', '-o']:
                checkout.git(cwd, 'remote', 'add', 'gear', 'git.alt:/gears/s/sample.git')
            return 0
        with patch.object(checkout, 'run_clone', side_effect=run_clone) as run:
            checkout.synchronize(path, 'sample', self.log)
        self.assertEqual([c.args[0] for c in run.call_args_list], [['gremote', '-o'], ['git', 'fetch', '--quiet', 'gear', 'sisyphus'], ['gpull', '-r', 'gear']])

    def test_existing_package_accepts_gremote_ssh_url(self):
        path = self.repo(self.root / 'other/sample')
        self.presence_mock.return_value = True
        for remote in ('git.alt:/gears/s/sample.git', 'gitery:/gears/s/sample.git',
                       'ssh://alt_lav@gitery.altlinux.org/gears/s/sample.git'):
            with self.subTest(remote=remote):
                checkout.git(path, 'remote', 'set-url', 'gear', remote)
                with patch.object(checkout, 'run_clone', return_value=0) as run:
                    checkout.synchronize(path, 'sample', self.log)
                self.assertEqual([c.args[0] for c in run.call_args_list], [['git', 'fetch', '--quiet', 'gear', 'sisyphus'], ['gpull', '-r', 'gear']])

    def test_failed_pull_blocks_without_retry(self):
        path = self.repo(self.root / 'other/sample')
        self.presence_mock.return_value = True
        with patch.object(checkout, 'run_clone', return_value=1) as run:
            with self.assertRaisesRegex(checkout.CheckoutError, 'gpull -r gear failed'):
                checkout.synchronize(path, 'sample', self.log)
        self.assertEqual([c.args[0] for c in run.call_args_list], [['git', 'fetch', '--quiet', 'gear', 'sisyphus'], ['gpull', '-r', 'gear']])

    def test_head_containing_gear_needs_no_rebase(self):
        path = self.repo(self.root / 'other/sample')
        self.presence_mock.return_value = True
        head = checkout.git(path, 'rev-parse', 'HEAD')
        (path / 'sample.spec').write_text('Name: sample\nVersion: 2\n')
        checkout.git(path, '-c', 'user.name=F', '-c', 'user.email=f@example.invalid', 'commit', '-qam', 'Update')

        def run_clone(argv, cwd, env, log, timeout):
            if argv[:2] == ['git', 'fetch']:
                Path(checkout.git(cwd, 'rev-parse', '--absolute-git-dir'), 'FETCH_HEAD').write_text(head + '\t\tbranch sisyphus\n')
            return 0
        with patch.object(checkout, 'run_clone', side_effect=run_clone) as run:
            checkout.synchronize(path, 'sample', self.log)
        self.assertEqual([c.args[0] for c in run.call_args_list], [['git', 'fetch', '--quiet', 'gear', 'sisyphus']])

    def test_conflicting_rebase_is_aborted(self):
        path = self.repo(self.root / 'other/sample')
        self.presence_mock.return_value = True
        identity = ('-c', 'user.name=F', '-c', 'user.email=f@example.invalid')
        checkout.git(path, 'branch', 'gear-side')
        (path / 'sample.spec').write_text('Name: sample\nVersion: ours\n')
        checkout.git(path, *identity, 'commit', '-qam', 'Ours')
        ours = checkout.git(path, 'rev-parse', 'HEAD')
        checkout.git(path, 'checkout', '-q', 'gear-side')
        (path / 'sample.spec').write_text('Name: sample\nVersion: theirs\n')
        checkout.git(path, *identity, 'commit', '-qam', 'Theirs')
        checkout.git(path, 'checkout', '-q', '-')

        def run_clone(argv, cwd, env, log, timeout):
            if argv[0] == 'gpull':
                return subprocess.run(['git', *identity, '-C', str(cwd), 'rebase', 'gear-side'], capture_output=True).returncode
            return 1
        with patch.object(checkout, 'run_clone', side_effect=run_clone):
            with self.assertRaisesRegex(checkout.CheckoutError, 'rebase conflict, aborted'):
                checkout.synchronize(path, 'sample', self.log)
        self.assertEqual(checkout.git(path, 'rev-parse', 'HEAD'), ours)
        self.assertEqual(checkout.git(path, 'status', '--porcelain', '--untracked-files=no'), '')

    def test_dirty_existing_checkout_is_preserved(self):
        path = self.repo(self.root / 'other/sample')
        self.presence_mock.return_value = True
        (path / 'sample.spec').write_text('user edits\n')
        with patch.object(checkout, 'run_clone', return_value=1) as run:
            with self.assertRaisesRegex(checkout.CheckoutError, 'Uncommitted tracked'):
                checkout.synchronize(path, 'sample', self.log)
        self.assertNotIn('gpull', [call.args[0][0] for call in run.call_args_list])
        self.assertEqual((path / 'sample.spec').read_text(), 'user edits\n')

    def test_dirty_checkout_up_to_date_with_gear_goes_on(self):
        path = self.repo(self.root / 'other/sample')
        self.presence_mock.return_value = True
        (path / 'sample.spec').write_text('edits of the previous attempt\n')
        real = subprocess.run
        contains = lambda argv, **kw: subprocess.CompletedProcess(argv, 0) if 'merge-base' in argv else real(argv, **kw)
        with patch.object(checkout, 'run_clone', return_value=0) as run, \
                patch.object(checkout.subprocess, 'run', side_effect=contains):
            checkout.synchronize(path, 'sample', self.log)
        self.assertEqual([call.args[0][0] for call in run.call_args_list], ['git'])
        self.assertEqual((path / 'sample.spec').read_text(), 'edits of the previous attempt\n')

    def test_presence_failure_is_not_a_new_package(self):
        path = self.repo(self.root / 'other/sample')
        self.presence_mock.side_effect = checkout.CheckoutError('API unavailable')
        with patch.object(checkout, 'run_clone') as run:
            with self.assertRaisesRegex(checkout.CheckoutError, 'API unavailable'):
                checkout.synchronize(path, 'sample', self.log)
        run.assert_not_called()

    def test_capitalized_package_keeps_its_gears_letter(self):
        path = self.repo(self.root / 'other/Sample', 'Sample')
        checkout.git(path, 'remote', 'set-url', 'gear', 'git.alt:/gears/S/Sample.git')
        self.presence_mock.return_value = True
        with patch.object(checkout, 'run_clone', return_value=1):
            with self.assertRaisesRegex(checkout.CheckoutError, 'gpull'):
                checkout.synchronize(path, 'Sample', self.log)

    def test_submission_remote_named_gear_is_rejected(self):
        path = self.repo(self.root / 'other/sample')
        checkout.git(path, 'remote', 'set-url', 'gear', 'git.alt:/people/lav/packages/sample.git')
        self.presence_mock.return_value = True
        with patch.object(checkout, 'run_clone') as run:
            with self.assertRaisesRegex(checkout.CheckoutError, 'not the canonical'):
                checkout.synchronize(path, 'sample', self.log)
        run.assert_not_called()

    def test_presence_query_validates_response_and_failure(self):
        self.presence.stop()
        for present in (True, False):
            data = dict(name='sample', branch='sisyphus', present=present)
            reply = subprocess.CompletedProcess([], 0, json.dumps(data), '')
            with patch.object(checkout.subprocess, 'run', return_value=reply) as run:
                self.assertEqual(checkout.in_sisyphus('sample'), present)
                self.assertEqual(run.call_args.args[0][-4:], ['package', 'sample', '--repo', 'sisyphus'])
        for code, output in ((1, ''), (0, '{}'), (0, 'null'), (0, 'not json')):
            with patch.object(checkout.subprocess, 'run', return_value=
                              subprocess.CompletedProcess([], code, output, 'query failed')):
                with self.assertRaises(checkout.CheckoutError):
                    checkout.in_sisyphus('sample')

    def test_identity_mismatch(self):
        path = self.repo(self.root / 'other/sample', name='wrong')
        self.real_run(['git', '-C', str(path), 'remote', 'remove', 'gear'], check=True)
        with patch.object(checkout.settings, 'package_dir', return_value=path):
            with self.assertRaisesRegex(checkout.CheckoutError, 'identity mismatch'):
                checkout.prepare(self.spec, self.log)

    def test_spec_named_otherwise_with_personal_package_remote(self):
        # libwebsockets22 keeps libwebsockets.spec (EBU get_gear_spec finds it); its personal gitery
        # repository proves the identity (lav 2026-11-12: find the spec whatever its name)
        path = self.repo(self.root / 'other/sample', name='upstream-name')
        self.real_run(['git', '-C', str(path), 'remote', 'set-url', 'gear',
                       'gitery:/people/lav/packages/sample.git'], check=True)
        self.assertEqual(checkout.validate(path, 'sample', [self.root]), path.resolve())
        self.real_run(['git', '-C', str(path), 'remote', 'set-url', 'gear',
                       'gitery:/people/lav/packages/other.git'], check=True)
        with self.assertRaisesRegex(checkout.CheckoutError, 'identity mismatch'):
            checkout.validate(path, 'sample', [self.root])

    def test_existing_nonrepo_preserved(self):
        target = self.root / 'main/sample'
        target.mkdir(parents=True)
        (target / 'keep').touch()
        with self.assertRaisesRegex(checkout.CheckoutError, 'overwrite'):
            checkout.prepare(self.spec, self.log)
        self.assertTrue((target / 'keep').exists())
        self.source_mock.assert_not_called()

    def test_unindexed_checkout_at_destination_is_adopted(self):
        target = self.repo(self.root / 'main/sample')
        (target / 'user-file').write_text('keep\n')
        with patch('project_index.update') as index:
            self.assertEqual(checkout.prepare(self.spec, self.log), target)
        index.assert_called_once_with(self.root, [target], True)
        self.source_mock.assert_not_called()
        self.assertEqual((target / 'user-file').read_text(), 'keep\n')

    def test_readonly_has_no_side_effects(self):
        self.spec['sandbox'] = 'read-only'
        self.assertIsNone(checkout.prepare(self.spec, self.log))
        self.assertEqual(list(self.root.iterdir()), [])

    def test_lock_contention(self):
        with checkout.lock_path('sample').open('w') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(checkout.CheckoutError, 'already running'):
                checkout.prepare(self.spec, self.log)

    def test_lock_stays_out_of_package_root(self):
        """261 .packboat-checkout-*.lock piled up in PACKAGE_ROOT (2026-11-08): locks live in the runtime dir."""
        self.repo(self.root / 'main/sample')
        with patch('project_index.update'):
            checkout.prepare(self.spec, self.log)
        self.assertEqual(list(self.root.glob('.packboat-checkout-*.lock')), [])
        self.assertTrue(checkout.lock_path('sample').exists())
        self.assertFalse(checkout.lock_path('sample').is_relative_to(self.root))

    def test_atomic_install_does_not_replace_empty_directory(self):
        source, target = self.base / 'source', self.base / 'target'
        source.mkdir()
        target.mkdir()
        with self.assertRaises(FileExistsError):
            checkout.install(source, target)
        self.assertTrue(source.is_dir())
        self.assertTrue(target.is_dir())

    def test_network_failure_has_no_migration_fallback(self):
        with patch.object(checkout, 'run_clone', return_value=3) as run:
            with self.assertRaisesRegex(checkout.CheckoutError, 'exit 3.*no source fallback'):
                checkout.prepare(self.spec, self.log)
        self.assertEqual(run.call_count, 1)
        self.assertFalse((self.root / 'main/sample').exists())

    def test_cross_filesystem_install_preserves_links_and_source(self):
        source = self.repo(self.base / 'source/sample')
        (source / 'link').symlink_to('sample.spec')
        target = self.root / 'sample'
        original = checkout.install
        calls = []
        def install(src, dst):
            calls.append(src)
            if len(calls) == 1:
                raise OSError(errno.EXDEV, 'different filesystem')
            original(src, dst)
        with patch.object(checkout, 'install', side_effect=install):
            checkout.place_checkout(source, target)
        self.assertEqual((target / 'link').readlink(), Path('sample.spec'))
        self.assertTrue((source / '.git').exists())
        self.assertEqual(list(self.root.iterdir()), [target])

    def test_cross_filesystem_late_target_is_not_replaced(self):
        source = self.repo(self.base / 'source/sample')
        target = self.root / 'sample'
        original = checkout.install
        calls = []
        def install(src, dst):
            calls.append(src)
            if len(calls) == 1:
                raise OSError(errno.EXDEV, 'different filesystem')
            target.mkdir()
            (target / 'keep').write_text('user data\n')
            original(src, dst)
        with patch.object(checkout, 'install', side_effect=install):
            with self.assertRaises(FileExistsError):
                checkout.place_checkout(source, target)
        self.assertEqual((target / 'keep').read_text(), 'user data\n')
        self.assertEqual(list(self.root.iterdir()), [target])

    def test_unknown_source_no_clone(self):
        self.source_mock.return_value = {'source': 'none'}
        with patch.object(checkout.subprocess, 'run') as run:
            with self.assertRaisesRegex(checkout.CheckoutError, 'No established'):
                checkout.prepare(self.spec, self.log)
        run.assert_not_called()

    def test_symlink_category_refused(self):
        (self.root / 'main').symlink_to(self.base, target_is_directory=True)
        with self.assertRaisesRegex(checkout.CheckoutError, 'symlinked'):
            checkout.prepare(self.spec, self.log)

    def test_diagnostic_timeout_stops_process_group(self):
        self.spec.update(id='event-diagnose-123', sandbox='read-only', authorized_actions=[])
        with patch.object(checkout, 'prepare', return_value=None), \
                patch.object(dispatcher.os, 'killpg') as kill:
            child = unittest.mock.Mock(pid=123)
            child.wait.side_effect = [subprocess.TimeoutExpired('codex', 300), 0]
            path, spawn, _ = self.supervise(child)
        kill.assert_called_once_with(123, dispatcher.signal.SIGTERM)
        self.assertTrue(spawn.call_args.kwargs['start_new_session'])
        self.assertEqual(dispatcher.read(path / 'receipt.json')['exit_code'], 124)

    def test_source_mismatch_leaves_no_target(self):
        self.kind = 'srpms'
        with patch.object(checkout, 'run_clone', side_effect=self.clone):
            with self.assertRaisesRegex(checkout.CheckoutError, 'Source mismatch'):
                checkout.prepare(self.spec, self.log)
        self.assertFalse((self.root / 'main/sample').exists())

    def supervise(self, child=None):
        path = self.base / 'job'
        path.mkdir()
        (path / 'job.json').write_text(json.dumps({'contract': self.spec}) + '\n')
        (path / 'prompt.txt').write_text('fixture\n')
        if not child:
            child = unittest.mock.Mock(pid=123)
            child.wait.return_value = 0
        with patch('host_env.refresh'), patch.object(dispatcher.subprocess, 'Popen', return_value=child) as spawn:
            dispatcher.supervise(path, 99, 'codex')
        return path, spawn, child

    def test_supervisor_exact_cwd_original_contract_preserved(self):
        target = self.repo(self.root / 'main/sample')
        with patch.object(checkout, 'prepare', return_value=target), \
                patch.object(checkout, 'resolve_spec', return_value='sample.spec'), \
                patch.object(dispatcher, 'prelaunch_access'):
            path, spawn, child = self.supervise()
        self.assertEqual(spawn.call_args.kwargs['cwd'], str(target))
        self.assertEqual(spawn.call_args.kwargs['env'].get('TMPDIR'), os.environ.get('TMPDIR'))
        self.assertNotIn('--skip-git-repo-check', spawn.call_args.args[0])
        self.assertEqual(dispatcher.read(path / 'job.json')['contract']['cwd'], str(self.root))
        self.assertEqual(dispatcher.read(path / 'receipt.json')['effective_cwd'], str(target))
        child.wait.assert_called_once_with(timeout=None)
        self.assertEqual((path / 'prompt.txt').read_text(), 'fixture\n')
        effective = (path / 'effective-prompt.txt').read_text()
        self.assertTrue(effective.startswith('fixture\n'))
        self.assertIn(f'actual CLI working directory: {target}\n', effective)
        self.assertIn(f'Selected tracked package spec: {target / "sample.spec"}\n', effective)
        self.assertIn('do not append the package name', effective)
        self.assertIn('do not change sandbox permissions', effective)
        self.assertEqual(spawn.call_args.kwargs['stdin'].name, str(path / 'effective-prompt.txt'))

    def test_supervisor_failure_does_not_start_cli(self):
        with patch.object(checkout, 'prepare', side_effect=checkout.CheckoutError('precise failure')):
            path, spawn, _ = self.supervise()
        spawn.assert_not_called()
        self.assertIn('precise failure', dispatcher.read(path / 'result.json')['summary'])
        self.assertIn('precise failure', (path / 'stderr.log').read_text())
        self.assertEqual(dispatcher.read(path / 'receipt.json')['exit_code'], 127)


if __name__ == '__main__':
    unittest.main(verbosity=2)
