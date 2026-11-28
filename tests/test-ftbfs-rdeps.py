#!/usr/bin/env python3
"""Offline tests for on-demand FTBFS reverse dependencies and the shared cache."""

from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import importlib.util
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

import settings

SCRIPTS = BIN
spec = importlib.util.spec_from_file_location('rdeps_board', SCRIPTS / 'review-board.py')
board = importlib.util.module_from_spec(spec)
spec.loader.exec_module(board)
rdeps = board.RDEPS


class Rdeps(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=settings.tmp_dir())
        self.addCleanup(self.tmp.cleanup)
        self.queue = Path(self.tmp.name)
        self.board = board.Board(self.queue)

    @staticmethod
    def api(method, route, params, **kwargs):
        assert method == 'get' and route == '/dependencies/what_depends_src'
        # RDB maps the requested source to all its binary provides. Consumers
        # are source packages; several binary/architecture edges repeat them.
        edges = [('app', 'app-cli', 'libdemo1', 'x86_64'),
                 ('app', 'app-gui', 'libdemo-extra', 'i586'),
                 ('demo', 'demo-tools', 'libdemo1', 'x86_64')]
        if params['dp_type'] == 'source':
            edges = [('builder', 'builder', 'libdemo-devel', 'src')]
        return {'dependencies': [
            {'name': src, 'branch': params['branch'], 'depends': [{
                'requires': {'name': binary, 'arch': arch},
                'provides': {'name': provided, 'arch': 'noarch'},
            }]} for src, binary, provided, arch in edges]}

    def test_subpackages_dedup_types_branch_and_shared_cache(self):
        with patch.object(rdeps, 'rdb', side_effect=self.api) as api:
            status, result = self.board.package_rdeps('demo', 'p11')
            self.assertEqual(status, 200)
            self.assertEqual(result['runtime'], ['app'])
            self.assertEqual(result['build'], ['builder'])
            self.assertEqual(result['branch'], 'p11')
            self.assertEqual(api.call_count, 2)
            self.assertTrue(all(c.args[2]['branch'] == 'p11' for c in api.call_args_list))
            self.board.package_rdeps('demo', 'p11')
            self.assertEqual(api.call_count, 2)
            rdeps.cached(self.queue, 'demo')
            self.assertEqual(api.call_count, 4)
            # The existing card reader shares the Sisyphus record with the new API.
            self.assertEqual(self.board.rdeps(['demo'])['demo']['runtime'], ['app'])
            self.board.package_rdeps('demo', 'Sisyphus')
            self.assertEqual(api.call_count, 4)
            self.assertTrue((self.queue / 'evidence/rdeps/demo.json').exists())
            self.assertTrue((self.queue / 'evidence/rdeps/p11/demo.json').exists())

    def test_twelve_hours_then_refresh_and_stale_error(self):
        with patch.object(rdeps, 'rdb', side_effect=self.api) as api:
            self.board.package_rdeps('demo', 'p11')
            _, path = rdeps.cache_location(self.queue, 'demo', 'p11')
            stamp = time.time() - 11 * 3600
            os.utime(path, (stamp, stamp))
            self.board.package_rdeps('demo', 'p11')
            self.assertEqual(api.call_count, 2)
            stamp = time.time() - 13 * 3600
            os.utime(path, (stamp, stamp))
            self.board.package_rdeps('demo', 'p11')
            self.assertEqual(api.call_count, 4)
            os.utime(path, (stamp, stamp))
            api.side_effect = RuntimeError('offline')
            status, result = self.board.package_rdeps('demo', 'p11')
            self.assertEqual(status, 200)
            self.assertTrue(result['stale'])
            self.assertEqual(result['runtime'], ['app'])

    def test_empty_error_and_input_validation(self):
        with patch.object(rdeps, 'rdb', return_value=None):
            status, result = self.board.package_rdeps('empty', 'sisyphus')
            self.assertEqual((status, result['build'], result['runtime']), (200, [], []))
        with patch.object(rdeps, 'rdb', return_value={'message': 'bad answer'}) as api:
            self.assertEqual(self.board.package_rdeps('bad', 'p11')[0], 502)
            self.assertEqual(self.board.package_rdeps('bad', 'p11')[0], 502)
            self.assertEqual(api.call_count, 1)  # failure backoff
            for name, branch in [('../escape', 'p11'), ('demo', '../p11'), ('', 'p11')]:
                self.assertEqual(self.board.package_rdeps(name, branch)[0], 400)
            self.assertEqual(api.call_count, 1)

    def test_ui_lazy_loading_branch_escape_empty_and_error(self):
        functions = board.js_blocks(board.FTBFS_PAGE, (
            'function ftbfsRdepsButton', 'function ftbfsRdepsHtml',
            'async function toggleFtbfsRdeps',
        ))
        js = r"""
const assert=require('assert');
const DATA={branch:'p11'};
const esc=s=>String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
""" + functions + r"""
(async()=>{
 let calls=0,finish;
 global.fetch=async url=>{calls++;assert(url.includes('branch=p11'));return await new Promise(r=>finish=r)};
 const evil='<img src=x onerror="boom">';
 const button=ftbfsRdepsButton({name:evil});
 assert(button.includes('data-branch="p11"'));assert(!button.includes('<img'));
 assert(ftbfsRdepsButton({name:'demo',branch:'p10'}).includes('data-branch="p10"'));
 assert.equal(calls,0);
 const panel={hidden:true,innerHTML:'',textContent:''};
 const btn={nextElementSibling:panel,dataset:{package:'demo',branch:'p11'},
  expanded:'false',getAttribute(){return this.expanded},setAttribute(k,v){this.expanded=v}};
 const loading=toggleFtbfsRdeps(btn);
 assert.equal(btn.expanded,'true');assert(!panel.hidden);assert(panel.innerHTML.includes('Загрузка'));
 finish({ok:true,json:async()=>({branch:evil,checked_at:evil,build:[evil],runtime:['runtime-consumer']})});
 await loading;
 assert(!panel.innerHTML.includes('<img'));assert(panel.innerHTML.includes('&lt;img'));
 assert(panel.innerHTML.includes('BuildRequires'));assert(panel.innerHTML.includes('Requires'));
 await toggleFtbfsRdeps(btn);assert(panel.hidden);assert.equal(calls,1);
 global.fetch=async()=>({ok:false,status:502,json:async()=>({error:evil})});
 await toggleFtbfsRdeps(btn);assert(panel.textContent.includes(evil));
 assert(ftbfsRdepsHtml({branch:'p11',build:[],runtime:[]}).includes('Не найдены'));
 const linked=ftbfsRdepsHtml({branch:'p11',build:['pacemaker'],runtime:['lib+x']});
 assert(linked.includes('href="https://packages.altlinux.org/ru/p11/srpms/pacemaker/"'));
 assert(linked.includes('href="https://packages.altlinux.org/ru/p11/srpms/lib%2Bx/"'));
 assert(ftbfsRdepsHtml({branch:'p11',stale:true}).includes('устаревшие'));
})().catch(e=>{console.error(e);process.exit(1)});
"""
        subprocess.run(['node', '-e', js], check=True, capture_output=True, text=True)


class FtbfsQuestion(unittest.TestCase):
    """The FTBFS row links to its own board question (lav 2026-11-13: «Ссылка вопрос на главной не имеет
    персонализации»): an open one by its anchor, an answered one shows the answer."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=settings.tmp_dir())
        self.addCleanup(self.tmp.cleanup)
        self.queue = Path(self.tmp.name)
        self.board = board.Board(self.queue)

    def test_open_question_wins_then_latest_answer(self):
        import json
        (self.queue / 'review-board.json').write_text(json.dumps({'decisions': [
            {'id': 'old', 'packages': ['perl-B-C'], 'answer': 'patch', 'answered_at': '2026-10-01T00:00:00+00:00'},
            {'id': 'perl-b-c', 'packages': ['perl-B-C'], 'answer': 'Remove', 'answered_at': '2026-10-13T19:23:54+00:00'},
            {'id': 'open', 'packages': ['xpra']},
            {'id': 'done', 'packages': ['xpra'], 'answer': 'yes', 'answered_at': '2026-11-01T00:00:00+00:00'},
        ]}))
        questions = self.board.ftbfs_questions()
        self.assertEqual(questions['perl-B-C']['id'], 'perl-b-c')
        self.assertEqual(questions['xpra']['id'], 'open')
        self.assertNotIn('file', questions)

    def test_link_html(self):
        functions = board.js_blocks(board.FTBFS_PAGE, ('function ftbfsQuestion',))
        js = r"""
const assert=require('assert');
const esc=s=>String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
""" + functions + r"""
assert(ftbfsQuestion({id:'perl b/c',title:'t',answer:''}).includes('href="/#dq-perl%20b%2Fc"'));
const done=ftbfsQuestion({id:'x',title:'t',answer:'Remove <b>',answered_at:'2026-10-13T19:23:54'});
assert(done.includes('решено: Remove &lt;b&gt;'));assert(!done.includes('href'));
assert(ftbfsQuestion(null).includes('вопроса нет'));
"""
        subprocess.run(['node', '-e', js], check=True, capture_output=True, text=True)


if __name__ == '__main__':
    unittest.main()
