#!/usr/bin/python3
"""Tests of bug_deps.py: a card waiting for an ALT Bugzilla bug."""

from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(BIN))
import bug_deps  # noqa: E402
import cache  # noqa: E402


class BugDeps(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.queue = Path(self.tmp.name)
        (self.queue / 'review-board.json').write_text(json.dumps({'tasks': [{'task': 438178, 'packages': ['node']}]}))
        patcher = patch.object(cache, 'ROOT', self.queue / 'cache')
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def card(self):
        return json.loads((self.queue / 'review-board.json').read_text())['tasks'][0]

    def test_bug_id_forms(self):
        for value in ('61189', '#61189', 'https://bugzilla.altlinux.org/61189',
                      'https://bugzilla.altlinux.org/show_bug.cgi?id=61189'):
            self.assertEqual(bug_deps.bug_id(value), 61189)
        for value in ('', 'abc', '0', 'https://example.org/61189'):
            with self.assertRaises(ValueError):
                bug_deps.bug_id(value)

    def test_add_update_remove(self):
        bug_deps.set_dep(self.queue, 438178, 'https://bugzilla.altlinux.org/61189', 'OpenSSL 3.5.9', 'lav')
        dep = self.card()['bug_deps'][0]
        self.assertEqual((dep['bug'], dep['note'], dep['by']), (61189, 'OpenSSL 3.5.9', 'lav'))
        bug_deps.set_dep(self.queue, 438178, '61189', '', 'agent')  # again: kept once, note kept
        self.assertEqual([(d['bug'], d['note']) for d in self.card()['bug_deps']], [(61189, 'OpenSSL 3.5.9')])
        bug_deps.set_dep(self.queue, 438178, '61189', remove=True)
        self.assertNotIn('bug_deps', self.card())

    def test_no_card(self):
        with self.assertRaisesRegex(ValueError, 'no card'):
            bug_deps.set_dep(self.queue, 1, '61189')

    def test_poll_reports_resolution_once(self):
        bug_deps.set_dep(self.queue, 438178, '61189')
        row = {'summary': 'Обновить OpenSSL', 'status': 'NEW', 'resolution': '', 'component': 'openssl'}
        self.assertEqual(bug_deps.poll(self.queue, lambda bug: dict(row)), [])
        self.assertEqual(bug_deps.info(61189)['status'], 'NEW')
        self.assertNotIn('resolved', self.card()['bug_deps'][0])
        row.update(status='RESOLVED', resolution='FIXED')
        with patch.object(cache, 'status', return_value=(True, {}, False, False)):  # the cached NEW is stale
            found = bug_deps.poll(self.queue, lambda bug: dict(row))
        self.assertEqual([(f['task'], f['bug'], f['resolution']) for f in found], [(438178, 61189, 'FIXED')])
        self.assertEqual(self.card()['bug_deps'][0]['resolved']['status'], 'RESOLVED')
        self.assertEqual(bug_deps.poll(self.queue, lambda bug: dict(row)), [])

    def test_poll_survives_fetch_failure(self):
        bug_deps.set_dep(self.queue, 438178, '61189')

        def fail(bug):
            raise RuntimeError('lavtomate down')
        self.assertEqual(bug_deps.poll(self.queue, fail), [])
        self.assertEqual(bug_deps.info(61189), {})


if __name__ == '__main__':
    unittest.main()
