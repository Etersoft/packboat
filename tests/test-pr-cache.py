#!/usr/bin/python3
"""Offline checks of PR cache deadlines and the local countdown."""
from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import importlib.util
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import cache
import settings
import upstream_prs


class PrCache(unittest.TestCase):
    def test_deadline_survives_failed_refresh_and_changes_after_success(self):
        with tempfile.TemporaryDirectory(dir=settings.tmp_dir()) as tmp, \
                patch.object(cache, 'ROOT', Path(tmp)), \
                patch.object(upstream_prs, 'GITHUB_USER', 'demo'), \
                patch.dict(cache.TTL, {'github-prs': 17}), \
                patch.object(upstream_prs, '_search', return_value=[]) as search:
            self.assertIsNone(upstream_prs.cache_info())
            upstream_prs.our_prs()
            path = cache.path_of('github-prs', 'demo')
            os.utime(path, (1000, 1000))
            with patch.object(cache.time, 'time', return_value=1010):
                self.assertEqual(upstream_prs.cache_info(), {'updated_at': 1000, 'expires_at': 1017, 'server_time': 1010})
                upstream_prs.our_prs()
                self.assertEqual(search.call_count, 1)
            search.side_effect = RuntimeError('offline')
            with patch.object(cache.time, 'time', return_value=1020):
                self.assertEqual(upstream_prs.our_prs(), [])
                self.assertEqual(upstream_prs.cache_info()['expires_at'], 1017)
            search.side_effect = None
            upstream_prs.our_prs(force=True)
            self.assertGreater(upstream_prs.cache_info()['expires_at'], 1017)
            path.write_text('broken JSON\n')
            self.assertIsNone(upstream_prs.cache_info())
            with patch.object(upstream_prs, 'GITHUB_USER', ''):
                self.assertIsNone(upstream_prs.cache_info())

    def test_countdown_uses_server_time_without_requests(self):
        spec = importlib.util.spec_from_file_location('pr_cache_board', BIN.joinpath('review-board.py'))
        board = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(board)
        function = board.js_blocks(board.PRS_PAGE, ('function updatePrCache',))
        script = r"""
const assert=require('assert');
let now=5000,cacheReceivedAt=5000,MODE='open';
const performance={now:()=>now},node={},$=()=>node;
let DATA={user:'demo',cache:{expires_at:2061,server_time:2000}};
global.fetch=()=>{throw Error('countdown must not fetch')};
""" + function + r"""
updatePrCache();assert.match(node.textContent,/0:01:01/);
now+=1000;updatePrCache();assert.match(node.textContent,/0:01:00/);
now+=60000;updatePrCache();assert.match(node.textContent,/истёк/);
now+=3600000;updatePrCache();assert.match(node.textContent,/истёк/);
DATA.cache={expires_at:6200,server_time:2000};cacheReceivedAt=now;
updatePrCache();assert.match(node.textContent,/1:10:00/);
MODE='unsent';updatePrCache();assert.equal(node.hidden,true);
MODE='open';updatePrCache();assert.equal(node.hidden,false);
DATA.cache=null;updatePrCache();assert.match(node.textContent,/недоступен/);
DATA.cache={expires_at:null};updatePrCache();assert.match(node.textContent,/без срока/);
DATA.user='';updatePrCache();assert.equal(node.hidden,true);
"""
        subprocess.run(['node', '-e', script], check=True, capture_output=True, text=True)
        self.assertIn('role="timer" aria-live="off"', board.PRS_PAGE)


if __name__ == '__main__':
    unittest.main()
