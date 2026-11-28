'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
class Element {
  constructor(tag) { this.tag = tag; this.children = []; this.dataset = {}; this.value = ''; }
  append(...items) { this.children.push(...items); }
  replaceChildren() { this.children = []; }
  set textContent(value) { this.value = String(value); this.children = []; }
  get textContent() { return this.value + this.children.map(e => e.textContent).join(''); }
  querySelectorAll() { return this.children.flatMap(e => [...(e.tag === 'details' && e.open ? [e] : []), ...e.querySelectorAll()]); }
}
const elements = Object.fromEntries(['journal-rows','journal-prev','journal-next','journal-status','journal-page','refresh'].map(id => [id, new Element('div')]));
const requests = [], timers = [];
const job = {id:'test',executor:'codex-cli',agent:'Codex CLI',model:'known-model',task_preview:'<img onerror=alert(1)>',packages:['pkg'],usage:{input_tokens:0},events:[{time:'now',event:'completed',exit_code:0}]};
vm.runInNewContext(fs.readFileSync(__dirname + '/../web/agent-journal.js', 'utf8'), {
  document:{getElementById:id=>elements[id],createElement:tag=>new Element(tag)}, AbortSignal,
  fetch:async url=>{ requests.push(url); return {ok:true,json:async()=>({jobs:[job,{id:'old',executor:'legacy'}],total:101,has_more:true})}; },
  setInterval:fn=>timers.push(fn)
});
const settle = () => new Promise(resolve => setImmediate(resolve));
(async()=>{
  await settle();
  assert.match(elements['journal-rows'].textContent, /<img onerror=alert\(1\)>/);
  assert.match(elements['journal-rows'].textContent, /0 \/ неизвестно \/ неизвестно/);
  assert.equal(elements['journal-rows'].children[0].children[1].children.at(-1).href, '/agent-logs?job=test');
  assert.match(elements['journal-rows'].children[1].textContent, /Полные логи недоступны/);
  const details = elements['journal-rows'].children[0].children[1].children[2]; details.open = true;
  await timers[0](); await settle();
  assert.equal(elements['journal-rows'].querySelectorAll().length, 1);
  await elements['journal-next'].onclick(); await settle();
  assert.match(requests.at(-1), /offset=50/);
  assert.equal(elements['journal-page'].textContent, '51–100 из 101');
  const source = fs.readFileSync(__dirname + '/../bin/review-board.py','utf8');
  const watch = source.split("WATCH_JS = r'''<script>\n")[1].split('loadWatch();setInterval')[0];
  for (const [status,fresh,automatic] of [['running',true,true],['running',false,false],['stale',false,false],['stopped',false,false]]) {
    const el = {};
    const context = {document:{getElementById:()=>el},fetch:async()=>({ok:true,json:async()=>({watching:false,pending:56,kinds:[],dispatcher:{status,heartbeat_fresh:fresh}})})};
    vm.runInNewContext(watch,context); await context.loadWatch();
    assert.equal(el.innerHTML.includes('Автодиспетчер работает'), automatic);
    assert.match(el.innerHTML,/56<\/b> событий требуют разбора/);
    assert.equal(el.innerHTML.includes('не следит'), !automatic);
  }
  console.log('Agent journal paging, safe text, unknown usage, open details and truthful watcher states passed');
})().catch(error=>{console.error(error);process.exitCode=1;});
