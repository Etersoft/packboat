#!/usr/bin/env python3
"""Offline checks for read transport, errors and structured subtask handling."""
from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import unittest
from unittest.mock import patch


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace('-', '_'), BIN.joinpath(name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


query = load('altrepo-query')
bugs = load('package-bugs')
watch = load('branch-watch')


class ReadTransport(unittest.TestCase):
    def setUp(self):
        cached = patch.object(query.cache, 'cached', side_effect=lambda ns, key, fetch, **kw: fetch())
        cached.start()
        self.addCleanup(cached.stop)

    def test_all_users_single_summary_request(self):
        with patch.object(query, 'taskoteka', return_value=[{'id': 123}]) as api, contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(query.main(['tasks', '--all-users', '--package', 'example']), 0)
        api.assert_called_once_with('get', '/tasks', {'state': 'ALL', 'q': 'example'})
        self.assertIn('123', output.getvalue())

    def test_own_list_filters_user(self):
        with patch.object(query, 'taskoteka', return_value=[]) as api, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(query.main(['tasks', '--user', 'someone']), 0)
        self.assertEqual(api.call_args.args[2]['user'], 'someone')

    def test_error_is_not_an_empty_result(self):
        with patch.object(query, 'taskoteka', side_effect=RuntimeError('offline')), contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(io.StringIO()) as error:
            self.assertEqual(query.main(['tasks']), 1)
        self.assertEqual(output.getvalue(), '')
        self.assertIn('offline', error.getvalue())

    def test_old_branch_does_not_prove_sisyphus_presence(self):
        data = {'versions': [{'branch': 'p8', 'version': '1', 'release': 'alt1'}]}
        with patch.object(query, 'rdb', return_value=data), contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(query.main(['package', 'example', '--repo', 'sisyphus']), 0)
        self.assertFalse(json.loads(output.getvalue())['present'])

    def test_exact_target_branch_proves_source_presence(self):
        data = {'versions': [{'branch': 'sisyphus', 'version': '2', 'release': 'alt1'}]}
        with patch.object(query, 'rdb', return_value=data), contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(query.main(['package', 'example', '--repo', 'sisyphus']), 0)
        self.assertTrue(json.loads(output.getvalue())['present'])

    def test_acl_multiple_names_use_api_csv_format(self):
        with patch.object(query, 'rdb', return_value={'packages': []}) as api, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(query.main(['acl', 'one', 'two']), 0)
        api.assert_called_once_with('get', '/acl/by_packages',
                                    {'branch': 'sisyphus', 'packages_names': 'one,two'})

    def test_first_subtask_numeric_order(self):
        with patch.object(query, 'taskoteka', return_value={'subtasks': {'100': {}, '20': {}}}), contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(query.main(['task', '123', '--first-subtask']), 0)
        self.assertEqual(output.getvalue(), '20\n')

    def test_package_names_and_deleted_slots(self):
        data = {'subtasks': {'100': {'dir': '/people/user/packages/a.git'},
                            '200': {'pkgname': 'b', 'type': 'copy'},
                            '300': {'pkgname': 'a', 'type': 'delete'},
                            '400': {'userid': 'user'}}}
        with patch.object(bugs, 'taskoteka', return_value=data):
            self.assertEqual(bugs.task_packages(123), ['a', 'b'])

    def test_free_number_after_exact_package(self):
        data = {'subtasks': {'100': {'pkgname': 'abc-extra'}, '200': {'dir': '/packages/abc.git'},
                            '300': {'pkgname': 'other'}}}
        with patch.object(watch, 'taskoteka', return_value=data):
            self.assertEqual(watch.free_subtask(123, 'abc', []), 250)

    def test_free_number_failure_keeps_original_write_failed(self):
        log = []
        with patch.object(watch, 'taskoteka', side_effect=RuntimeError('offline')):
            self.assertIsNone(watch.free_subtask(123, 'abc', log))
        self.assertIn('offline', log[0])


if __name__ == '__main__':
    unittest.main()
