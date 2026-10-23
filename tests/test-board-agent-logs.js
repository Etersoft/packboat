'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
class Element {
  constructor(tag = '') { this.tag = tag; this.children = []; this.dataset = {}; this.textContent = ''; this.value = ''; }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children = children; }
  querySelectorAll(selector) {
    return this.children.flatMap(child => [
      ...(child.tag === 'details' && (selector !== 'details[open]' || child.open) ? [child] : []),
      ...child.querySelectorAll(selector)
    ]);
  }
}
const elements = Object.fromEntries(['log-job', 'log-file', 'log-content', 'log-status', 'log-download',
  'log-next', 'log-prev', 'log-reload', 'log-live', 'log-offset', 'log-jump', 'log-view', 'log-timeline']
  .map(id => [id, new Element()]));
elements['log-file'].value = 'events.jsonl'; elements['log-live'].checked = true;
const timers = [], requests = [];
let content = Buffer.from('<script>unsafe()</script> Привет\n{"partial":');
let identity = '1:2', status = 200, chunkSize = 29;
vm.runInNewContext(fs.readFileSync(__dirname + '/board-static/agent-logs.js', 'utf8'), {
  document: {getElementById: id => elements[id], createElement: tag => new Element(tag)}, location: {search: '?job=test'},
  URLSearchParams, AbortSignal, TextDecoder, TextEncoder, Uint8Array, atob,
  fetch: async (url, options) => {
    requests.push(url); assert.equal(options.credentials, 'include');
    const offset = Math.min(Number(new URL('http://localhost' + url).searchParams.get('offset')), content.length);
    const end = Math.min(offset + chunkSize, content.length);
    return {ok: status === 200, status, json: async () => ({offset, next_offset: end, size: content.length,
      identity, has_more: end < content.length, data_base64: content.subarray(offset, end).toString('base64')})};
  },
  setInterval: fn => timers.push(fn)
});
const settle = () => new Promise(resolve => setImmediate(resolve));
(async () => {
  await settle();
  await elements['log-next'].onclick();
  assert.equal(elements['log-content'].textContent, content.toString());
  assert.match(elements['log-download'].href, /job=test&file=events.jsonl&download=1/);
  content = Buffer.concat([content, Buffer.from('true}\n')]);
  await timers[0](); await settle();
  assert.equal(elements['log-content'].textContent, content.toString());
  assert.equal(elements['log-next'].disabled, true);
  elements['log-live'].checked = false;
  const count = requests.length; timers[0](); assert.equal(requests.length, count);
  content = Buffer.alloc(2 * 1024 * 1024, 120); chunkSize = 65536;
  await elements['log-reload'].onclick(); await settle();
  for (let n = 0; n < 18; n++) await elements['log-next'].onclick();
  assert.equal(elements['log-content'].textContent.length, 1024 * 1024);
  assert.match(elements['log-status'].textContent, /Начало просмотра удалено/);
  assert.equal(elements['log-prev'].disabled, false);
  await elements['log-prev'].onclick(); await settle();
  assert.match(requests.at(-1), /offset=131072$/);
  elements['log-offset'].value = '1500000'; elements['log-jump'].onclick(); await settle();
  assert.match(requests.at(-1), /offset=1500000$/);
  elements['log-offset'].value = '-1'; elements['log-jump'].onclick();
  assert.match(elements['log-status'].textContent, /неотрицательное/);
  content = Buffer.from('replacement'); identity = '1:3';
  await elements['log-next'].onclick(); await settle();
  assert.equal(elements['log-content'].textContent, 'replacement');
  const events = [
    {type: 'thread.started', thread_id: 'test'},
    {type: 'item.completed', item: {id: 'a', type: 'agent_message', text: '<script>unsafe()</script> Привет'}},
    {type: 'item.started', item: {id: 'b', type: 'command_execution', command: 'echo hello', status: 'in_progress'}},
    {type: 'item.completed', item: {id: 'b', type: 'command_execution', command: 'echo hello', status: 'completed', exit_code: 0, aggregated_output: 'hello\n'.repeat(30)}},
    {type: 'item.completed', item: {id: 'c', type: 'file_change', changes: [{kind: 'update', path: 'example.py'}]}},
    {type: 'item.completed', item: {id: 'd', type: 'command_execution', command: 'false', exit_code: 1, status: 'failed'}},
    {type: 'future.event', payload: '<img onerror="unsafe()">'},
    {type: 'turn.completed', usage: {input_tokens: 12, output_tokens: 3}}
  ];
  content = Buffer.from(events.map(event => JSON.stringify(event)).join('\n') + '\n');
  identity = '2:1'; elements['log-reload'].onclick(); await settle();
  const timeline = elements['log-timeline'];
  const allText = element => [element.textContent, ...element.children.map(allText)].join('\n');
  assert.equal(timeline.children.length, 7, 'start and completion share one card');
  assert.match(allText(timeline.children[1]), /<script>unsafe/);
  assert.match(allText(timeline.children[2]), /код 0/);
  assert.match(allText(timeline.children[2]), /30|31/);
  assert.match(allText(timeline.children[3]), /example.py/);
  assert.equal(timeline.children[4].className, 'log-card error');
  assert.match(allText(timeline.children[5]), /future.event/);
  assert.match(allText(timeline.children[6]), /Токены: вход 12/);
  const expanded = timeline.children[2].querySelectorAll('details')[0]; expanded.open = true;
  content = Buffer.concat([content, Buffer.from('{"type":"item.completed","item":{"id":"e","type":"agent_message","text":"')]);
  await elements['log-next'].onclick();
  assert.equal(timeline.children[2].querySelectorAll('details')[0].open, true);
  assert.match(allText(timeline.children.at(-1)), /ещё дописывается/);
  content = Buffer.concat([content, Buffer.from('Готово"}}\n')]);
  await elements['log-next'].onclick();
  assert.match(allText(timeline.children.at(-1)), /Готово/);
  elements['log-view'].value = 'raw'; elements['log-view'].onchange();
  assert.equal(elements['log-content'].hidden, false); assert.equal(timeline.hidden, true);
  assert.equal(elements['log-content'].textContent, content.toString());
  elements['log-view'].value = 'formatted'; elements['log-view'].onchange();
  assert.equal(elements['log-content'].hidden, true); assert.equal(timeline.hidden, false);
  status = 404; elements['log-file'].value = 'result.json'; elements['log-file'].onchange(); await settle();
  assert.match(elements['log-status'].textContent, /не сохранён/);
  assert.equal(elements['log-content'].textContent, '');
  status = 403; await elements['log-next'].onclick();
  assert.match(elements['log-status'].textContent, /Kerberos/);
  assert.doesNotMatch(fs.readFileSync(__dirname + '/board-static/agent-logs.js', 'utf8'), /innerHTML/);
  console.log('Full logs: formatted cards, grouped items, expanded output, raw toggle, safe text, UTF-8, partial JSONL, live append, bounded memory, navigation, replacement and errors passed');
})().catch(error => {console.error(error); process.exitCode = 1;});
