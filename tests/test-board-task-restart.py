#!/usr/bin/env python3
"""Offline restart action and actual browser helper regression checks."""
from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import importlib.util
import subprocess
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

spec = importlib.util.spec_from_file_location('board', BIN.joinpath('review-board.py'))
board = importlib.util.module_from_spec(spec)
spec.loader.exec_module(board)


class TaskRestartTest(unittest.TestCase):
    def test_run_checks_current_state_and_preserves_branch_message(self):
        fixture = board.Board.__new__(board.Board)
        fixture.gita_ls = Mock(return_value=([{'task': 42, 'state': 'FAILED'}], None))
        fixture.event = Mock()
        fixture.refresh_after_change = Mock()
        with patch.object(board.subprocess, 'run', return_value=SimpleNamespace(returncode=0, stdout='ok', stderr='')) as run:
            self.assertEqual(fixture.action(42, 'run', 'branch reason', 'lav')[0], 200)
            run.assert_called_once_with(['gita', 'run', '42', '-m', 'branch reason'], capture_output=True, text=True, timeout=300)
            fixture.gita_ls.assert_called_with(force=True)
            run.reset_mock()
            fixture.gita_ls.return_value = ([{'task': 42, 'state': 'BUILDING'}], None)
            self.assertEqual(fixture.action(42, 'run', '', 'lav')[0], 409)
            self.assertEqual(fixture.action(99, 'run', '', 'lav')[0], 400)
            run.assert_not_called()

    def test_browser_restart_guard_cancel_failure_and_repair(self):
        helpers = board.PAGE[board.PAGE.index('function taskRestartButton'):board.PAGE.index('function taskReturnButton')]
        action = board.PAGE[board.PAGE.index('const TASK_ACTIONS='):board.PAGE.index('// diff rendering')]
        repair = board.EVENTS_PAGE[board.EVENTS_PAGE.index('function blockerLinks'):board.EVENTS_PAGE.index('function render()')]
        script = r'''
const assert=require('node:assert/strict');
const esc=x=>String(x).replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('"','&quot;');
let sends=0, prompts=0, release, mode='wait', loads=0;
const toast=()=>{}, load=async()=>{loads++}, askConfirm=async()=>true;
const askPrompt=async()=>{prompts++;if(mode==='cancel')return null;if(mode==='reason')return 'branch reason';return new Promise(r=>{release=r})};
const fetch=async(url,opts)=>{sends++;assert.equal(url,'/api/run');assert.equal(JSON.parse(opts.body).task,42);if(mode==='error')throw Error('offline');return {ok:true,json:async()=>({output:'ok'})}};
''' + helpers + action + repair + r'''
(async()=>{
 const s={allowed:{run:['FAILED']}};
 assert.match(taskRestartButton(42,{state:'FAILED',branch:'sisyphus'},s),/Перезапустить/);
 assert.match(taskRestartButton(42,{state:'FAILED'},s),/act\('run'/);
 assert.equal(taskRestartButton(42,{state:'BUILDING'},s),'');
 const a={},b={};const first=act('run',42,'sisyphus',a);
 await act('run',42,'sisyphus',b);assert.equal(prompts,1);assert.equal(a.disabled,true);
 release('');await first;assert.equal(sends,1);assert.equal(a.disabled,false);
 mode='cancel';await act('run',42,'sisyphus',a);assert.equal(sends,1);assert.equal(a.disabled,false);
 mode='reason';await act('run',42,'p11',a);assert.equal(sends,2);
 mode='error';const failed=act('run',42,'sisyphus',a);release('');await failed;assert.equal(a.disabled,false);
 mode='cancel';await act('run',42,'sisyphus',a);assert.equal(a.disabled,false);
 const text=blockerLinks({triage:{repair:{owner:'<owner>',status:'waiting',job_id:'job&1',reason:'<reason>',next_check:1700000000}}});
 assert.ok(text.includes('&lt;owner>'));assert.ok(text.includes('&lt;reason>'));
 assert.ok(text.includes('job%261'));assert.ok(text.includes(new Date(1700000000000).toLocaleString()));
})().catch(e=>{console.error(e);process.exitCode=1});
'''
        subprocess.run(['node', '-e', script], check=True, capture_output=True, text=True)
        self.assertIn('${taskRestartButton(t.task,t.live,s)}', board.TASKS_PAGE)
        self.assertIn("k==='run'&&t.state==='FAILED'?'Перезапустить':label", board.TASKS_PAGE)
        self.assertIn('${taskRestartButton(t.task,t.live,LASTS||{})}', board.REVIEW_PAGE)


if __name__ == '__main__':
    unittest.main()
