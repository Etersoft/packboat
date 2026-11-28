#!/usr/bin/env python3
"""Offline regression tests for completed bug replies and retained open bugs."""

from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import settings

SCRIPTS = BIN


def module(name, filename):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


record = module('reply_record', 'board-record.py')
board = module('reply_board', 'review-board.py')


class Replies(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=settings.tmp_dir())
        self.addCleanup(self.tmp.cleanup)
        self.queue = Path(self.tmp.name)
        self.path = self.queue / 'evidence/bug-fix.json'
        self.path.parent.mkdir()

    def write(self, rows):
        self.path.write_text(json.dumps(rows))

    def read(self):
        return json.loads(self.path.read_text())

    def command(self, *args):
        with patch.object(
            sys, 'argv', ['board-record.py', '--queue', str(self.queue), *args]
        ):
            record.main()

    def test_confirmed_reply_retires_draft_and_keeps_edited_text(self):
        self.write(
            {
                '61068': {
                    'package': 'openrgb',
                    'draft': 'original draft',
                    'reply': {
                        'text': 'edited reply',
                        'status': 'requested',
                        'close': False,
                    },
                }
            }
        )
        self.command('bug', '61068', '--status', 'done', '--replied')
        row = self.read()['61068']
        self.assertNotIn('draft', row)
        self.assertEqual(row['reply']['text'], 'edited reply')
        self.assertEqual(row['reply']['draft'], 'original draft')
        self.assertEqual(row['reply']['status'], 'posted')
        self.assertNotIn('closed', row)

    def test_reconcile_only_confirmed_and_idempotent(self):
        self.write(
            {
                '1': {'draft': 'sent', 'replied': '2026-10-20T18:33:17+00:00'},
                '2': {
                    'draft': 'sent edited',
                    'reply': {'status': 'posted', 'text': 'edited'},
                },
                '3': {'draft': 'pending', 'reply': {'status': 'requested'}},
                '4': {'draft': 'closed only', 'closed': {'resolution': 'FIXED'}},
                '5': {
                    'draft': 'waiting',
                    'reply': {'status': 'after-commit', 'task': 123},
                },
                '6': {
                    'draft': 'ambiguous',
                    'replied': 'old',
                    'reply': {'status': 'requested'},
                },
            }
        )
        before = self.read()
        self.command('bug-reconcile')
        self.assertEqual(before, self.read())
        self.command('bug-reconcile', '--apply')
        after = self.read()
        self.assertNotIn('draft', after['1'])
        self.assertEqual(after['1']['reply']['text'], 'sent')
        self.assertEqual(after['2']['reply']['text'], 'edited')
        for key in ('3', '4', '5', '6'):
            self.assertEqual(after[key], before[key])
        self.command('bug-reconcile', '--apply')
        self.assertEqual(after, self.read())

    def test_new_draft_after_reply_has_its_own_lifecycle(self):
        self.write({'1': {'draft': 'old', 'replied': 'old-time'}})
        self.command('bug', '1', '--status', 'needs-info', '--draft', 'follow-up')
        row = self.read()['1']
        self.assertEqual(row['draft'], 'follow-up')
        self.assertNotIn('replied', row)
        self.assertNotIn('reply', row)
        self.assertEqual(row['replies'][0]['text'], 'old')
        self.command('bug', '1', '--status', 'needs-info', '--replied')
        self.assertEqual(self.read()['1']['reply']['text'], 'follow-up')

    def test_legacy_ui_does_not_offer_resending_confirmed_draft(self):
        source = (SCRIPTS / 'review-board.py').read_text()
        names = ('bugReplyPosted', 'bugBucket', 'draftHtml')
        functions = '\n'.join(
            line
            for line in source.splitlines()
            if any(line.startswith('function ' + name + '(') for name in names)
        )
        js = (
            "const esc=x=>x; const screenshotSlot=()=>'';\n"
            + functions
            + """
const assert = require('assert');
for (const r of [{draft:'old',replied:'2026-10-20'}, {draft:'old',reply:{status:'posted'}}]) {
  assert.equal(bugBucket(r), 'replied');
  assert.equal(draftHtml({id:61068,component:'openrgb'},r), '');
}
assert(draftHtml({id:1,component:'p'},{draft:'unsent'}).includes('Ответить'));
assert(!draftHtml({id:1,component:'p'},{draft:'pending',reply:{status:'requested'}}).includes('<button'));
const b={id:58608,component:'telegram-desktop'};
const scheduled=draftHtml(b,{draft:'later',task:437747,resolution:'FIXED',reply:{status:'after-commit',task:438050,close:false}},438050);
assert(scheduled.includes('отправка после коммита #438050 (задача DONE)'));
assert(scheduled.includes('без закрытия бага'));
assert(!scheduled.includes('<button'));
assert(!scheduled.includes('закрыть FIXED'));
const declined=draftHtml(b,{draft:'retained',reply:{status:'declined'}},438050);
assert(declined.includes('не отправлять — выбран отказ'));
assert(declined.includes('retained'));
assert(declined.includes('Ответить после коммита #438050'));
const otherTask=draftHtml(b,{draft:'later',reply:{status:'after-commit',task:437747}},438050);
assert(otherTask.includes('Не отправлять'));
const sending=draftHtml(b,{draft:'now',reply:{status:'requested',close:true}});
assert(sending.includes('ответ отправляется'));
assert(sending.includes('с закрытием бага'));
for (const reply of [undefined, {status:'failed'}]) {
  const unscheduled=draftHtml(b,{draft:'unsent',task:437747,reply},438050);
  assert(unscheduled.includes('отправка не запланирована'));
  assert(unscheduled.indexOf('</details>') < unscheduled.indexOf('<button'));
  assert.equal((unscheduled.match(/<button/g)||[]).length,4);
  assert(unscheduled.includes('Ответить после коммита #438050'));
}

"""
        )
        subprocess.run(['node', '-e', js], check=True, capture_output=True, text=True)

    def test_repeated_submission_does_not_emit_another_event(self):
        instance = object.__new__(board.Board)
        instance.directory = self.queue
        for row in (
            {'draft': 'old', 'replied': 'confirmed'},
            {'draft': 'pending', 'reply': {'status': 'requested'}},
            {'draft': 'later', 'reply': {'status': 'after-commit', 'task': 123}},
        ):
            with self.subTest(row=row):
                self.write({'1': row})
                with patch.object(instance, 'event') as event:
                    result = instance.bug_reply('demo', 1, 'old', False, 'tester')
                    self.assertFalse(result['ok'])
                    event.assert_not_called()
                self.assertEqual(self.read()['1'], row)

    def test_fix_and_cache_refresh_preserve_reply_and_open_bug(self):
        instance = object.__new__(board.Board)
        instance.directory = self.queue
        self.write(
            {
                '1': {
                    'package': 'demo',
                    'replied': 'confirmed',
                    'reply': {'status': 'posted', 'text': 'sent'},
                }
            }
        )
        with (
            patch.object(board, 'HISTORY', self.queue),
            patch.object(instance, 'review_tasks_by_package', return_value={}),
            patch.object(instance, 'event'),
        ):
            instance.bug_fix('demo', [1], 'investigate again', 'tester')
        self.assertEqual(self.read()['1']['reply']['text'], 'sent')
        self.assertEqual(self.read()['1']['replied'], 'confirmed')
        cached = {'bugs': [{'id': 1, 'status': 'NEW', 'component': 'demo'}]}
        with (
            patch.object(board, 'MAINTAINER_NICK', 'tester'),
            patch.object(board.cache, 'refresh_later', return_value=cached),
            patch.object(instance, 'review_tasks_by_package', return_value={}),
        ):
            response = instance.my_bugs()
        self.assertEqual(response['bugs'], cached['bugs'])
        self.assertEqual(response['requested']['1']['reply']['status'], 'posted')


if __name__ == '__main__':
    unittest.main()
