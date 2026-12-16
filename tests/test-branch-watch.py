#!/usr/bin/env python3
"""Offline regression checks for Sisyphus dependencies in branch send/resync."""

from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import importlib.util
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location('branch_watch', BIN.joinpath('branch-watch.py'))
watch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(watch)


class NeighbourFailure(unittest.TestCase):
    def log(self, text):
        return patch.object(watch.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, text, ''))

    def test_only_a_neighbour_version_failure_waits_for_sisyphus(self):
        neighbour = ("20:27:59 :: #100: src package `liburiparser' version `1.0.3-alt1' is greater than its version "
                     "`1.0.2-alt1' in `sisyphus'\n20:27:59 :: neighbour version check FAILED\n"
                     "20:28:00 :: task #439354 for c11f1 FAILED\n")
        with self.log(neighbour):
            self.assertTrue(watch.neighbour_failure(439354))
        with self.log("20:20 :: [x86_64] #100 liburiparser: build FAILED\n20:21 :: task #439354 for c11f1 FAILED\n"):
            self.assertFalse(watch.neighbour_failure(439354))
        with self.log(''):
            self.assertFalse(watch.neighbour_failure(439354))

    def test_chain_links_a_neighbour_failed_branch_task(self):
        rows = [{'task': 10, 'branch': 'sisyphus', 'state': 'TESTED'},
                {'task': 11, 'branch': 'p11', 'state': 'FAILED', 'depends': []}]
        records = [{'task': 11, 'packages': [{'source': 10}]}]
        with patch.object(watch, 'neighbour_failure', return_value=True):
            result = watch.chain(records, rows, done={}, dry_run=True)
        self.assertEqual(result[0][3], ['gita deps 11 add 10', 'gita run 11'])
        with patch.object(watch, 'neighbour_failure', return_value=False):
            self.assertEqual(watch.chain(records, rows, done={}, dry_run=True), [])


class BranchDependencies(unittest.TestCase):
    states = ('NEW', 'AWAITING', 'PENDING', 'BUILDING', 'COMMITTING', 'TESTED', 'FAILED',
              'EPERM', 'POSTPONED', 'FAILING', 'DONE', 'DELETED', 'UNKNOWN', '')

    def setUp(self):
        self.source = {'task': 10000, 'branch': 'sisyphus', 'state': 'TESTED',
                       'items': [{'pkgname': 'example', 'tag': '2-alt1'}]}
        self.target = {'task': 20000, 'branch': 'p11', 'state': 'FAILED',
                       'items': [{'pkgname': 'example', 'tag': '1-alt1'}], 'depends': [10000, 99999]}
        self.tasks = [self.source, self.target]
        self.package = {'name': 'example', 'ours': '2-alt1', 'sisyphus': '1-alt1',
                        'sisyphus_task': 10000, 'dir': '/unused',
                        'branches': {b: {'version': '1-alt1'} for b in ('p11', 'c11f1', 'p10')}}
        self.link = {'task': 20000, 'branch': 'p11', 'state': 'FAILED',
                     'packages': [{'name': 'example', 'evr': '1-alt1',
                                   'newer': {'evr': '2-alt1', 'task': 10000}}]}
        self.commands = []
        for name, value in (
                ('rows', [self.package]), ('queue_module', None), ('spec_epoch', None),
                ('rdb_versions', {'sisyphus': '1-alt1', 'p11': '1-alt1'}),
                ('gears_head_evr', '1-alt1'), ('tag_exists', True), ('links', [self.link]),
                ('card', None)):
            mock = patch.object(watch, name, return_value=value)
            mock.start()
            self.addCleanup(mock.stop)
        for name, func in (('evr_cmp', lambda _, a, b: (a > b) - (a < b)), ('run', self.run_command)):
            mock = patch.object(watch, name, side_effect=func)
            mock.start()
            self.addCleanup(mock.stop)

    def run_command(self, command, log):
        self.commands.append(command)
        return subprocess.CompletedProcess(command, 0, '30000\n' if command[1] == 'new' else '', '')

    def dependencies(self):
        return [c for c in self.commands if c[1] == 'deps']

    def test_send_only_waits_for_building_sisyphus(self):
        for branch in ('p11', 'c11f1'):
            for state in self.states:
                if branch == 'p11' and state in ('DONE', 'DELETED'):
                    continue  # the release must still exist in the next branch or its open task
                with self.subTest(branch=branch, state=state):
                    self.source['state'] = state
                    self.commands.clear()
                    rc, task, log = watch.send(Path('/unused'), branch, ['example'], 'fix', self.tasks, [])
                    self.assertEqual((rc, task), (0, 30000), log)
                    expected = [['gita', 'deps', '30000', 'add', '10000']] if state == 'BUILDING' else []
                    self.assertEqual(self.dependencies(), expected)
                    self.assertEqual(self.commands[-1], ['gita', 'run', '30000', '-m', 'fix'])
                    self.assertIn(['gita', 'add', '30000', 'build', 'example.git=2-alt1'], self.commands)

    def test_resync_only_waits_for_building_sisyphus(self):
        for branch in ('p11', 'c11f1'):
            for state in self.states:
                if branch == 'p11' and state in ('DONE', 'DELETED'):
                    continue
                with self.subTest(branch=branch, state=state):
                    self.link['branch'] = branch
                    self.source['state'] = state
                    self.commands.clear()
                    rc, log = watch.resync(20000, self.tasks)
                    self.assertEqual(rc, 0, log)
                    expected = [['gita', 'deps', '20000', 'add', '10000']] if state == 'BUILDING' else []
                    self.assertEqual(self.dependencies(), expected)
                    self.assertEqual(self.commands[-1], ['gita', 'run', '20000'])
                    self.assertIn(['gita', 'add', '20000', 'build', 'example.git=2-alt1'], self.commands)
                    self.assertEqual(self.target['depends'], [10000, 99999])

    def test_dry_run_uses_the_same_policy_without_commands(self):
        for state in ('TESTED', 'EPERM', 'BUILDING'):
            with self.subTest(state=state):
                self.source['state'] = state
                rc, _, log = watch.send(Path('/unused'), 'p11', ['example'], 'fix', self.tasks, [], dry_run=True)
                self.assertEqual(rc, 0, log)
                self.assertEqual('gita deps NEW add 10000' in log, state == 'BUILDING')
                rc, log = watch.resync(20000, self.tasks, dry_run=True)
                self.assertEqual(rc, 0, log)
                self.assertEqual('gita deps 20000 add 10000' in log, state == 'BUILDING')
        self.assertEqual(self.commands, [])

    def test_next_stable_branch_dependency_is_preserved(self):
        self.tasks.append({'task': 40000, 'branch': 'p11', 'state': 'TESTED',
                           'items': [{'pkgname': 'example', 'tag': '2-alt1'}]})
        rc, _, log = watch.send(Path('/unused'), 'p10', ['example'], 'fix', self.tasks, [])
        self.assertEqual(rc, 0, log)
        self.assertEqual(self.dependencies(), [['gita', 'deps', '30000', 'add', '40000']])
        self.commands.clear()
        self.link['branch'] = 'p10'
        rc, log = watch.resync(20000, self.tasks)
        self.assertEqual(rc, 0, log)
        self.assertEqual(self.dependencies(), [['gita', 'deps', '20000', 'add', '40000']])

    def test_unknown_source_task_does_not_imply_building(self):
        self.tasks.remove(self.source)
        rc, _, log = watch.send(Path('/unused'), 'c11f1', ['example'], 'fix', self.tasks, [])
        self.assertEqual(rc, 0, log)
        self.assertEqual(self.dependencies(), [])
        self.commands.clear()
        self.link['branch'] = 'c11f1'
        rc, log = watch.resync(20000, self.tasks)
        self.assertEqual(rc, 0, log)
        self.assertEqual(self.dependencies(), [])

    def test_p11_still_rejects_a_release_absent_from_sisyphus(self):
        self.source['items'][0]['tag'] = '1-alt1'
        rc, task, log = watch.send(Path('/unused'), 'p11', ['example'], 'fix', self.tasks, [])
        self.assertEqual((rc, task), (1, None), log)
        self.assertEqual(self.commands, [])

    def test_c10f1_is_not_newer_than_c10f2(self):
        """girar neighbour check (eepm c10f1 #444345): c10f1 must not get a release newer than c10f2."""
        self.package['branches']['c10f1'] = {'version': '1-alt1'}
        rc, task, log = watch.send(Path('/unused'), 'c10f1', ['example'], 'fix', self.tasks, [])
        self.assertEqual((rc, task), (1, None), log)
        self.assertIn('c10f2', log[-1])
        self.assertEqual(self.commands, [])
        self.tasks.append({'task': 40000, 'branch': 'c10f2', 'state': 'TESTED',
                           'items': [{'pkgname': 'example', 'tag': '2-alt1'}]})
        rc, _, log = watch.send(Path('/unused'), 'c10f1', ['example'], 'fix', self.tasks, [])
        self.assertEqual(rc, 0, log)
        self.assertEqual(self.dependencies(), [['gita', 'deps', '30000', 'add', '40000']])
        self.assertIn('c10f2', watch.newer_branches('c10f1'))

    def test_restore_uses_exact_tag_even_with_newer_sisyphus_build(self):
        self.source['state'] = 'BUILDING'
        self.target['items'][0]['tag'] = '2-alt1'
        self.target['depends'] = []
        self.package['branches']['p11']['version'] = '0-alt1'
        with patch.object(watch, 'gitery_tag_id', return_value='signed-tag'):
            rc, task, log = watch.send(Path('/unused'), 'p11', ['example'], 'fix', self.tasks, [],
                                       into=20000, restore_tag='1-alt1')
        self.assertEqual((rc, task), (0, 20000), log)
        self.assertEqual(self.commands, [['gita', 'add', '20000', 'build', 'example.git=1-alt1'],
                                         ['gita', 'run', '20000', '-m', 'fix']])
        self.assertEqual(self.package['ours'], '2-alt1')

    def test_restore_refuses_unconfirmed_tag_and_unrelated_mutations(self):
        for opts in ({}, {'into': 20000}, {'into': 20000, 'commit': True},
                     {'into': 20000, 'extra_copies': ['other']}, {'into': 20000, 'deletes': ['other']}):
            with patch.object(watch, 'gitery_tag_id', return_value=None) as verify:
                rc, _, _ = watch.send(Path('/unused'), 'p11', ['example'], 'fix', self.tasks, [],
                                      restore_tag='1.0-alt1.p10.1', **opts)
                self.assertEqual(verify.called, opts == {'into': 20000})
                self.assertNotEqual(rc, 0)
        self.assertFalse(self.commands)

    def test_send_into_existing_task_keeps_existing_dependencies(self):
        rc, task, log = watch.send(Path('/unused'), 'p11', ['example'], 'fix', self.tasks, [], into=20000)
        self.assertEqual((rc, task), (0, 20000), log)
        self.assertEqual(self.dependencies(), [])
        self.assertEqual(self.target['depends'], [10000, 99999])
        self.assertEqual(self.commands[-1], ['gita', 'run', '20000', '-m', 'fix'])


if __name__ == '__main__':
    unittest.main()
