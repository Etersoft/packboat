#!/usr/bin/env python3
"""Offline checks for independent reply decisions and task commit protection."""

from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import settings


spec = importlib.util.spec_from_file_location('reply_commit_board', BIN.joinpath('review-board.py'))
board = importlib.util.module_from_spec(spec)
spec.loader.exec_module(board)


class ReplyCommit(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=settings.tmp_dir())
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)
        (self.directory / 'evidence').mkdir()
        # Sisyphus tasks need a passed docker clean and upgrade test too (ecc2d525): the card's package has one
        tests = self.directory / 'evidence/docker-tests'
        tests.mkdir()
        (tests / 'telegram-desktop@sisyphus.json').write_text(json.dumps(
            {'branch': 'sisyphus', 'result': 'passed',
             'runs': [{'mode': 'clean', 'result': 'passed'}, {'mode': 'upgrade', 'result': 'passed'}]}))
        self.path = self.directory / 'evidence/bug-fix.json'
        self.instance = board.Board(self.directory)
        # offline: no foreign tasks (the Commit check asks taskoteka for every package of the task)
        foreign = patch.object(board.package_busy, 'foreign', lambda names, branch='sisyphus', user=None: {})
        foreign.start()
        self.addCleanup(foreign.stop)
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

    def test_old_task_drafts_do_not_block_commit(self):
        self.write({str(i): self.draft() for i in (1, 2, 3)})
        self.assertEqual(self.instance.commit_blockers(self.item, self.live), [])

    def test_reply_status_and_scheduled_task_do_not_block_commit(self):
        for status in ('posted', 'requested', 'declined', 'after-commit', 'failed'):
            for task in (438050, 437747):
                with self.subTest(status=status, task=task):
                    self.write({'1': self.draft(reply={'status': status, 'task': task})})
                    self.assertEqual(self.instance.commit_blockers(self.item, self.live), [])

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

    def test_new_draft_after_decline_resets_decision_without_blocking_commit(self):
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
        self.assertEqual(self.instance.commit_blockers(self.item, self.live), [])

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
        self.assertEqual(len(result['reasons']), 2)
        self.assertIn('переделка', result['reasons'][0])
        self.assertIn('FAILED', result['reasons'][1])
        self.assertEqual(result['error'], '\n'.join(result['reasons']))
        run.assert_not_called()

    def test_direct_commit_with_undecided_drafts_preserves_replies(self):
        self.write({'1': self.draft(), '2': self.draft()})
        before = self.path.read_text()
        with patch.object(self.instance, 'review', return_value=[self.item]), \
                patch.object(self.instance, 'gita_ls', return_value=([self.live], None)), \
                patch.object(self.instance, 'event') as event, \
                patch.object(self.instance, 'refresh_after_change'), \
                patch.object(board.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '', '')) as run:
            code, result = self.instance.commit(438050)
        self.assertEqual(code, 200)
        self.assertEqual(result['rc'], 0)
        run.assert_called_once_with(['gita', 'commit', '438050'], capture_output=True, text=True, timeout=300)
        self.assertEqual(event.call_args.args[0], 'commit')
        self.assertEqual(self.path.read_text(), before)

    def test_group_commit_with_undecided_drafts_is_accepted(self):
        self.write({'1': self.draft(), '2': self.draft()})
        before = self.path.read_text()
        other = {**self.item, 'task': 438051}
        with patch.object(self.instance, 'review', return_value=[self.item, other]), \
                patch.object(self.instance, 'gita_ls', return_value=([self.live, {**self.live, 'task': 438051}], None)), \
                patch.object(board.subprocess, 'run') as run, \
                patch.object(board.threading, 'Thread') as thread:
            code, result = self.instance.group_commit([438050, 438051], '')
        self.assertEqual(code, 202)
        self.assertTrue(result['started'])
        self.assertEqual(result['tasks'], [438050, 438051])
        run.assert_called_once()
        thread.return_value.start.assert_called_once()
        self.assertEqual(self.path.read_text(), before)

    def test_group_commit_preserves_rework_and_state_blockers(self):
        self.write({'1': self.draft(), '2': self.draft()})
        self.item['rework'] = {'status': 'working'}
        other = {**self.item, 'task': 438051}
        with patch.object(self.instance, 'review', return_value=[self.item, other]), \
                patch.object(self.instance, 'gita_ls', return_value=([self.live, {**self.live, 'task': 438051, 'state': 'FAILED'}], None)), \
                patch.object(board.subprocess, 'run') as run:
            code, result = self.instance.group_commit([438050, 438051], '')
        self.assertEqual(code, 409)
        self.assertEqual(len(result['reasons']), 3)
        run.assert_not_called()

    def test_other_task_blockers_remain(self):
        for extra, live, marker in (
            ({'in_group': {'new': 438051}}, self.live, 'групповом commit'),
            ({'test_rebuild': 438049}, self.live, 'тестовая пересборка'),
            ({'rework': {'status': 'requested'}}, self.live, 'переделка'),
            ({}, None, 'нет в taskoteka'),
        ):
            with self.subTest(extra=extra, live=live):
                reasons = self.instance.commit_blockers({**self.item, **extra}, live)
                self.assertEqual(len(reasons), 1)
                self.assertIn(marker, reasons[0])

    def test_branch_task_needs_a_passed_upgrade_test_in_its_branch(self):
        item = {'task': 437759, 'packages': ['roundcube 1.4.11-alt2 -> 1.7.5-alt1 (p10)']}
        live = {**self.live, 'task': 437759, 'branch': 'p10'}
        tests = self.directory / 'evidence/docker-tests'
        self.assertIn('нет docker-теста обновления в p10', self.instance.commit_blockers(item, live)[0])
        record = {'branch': 'p10', 'version': '1.7.5-alt1', 'result': 'failed',
                  'runs': [{'mode': 'upgrade', 'result': 'failed'}], 'details': 'the upgrade removed installed roundcube-apache2'}
        (tests / 'roundcube@p10.json').write_text(json.dumps(record))
        self.assertIn('removed installed', self.instance.commit_blockers(item, live)[0])
        record.update(result='passed', runs=[{'mode': 'clean', 'result': 'passed'}])
        (tests / 'roundcube@p10.json').write_text(json.dumps(record))
        self.assertIn('не пройден', self.instance.commit_blockers(item, live)[0])
        record['runs'].append({'mode': 'upgrade', 'result': 'passed'})
        (tests / 'roundcube@p10.json').write_text(json.dumps(record))
        self.assertEqual(self.instance.commit_blockers(item, live), [])
        self.assertEqual(self.instance.commit_blockers(self.item, self.live), [])

    def test_review_card_enables_commit_and_selection_with_undecided_drafts(self):
        self.write({'1': self.draft(), '2': self.draft()})
        cards = []
        for rework in ({}, {'status': 'requested'}):
            item = {**self.item, 'live': self.live, 'rework': rework}
            item['commit_blockers'] = self.instance.commit_blockers(item, self.live)
            cards.append(item)
        render = re.search(r'function reviewCard\(.*?(?=\nasync function commit\()', board.PAGE, re.S).group()
        harness = r'''
const assert=require('node:assert/strict');
const location={hash:''},SEL=new Set(),TASKURL='',LV={},GIRAR='',LASTS={},ACT_TIPS={};
const stopBtn=()=>['rm','Удалить',''];
const esc=x=>String(x??''),cardFolded=()=>false,pkgsHead=t=>t.packages.join(', ');
const empty=()=>'';
const aclHtml=empty,dependsHtml=empty,commentHtml=empty,aheadHtml=empty,pkgTableHtml=empty,
 findingsHtml=empty,extHtml=empty,rdepsTaskHtml=empty,standsHtml=empty,branchLinkHtml=empty,branchCopiesHtml=empty,
 bugsHtml=empty,upstreamHtml=empty,screenshotSlot=empty,rwLog=empty,cardQuestions=empty,taskRestartButton=empty,cardUsageHtml=empty,
 cveBadge=empty,rwExec=empty,bugDepsHtml=empty;
for(const [index,card] of cards.entries()){
 const html=reviewCard(card);
 const commit=html.match(/<button[^>]*onclick="commit\([^>]*>/)[0];
 const selection=html.match(/<input[^>]*class="sel"[^>]*>/)[0];
 assert.equal(commit.includes('disabled'),index===1);
 assert.equal(selection.includes('disabled'),index===1);
 assert.equal(html.includes('До Commit:'),index===1);
}
'''
        result = subprocess.run(['node', '-e', 'const cards=' + json.dumps(cards) + ';\n' + render + harness],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == '__main__':
    unittest.main()
