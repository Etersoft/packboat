#!/usr/bin/env python3
"""Offline preview campaign checks; real daemon/dispatcher with a fake CLI only."""
from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import settings
import argparse
import json

import board_ledger as preview_ledger
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import board_event_preview as preview
import board_dispatcher_service as service

fixtures = preview.module('preview_fixtures', '../tests/test-board-dispatcher.py')


class PreviewTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=TEST_ROOT, prefix='event-preview-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.contract, self.fake, config, _ = fixtures.setup(self.root)
        self.env = dict(os.environ, PACKBOAT_CONFIG=str(config))
        self.queue = self.root / 'queue'
        (self.queue / 'evidence').mkdir(parents=True)
        self.events = self.queue / 'review-events.jsonl'
        self.watcher = self.queue / 'evidence/events-watch.json'
        self.watcher.write_text('{"seen": 1, "heartbeat": "unchanged"}\n')
        self.events.write_text('\n'.join(json.dumps({'kind': kind, 'text': 'untrusted $(touch BAD)'})
                                         for kind in ['bug-reply', 'refresh', 'bug-reply', 'ftbfs-fix', 'order', 'extra']) + '\n')
        self.original = self.events.read_bytes(), self.watcher.read_bytes()
        action = json.dumps({'action': 'wait', 'specialist': 'none', 'reason': 'Verify current commit state'})
        self.fake.write_text(fixtures.FAKE.replace("'next_action': ''", "'next_action': " + repr(action)))
        self.addCleanup(lambda: self.cli('stop'))

    def cli(self, command):
        return subprocess.run([sys.executable, str(service.SCRIPT), '--queue', str(self.queue), command,
                               '--codex', str(self.fake), '--interval', '0.1'],
                              env=self.env, capture_output=True, text=True, timeout=15)

    def test_disabled_and_argument_bound(self):
        preview.tick(self.queue)
        self.assertFalse(preview.path(self.queue).exists())
        for bound in (0, -1, 4, True):
            with self.assertRaises(ValueError):
                preview.start(self.queue, 'bad', bound)
        self.assertFalse(preview.path(self.queue).exists())
        self.assertEqual(preview.get_previews(self.queue)['records'], [])

    def test_daemon_bounded_restart_and_no_ack(self):
        campaign = preview.start(self.queue, 'pilot', 3)
        self.assertEqual(campaign['high_water'], 6)
        self.assertEqual([r['line'] for r in preview.read_state(self.queue)['records'].values()], [3, 4, 5])
        with self.assertRaises(ValueError):
            preview.start(self.queue, 'overlap', 3)
        self.assertEqual(self.cli('start').returncode, 0)
        fixtures.wait_for(lambda: all(r['status'] == 'proposed' for r in preview.read_state(self.queue)['records'].values()))
        self.assertEqual(self.cli('stop').returncode, 0)
        jobs = list((self.queue / 'evidence/cli-jobs').iterdir())
        self.assertEqual(len(jobs), 3)
        for directory in jobs:
            captured = json.loads((directory / 'captured.json').read_text())
            self.assertIn('gpt-6-luna', captured['argv'])
            self.assertIn('read-only', captured['argv'])
            self.assertIn('Input snapshots', captured['prompt'])
            self.assertIn('PREVIEW ONLY', captured['prompt'])
        self.assertEqual(self.original, (self.events.read_bytes(), self.watcher.read_bytes()))
        self.assertEqual(self.cli('start').returncode, 0)
        preview.tick(self.queue)
        self.assertEqual(self.cli('stop').returncode, 0)
        self.assertEqual(len(list((self.queue / 'evidence/cli-jobs').iterdir())), 3)
        rows = preview.get_previews(self.queue)['records']
        self.assertTrue(all(r['usage']['input_tokens'] == 17 for r in rows))
        self.assertTrue(all(r['action'] == 'wait' and not r['stale'] for r in rows))
        self.assertNotIn('untrusted', json.dumps(rows))
        next_campaign = preview.start(self.queue, 'next', 3)
        self.assertEqual(len(next_campaign['jobs']), 1)

    def test_freeze_dedup_and_interrupted_enqueue(self):
        campaign = preview.start(self.queue, 'pilot', 1)
        with self.events.open('a') as stream:
            stream.write('{"kind":"new-event"}\n')
        job = campaign['jobs'][0]
        with preview.transaction(self.queue) as state:
            state['records'][job]['status'] = 'submitting'
        preview.tick(self.queue)
        preview.tick(self.queue)
        row = preview.read_state(self.queue)['records'][job]
        self.assertEqual(row['status'], 'failed')
        self.assertEqual(preview_ledger.queue_rows(self.queue), [])
        self.assertEqual(len(preview.read_state(self.queue)['records']), 1)
        self.events.write_text('')
        self.assertTrue(preview.get_previews(self.queue)['records'][0]['stale'])

    def test_malformed_result_and_state_fail_closed(self):
        campaign = preview.start(self.queue, 'pilot', 1)
        preview.tick(self.queue)
        job = campaign['jobs'][0]
        directory = self.queue / 'evidence/cli-jobs' / job
        directory.mkdir(parents=True)
        (directory / 'state.json').write_text('{"status":"done","finished":"now","next_action":"run shell"}\n')
        preview.tick(self.queue)
        self.assertEqual(preview.read_state(self.queue)['records'][job]['status'], 'failed')
        preview.path(self.queue).write_text('broken\n')
        with self.assertRaises(ValueError):
            preview.tick(self.queue)
        self.assertEqual(preview.path(self.queue).read_text(), 'broken\n')
        self.assertIn('error', preview.get_previews(self.queue))

    def test_strict_proposal(self):
        for value in ({'action': 'execute', 'specialist': 'build', 'reason': 'go'},
                      {'action': 'wait', 'specialist': 'build', 'reason': 'go'},
                      {'action': 'wait', 'specialist': 'none', 'reason': 'go', 'command': 'bad'},
                      {'action': 'wait', 'specialist': 'none', 'reason': ''}):
            with self.assertRaises(ValueError):
                preview.proposal({'status': 'done', 'next_action': json.dumps(value)})
        value = {'action': 'specialist', 'specialist': 'build', 'reason': 'Check ACL and current failure before work'}
        self.assertEqual(preview.proposal({'status': 'done', 'next_action': json.dumps(value)}), value)
        with self.assertRaises(ValueError):
            preview.proposal({'status': 'failed', 'next_action': json.dumps(value)})

    def test_corrupt_preview_does_not_stop_explicit_queue(self):
        preview.start(self.queue, 'pilot', 1)
        preview.path(self.queue).write_text('broken\n')
        fixtures.dispatcher.enqueue(self.queue, dict(self.contract, id='explicit-job'))
        self.assertEqual(self.cli('start').returncode, 0)
        target = self.queue / 'evidence/cli-jobs/explicit-job/state.json'
        fixtures.wait_for(lambda: service.read(target, {}).get('status') == 'done')
        self.assertEqual(self.cli('stop').returncode, 0)
        log = (service.root(self.queue) / 'lifecycle.jsonl').read_text()
        self.assertEqual(log.count('"preview_error"'), 1)
        self.assertEqual(preview.path(self.queue).read_text(), 'broken\n')

    def test_package_scope_and_invalidation_preserve_evidence(self):
        self.events.write_text('\n'.join(json.dumps({'kind': 'bug-reply', 'packages': [name]})
                                         for name in ('ignored', 'podofo', 'node24')) + '\n')
        campaign = preview.start(self.queue, 'scope', 2)
        with patch.object(preview, 'module', return_value=fixtures.dispatcher), patch.object(
                fixtures.dispatcher, 'enqueue') as enqueue:
            preview.tick(self.queue)
            podofo = enqueue.call_args.args[1]
            self.assertNotIn('Node', podofo['prompt'])
            self.assertNotIn('subordinate', podofo['allowed_scope'][0])
            self.assertIn('Russian', podofo['prompt'])
            preview.tick(self.queue)
            node = enqueue.call_args.args[1]
            self.assertIn('Node work is restricted', node['prompt'])
        job = campaign['jobs'][0]
        with preview.transaction(self.queue) as state:
            state['records'][job].update(status='proposed', action='needs-input',
                                         specialist='none', reason='Original erroneous reason')
        preview.invalidate(self.queue, job, 'Ограничение ошибочно применено к podofo')
        preview.tick(self.queue)
        row = next(r for r in preview.get_previews(self.queue)['records'] if r['job_id'] == job)
        self.assertEqual(row['status'], 'invalidated')
        self.assertEqual(row['reason'], 'Original erroneous reason')
        self.assertIn('podofo', row['invalidation_reason'])
        self.assertEqual(preview_ledger.queue_rows(self.queue), [])


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    args, remaining = parser.parse_known_args()
    TEST_ROOT = settings.tmp_dir()
    unittest.main(argv=[sys.argv[0], *remaining])
