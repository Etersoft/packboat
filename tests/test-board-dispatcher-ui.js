/* Minimal DOM fixture exercises the actual renderer without external dependencies. */
'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
class Element {
  constructor(tag) {
    this.tag = tag; this.children = []; this.dataset = {}; this.value = '';
    this.classList = {remove(){}, add(){}};
  }
  append(item) { item.parent = this; this.children.push(item); }
  get textContent() { return this.value + this.children.map(child => child.textContent).join(''); }
  set textContent(value) { this.value = String(value); this.children = []; }
  get lastElementChild() { return this.children.at(-1); }
  remove() { this.parent.children.splice(this.parent.children.indexOf(this), 1); }
  insertBefore(item, before) {
    item.remove();
    this.children.splice(before ? this.children.indexOf(before) : this.children.length, 0, item);
  }
}
const root = new Element('section');
const document = {head:new Element('head'), hidden:false, getElementById:()=>root, createElement:tag=>new Element(tag)};
let data = {status:'running', heartbeat:'now', queued_cli_count:2, active_job:'<img onerror=alert(1)>',
  jobs:[{id:'job',packages:['pkg'],status:'running',usage:{input_tokens:100,cached_input_tokens:40,output_tokens:20}}],
  packages:[{packages:['a','b'],attribution:'shared',measured_jobs:1,job_count:2,missing_jobs:1,usage:{input_tokens:100}}],
  coverage:{missing_jobs:1},usage:{input_tokens:100,cached_input_tokens:40,output_tokens:20},
  events:Array.from({length:80}, (_,i)=>({time:String(i),event:'completed'}))};
const timers = [];
vm.runInNewContext(fs.readFileSync(__dirname + '/board-static/dispatcher.js', 'utf8'), {
  document, AbortController, fetch:async()=>({ok:true,json:async()=>data}),
  setTimeout:(callback, delay)=>{if(delay===5000) timers.push(callback); return 1;},clearTimeout(){}
});
const settle = () => new Promise(resolve=>setImmediate(resolve));
function descendants(item, tag) { return item.children.flatMap(child=>[...(child.tag===tag?[child]:[]),...descendants(child,tag)]); }
(async()=>{
  await settle();
  assert.equal(root.dataset.status,'running');
  assert.match(root.textContent, /<img onerror=alert\(1\)>/);
  assert.equal(descendants(root,'img').length,0);
  assert.match(root.textContent,/Общие расходы группы/);
  assert.match(root.textContent,/сумма неполная/);
  assert.match(root.textContent,/неизвестно/);
  assert.equal(descendants(root,'li').length,30);
  const details = descendants(root,'details')[0]; details.open = true;
  const originalRow = descendants(root,'tbody')[0].children[0];
  data.jobs[0].usage.output_tokens = 21;
  await timers.shift()(); await settle();
  assert.equal(descendants(root,'tbody')[0].children[0],originalRow);
  assert.equal(details.open,true);
  assert.equal(originalRow.children[4].textContent,'21');
  data = {status:'stopped', jobs:[], packages:[],events:[]};
  await timers.shift()(); await settle();
  assert.equal(root.dataset.status,'stopped');
  assert.match(root.textContent,/Пока нет записей/);
  assert.equal(descendants(root,'li').length,1);
  await timers.shift()(); await settle();
  for (const body of descendants(root,'tbody')) assert.equal(body.children.length,1);
  console.log('Dispatcher UI: safe text, bounded events, shared/unknown usage, incremental rows and stopped state passed');
})().catch(error=>{console.error(error);process.exitCode=1;});
