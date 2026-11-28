#!/usr/bin/env python3
"""Execute the actual mentees JavaScript, including its shared renderers, offline."""
from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import importlib.util
import json
from pathlib import Path
import subprocess
import unittest

spec = importlib.util.spec_from_file_location('board', BIN.joinpath('review-board.py'))
board = importlib.util.module_from_spec(spec)
spec.loader.exec_module(board)


class MenteeUI(unittest.TestCase):
    def test_render_and_failed_refresh(self):
        script = board.MENTEE_PAGE.rsplit('<script>', 1)[1].rsplit('</script>', 1)[0]
        harness = r'''
const vm=require('node:vm'),assert=require('node:assert/strict');
const nodes=new Map();const node=id=>{if(!nodes.has(id))nodes.set(id,{innerHTML:'',textContent:'',style:{}});return nodes.get(id)};
let mode='ok',calls=0;
const task={task:123,owner:'test',repo:'sisyphus',state:'TESTED',try:1,packages:['pkg'],subtasks:[],
 rdeps:{pkg:{runtime:['dependent'],build:['builder']}},
 bugs:{packages:{pkg:[{id:42,status:'NEW',summary:'a < b'}]}},
 security_missing:[{package:'pkg',branch:'p11'}],branch_bug_missing:[{package:'pkg',branch:'p11',bugs:[42]}],
 branch_bugs:[{bug:42,branch:'p11'}]};
const fixture={mentees:['test'],me:'mentor',tasks:[task],updates:[],errors:[],updated:'12:00'};
const context=vm.createContext({console,AbortController,document:{querySelector:node,getElementById:id=>node('#'+id),
 querySelectorAll:()=>[],addEventListener(){},body:{classList:{toggle(){}}}},
 localStorage:{getItem(){return ''},setItem(){}},setInterval(){},clearTimeout,
 setTimeout:(f,ms)=>setTimeout(f,ms===15000?20:ms),
 fetch:async(url,options)=>{if(url==='/api/whoami')return {json:async()=>({})};calls++;
  if(mode==='hang')return new Promise((resolve,reject)=>options.signal.addEventListener('abort',()=>reject(Object.assign(new Error(),{name:'AbortError'}))));
  if(mode==='network')throw new Error('network unavailable');
  return {ok:mode!=='http',status:503,json:async()=>{if(mode==='json')throw new SyntaxError('bad JSON');return fixture}};
 }});
vm.runInContext(SCRIPT,context);
(async()=>{
 assert.equal(await vm.runInContext('loading',context),true);
 const html=node('#tasks').innerHTML;
 for(const text of ['#123','dependent','builder','#42','a &lt; b','Security:'])assert.ok(html.includes(text),text);
 // Shared review renderer retains bug drafts; mentees do not depend on the review-only BDATA.
 vm.runInContext('function cardDraft(){return "DRAFT"}',context);
 assert.ok(vm.runInContext('bugsHtml(DATA.tasks[0])',context).includes('DRAFT'));
 assert.ok(!vm.runInContext('bugsHtml(DATA.tasks[0],false)',context).includes('DRAFT'));
 for(const failure of ['http','network','json','hang']){
  mode=failure;const before=calls;
  const first=vm.runInContext('load(true)',context),second=vm.runInContext('load()',context);
  assert.equal(first,second);assert.equal(await first,false);assert.equal(calls,before+1);
  assert.equal(node('#tasks').innerHTML,html);assert.match(node('#errors').textContent,/ранее загруженные/);
  assert.equal(vm.runInContext('loading',context),null);
 }
 vm.runInContext('loaded=false',context);mode='hang';await vm.runInContext('load()',context);
 assert.match(node('#tasks').innerHTML,/Задачи не загружены/);assert.match(node('#errors').textContent,/15 секунд/);
 mode='ok';assert.equal(await vm.runInContext('load(true)',context),true);assert.equal(node('#errors').textContent,'');
 fixture.tasks=[];await vm.runInContext('load(true)',context);assert.match(node('#tasks').innerHTML,/открытых задач нет/);
 console.log('render, errors, timeout, coalescing, retained data, recovery: PASS');
})().catch(e=>{console.error(e);process.exitCode=1});
'''
        result = subprocess.run(['node'], input='const SCRIPT=' + json.dumps(script) + ';\n' + harness,
                                text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == '__main__':
    unittest.main()
