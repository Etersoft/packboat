#!/usr/bin/env python3
"""Offline checks for card-scoped reply decisions and commit protection."""

import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import settings


spec = importlib.util.spec_from_file_location('reply_commit_board', Path(__file__).with_name('review-board.py'))
board = importlib.util.module_from_spec(spec)
spec.loader.exec_module(board)


class ReplyCommit(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=settings.get('TMP_DIR'))
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)
        (self.directory / 'evidence').mkdir()
        self.path = self.directory / 'evidence/bug-fix.json'
        self.instance = board.Board(self.directory)
        self.item = {'task': 438050, 'packages': ['telegram-desktop'],
                     'bugs': {'packages': {'telegram-desktop': [{'id': 1}, {'id': 2}]}}}
        self.live = {'task': 438050, 'state': 'TESTED', 'subtasks': '[test-only]', 'branch': 'sisyphus'}
        self.patches = [patch.object(self.instance, 'test_rebuilds', return_value={}),
                        patch.object(board, 'HISTORY', self.directory)]
        for mock in self.patches:
            mock.start()
            self.addCleanup(mock.stop)

    def write(self, entries):
        self.path.write_text(json.dumps(entries) + '\n')

    def draft(self, **extra):
        return {'package': 'telegram-desktop', 'task': 437747, 'draft': 'reply', **extra}

    def test_old_task_drafts_are_all_blocked_and_unrelated_bugs_ignored(self):
        self.write({str(i): self.draft() for i in (1, 2, 3)})
        reasons = self.instance.commit_blockers(self.item, self.live)
        self.assertEqual(len(reasons), 2)
        self.assertIn('#1', reasons[0])
        self.assertIn('#2', reasons[1])

    def test_only_current_task_after_commit_satisfies_decision(self):
        for status in ('posted', 'requested', 'declined', 'after-commit'):
            with self.subTest(status=status):
                self.write({'1': self.draft(reply={'status': status, 'task': 438050})})
                self.assertEqual(self.instance.commit_blockers(self.item, self.live), [])
        self.write({'1': self.draft(reply={'status': 'after-commit', 'task': 437747})})
        self.assertIn('#437747', self.instance.commit_blockers(self.item, self.live)[0])

    def test_decline_preserves_draft_and_previous_decision_and_cancels_waiting(self):
        previous = {'status': 'after-commit', 'task': 437747, 'text': 'edited'}
        self.write({'1': self.draft(reply=previous)})
        self.assertTrue(self.instance.bug_reply_decline('telegram-desktop', 1, 'user')['ok'])
        entry = json.loads(self.path.read_text())['1']
        self.assertEqual(entry['draft'], 'reply')
        self.assertEqual(entry['replies'], [previous])
        self.assertEqual(entry['reply']['status'], 'declined')
        self.assertFalse(board.bug_replies.posted(entry))
        self.assertEqual(self.instance.commit_blockers(self.item, self.live), [])
        with patch.object(self.instance, 'event') as event:
            self.instance.due_bug_replies()
            event.assert_not_called()

    def test_decline_rejects_wrong_package_and_inflight_posts(self):
        for status in ('requested', 'posted'):
            self.write({'1': self.draft(reply={'status': status})})
            before = self.path.read_text()
            self.assertFalse(self.instance.bug_reply_decline('telegram-desktop', 1, 'user')['ok'])
            self.assertFalse(self.instance.bug_reply_decline('other', 1, 'user')['ok'])
            self.assertEqual(json.loads(before), json.loads(self.path.read_text()))

    def test_new_draft_after_decline_requires_a_new_decision(self):
        reply = {'status': 'declined', 'text': 'reply'}
        entry = self.draft(reply=reply, replied='old-timestamp')
        self.assertFalse(board.bug_replies.posted(entry))
        board.bug_replies.set_draft(entry, 'reply')
        self.assertEqual(entry['reply'], reply)
        board.bug_replies.set_draft(entry, 'new content')
        self.assertNotIn('reply', entry)
        self.assertNotIn('replied', entry)
        self.assertEqual(entry['replies'], [reply])
        self.write({'1': entry})
        self.assertEqual(len(self.instance.commit_blockers(self.item, self.live)), 1)

    def test_scheduling_after_decline_retains_refusal_history(self):
        reply = {'status': 'declined', 'text': 'reply'}
        self.write({'1': self.draft(reply=reply)})
        with patch.object(self.instance, 'event') as event:
            result = self.instance.bug_reply('telegram-desktop', 1, 'edited', False, 'user', after=438050)
            self.assertTrue(result['ok'])
            event.assert_not_called()
        entry = json.loads(self.path.read_text())['1']
        self.assertEqual(entry['replies'], [reply])
        self.assertEqual(entry['reply']['status'], 'after-commit')

    def test_direct_commit_reports_every_reason_and_never_executes(self):
        self.write({'1': self.draft(), '2': self.draft()})
        self.item['rework'] = {'status': 'requested'}
        self.live['state'] = 'FAILED'
        with patch.object(self.instance, 'review', return_value=[self.item]), \
                patch.object(self.instance, 'gita_ls', return_value=([self.live], None)), \
                patch.object(board.subprocess, 'run') as run:
            code, result = self.instance.commit(438050)
        self.assertEqual(code, 409)
        self.assertEqual(len(result['reasons']), 4)
        self.assertEqual(result['error'], '\n'.join(result['reasons']))
        run.assert_not_called()

    def test_group_commit_cannot_bypass_draft_decision(self):
        self.write({'1': self.draft(), '2': self.draft()})
        other = {**self.item, 'task': 438051}
        with patch.object(self.instance, 'review', return_value=[self.item, other]), \
                patch.object(self.instance, 'gita_ls', return_value=([self.live, {**self.live, 'task': 438051}], None)), \
                patch.object(board.subprocess, 'run') as run:
            code, result = self.instance.group_commit([438050, 438051], '')
        self.assertEqual(code, 409)
        self.assertEqual(len(result['reasons']), 4)
        run.assert_not_called()


if __name__ == '__main__':
    unittest.main()
