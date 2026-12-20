#!/usr/bin/env python3
"""Offline checks for package-queue.py and foreign tasks of package_busy.py: exact names, stale FAILED and final tasks."""
from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import importlib.util
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('package_queue', BIN.joinpath('package-queue.py'))
queue = importlib.util.module_from_spec(spec)
spec.loader.exec_module(queue)


def task(id, state, name, days=1, kind='repo'):
    when = (datetime.now() - timedelta(days=days)).isoformat(timespec='seconds')
    return {'id': id, 'state': state, 'repo': 'sisyphus', 'owner': 'someone', 'created': when,
            'subtasks': [{'type': kind, 'pkgname': name, 'dir': f'/people/someone/packages/{name}.git'}]}


TASKS = [task(5, 'TESTED', 'sample'), task(4, 'NEW', 'sample-extra'), task(3, 'FAILED', 'sample', 30, 'delete'),
         task(2, 'FAILED', 'sample', 3, 'delete'), task(1, 'DONE', 'sample')]


class PackageQueue(unittest.TestCase):
    def tasks(self, every=False):
        with patch('cache.cached', lambda kind, key, fetch, **kw: fetch()), \
                patch('altrepo_sync.taskoteka', return_value=TASKS):
            return [t['task'] for t in queue.package_busy.girar_tasks('sample', every)]

    def test_only_exact_name_and_current_work(self):
        self.assertEqual(self.tasks(), [5, 2])

    def test_all_includes_history(self):
        self.assertEqual(self.tasks(every=True), [5, 3, 2, 1])

    def test_foreign_tasks_are_open_builds_of_other_users(self):
        tasks = TASKS + [dict(task(6, 'EPERM', 'sample'), owner='me'), task(7, 'NEW', 'sample', kind='delete'),
                         task(8, 'TESTED', 'sample', 400)]
        with patch('cache.cached', lambda kind, key, fetch, **kw: fetch()), \
                patch('altrepo_sync.taskoteka',  # open_tasks() asks once per state
                      side_effect=lambda method, path, params: [t for t in tasks if t['state'] == params['state']]):
            found = queue.package_busy.foreign(['sample'], user='me')['sample']
        self.assertEqual([r.split()[2] for r in found], ['#5'])


if __name__ == '__main__':
    unittest.main()
