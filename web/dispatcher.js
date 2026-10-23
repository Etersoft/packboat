/* Read-only dispatcher telemetry. All server values enter the DOM as text. */
(() => {
'use strict';
const root = document.getElementById('dispatcher');
if (!root) return;
const style = document.createElement('style');
style.textContent = `
#dispatcher{border:1px solid var(--line);border-radius:10px;padding:12px;margin:0 0 14px;background:var(--panel,var(--bg));font-size:13px}
#dispatcher h2{font-size:16px;margin:0}#dispatcher .dispatch-head{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
#dispatcher .dispatch-status{border:1px solid var(--line);border-radius:12px;padding:2px 9px}
#dispatcher[data-status=running] .dispatch-status{color:var(--ok)}
#dispatcher[data-status=stale] .dispatch-status,#dispatcher[data-status=error] .dispatch-status{color:var(--bad)}
#dispatcher details{margin-top:8px}#dispatcher summary{cursor:pointer}#dispatcher .dispatch-scroll{overflow:auto;max-height:260px}
#dispatcher table{width:100%;margin:6px 0;font-size:12px}#dispatcher td,#dispatcher th{padding:4px 7px;overflow-wrap:anywhere}
#dispatcher td:nth-child(4),#dispatcher th:nth-child(4){display:table-cell}
#dispatcher .dispatch-numeric{white-space:nowrap;font-variant-numeric:tabular-nums;text-align:right}
#dispatcher .dispatch-note{margin-top:6px;color:var(--mute);font-size:12px}
#dispatcher .dispatch-events{padding-left:22px;margin:6px 0;max-height:170px;overflow:auto}
@keyframes dispatch-change{from{background:var(--l2,#ede8cc)}to{background:transparent}}
#dispatcher .dispatch-changed{animation:dispatch-change 1.8s ease-out}
@media(prefers-reduced-motion:reduce){#dispatcher .dispatch-changed{animation:none}}`;
document.head.append(style);
function node(tag, parent, value, cls) {
  const item = document.createElement(tag);
  if (value !== undefined) item.textContent = value;
  if (cls) item.className = cls;
  parent.append(item);
  return item;
}
const head = node('div', root, undefined, 'dispatch-head');
node('h2', head, 'Диспетчер агентов');
const status = node('span', head, 'Загрузка…', 'dispatch-status');
const queue = node('span', head, '', 'mute');
const active = node('div', root, '', 'dispatch-note');
const heartbeat = node('div', root, '', 'dispatch-note');
const total = node('div', root, '', 'dispatch-note');
function table(title, first) {
  const details = node('details', root);
  node('summary', details, title);
  const scroll = node('div', details, undefined, 'dispatch-scroll');
  const grid = node('table', scroll);
  const row = node('tr', node('thead', grid));
  for (const label of [first, 'Состояние / учёт', 'Вход', 'Из них кэш', 'Выход']) node('th', row, label);
  return node('tbody', grid);
}
const jobs = table('Токены по последним 30 заданиям', 'Задание · пакеты');
const packages = table('Итого по пакетам и общим группам', 'Пакеты');
node('div', root, 'Кэш входит во входные токены. Общие группы учитываются один раз, без распределения по пакетам. Нет измерений — неизвестно.', 'dispatch-note');
const log = node('details', root);
node('summary', log, 'Последняя активность');
const events = node('ol', log, undefined, 'dispatch-events');
const format = value => Number.isFinite(value) && value >= 0 ? value.toLocaleString('ru-RU') : 'неизвестно';
const usage = value => [format(value?.input_tokens), format(value?.cached_input_tokens), format(value?.output_tokens)];
const states = {running:'Работает',waiting:'Ожидает',stopped:'Остановлен',stale:'Нет свежего сигнала',error:'Ошибка'};
function update(item, text) {
  if (item.textContent === text) return;
  const hadText = Boolean(item.textContent);
  item.textContent = text;
  if (hadText) {
    item.classList.remove('dispatch-changed');
    void item.offsetWidth;
    item.classList.add('dispatch-changed');
  }
}
function rows(parent, data, cells) {
  const previous = new Map(Array.from(parent.children, row => [row.dataset.key, row]));
  data.slice(0, 100).forEach((record, index) => {
    const key = String(record.id ?? JSON.stringify(record.packages) ?? index);
    let row = previous.get(key);
    if (!row) { row = node('tr', parent); row.dataset.key = key; }
    previous.delete(key);
    const values = cells(record);
    values.forEach((value, i) => {
      const cell = row.children[i] || node('td', row, '', i > 1 ? 'dispatch-numeric' : '');
      update(cell, String(value));
    });
    const position = parent.children[index];
    if (position !== row) parent.insertBefore(row, position || null);
  });
  for (const row of previous.values()) row.remove();
  if (!data.length) {
    const row = node('tr', parent);
    node('td', row, 'Пока нет записей', 'mute').colSpan = 5;
  }
}
function render(data) {
  const state = data.status === 'running' && !data.active_job ? 'waiting' : data.status;
  root.dataset.status = states[state] ? state : 'error';
  update(status, states[state] || 'Состояние неизвестно');
  update(queue, 'В очереди: ' + format(data.queued_cli_count));
  update(active, data.active_job ? 'Сейчас: ' + data.active_job : 'Активного задания нет');
  update(heartbeat, data.heartbeat ? 'Последний сигнал: ' + data.heartbeat + (data.pid ? ' · PID ' + data.pid : '') : 'Сервис ещё не сообщил о запуске');
  const values = usage(data.usage);
  const coverage = data.coverage || {};
  update(total, `Учтено: вход ${values[0]} · кэш ${values[1]} · выход ${values[2]} · заданий без измерений: ${format(coverage.missing_jobs)}`);
  rows(jobs, data.jobs || [], job => [job.id + ' · ' + (job.packages || []).join(', '), job.status || 'неизвестно', ...usage(job.usage)]);
  rows(packages, data.packages || [], group => [(group.packages || []).join(', ') || 'Без пакета', (group.attribution === 'shared' ? 'Общие расходы группы · ' : '') + `измерено ${format(group.measured_jobs)}/${format(group.job_count)}` + (group.missing_jobs ? ' · сумма неполная' : ''), ...usage(group.usage)]);
  const lines = (data.events || []).slice(-30).map(event => [event.time, event.event, event.job_id, event.status, event.exit_code === undefined ? '' : 'код ' + event.exit_code].filter(value => value !== undefined && value !== null && value !== '').join(' · '));
  if (!lines.length) lines.push('Событий пока нет');
  lines.forEach((line, index) => update(events.children[index] || node('li', events), line));
  while (events.children.length > lines.length) events.lastElementChild.remove();
}
async function poll() {
  if (!document.hidden) {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 8000);
    try {
      const response = await fetch('/api/dispatcher', {signal:controller.signal, credentials:'same-origin', cache:'no-store'});
      if (!response.ok) throw new Error('unavailable');
      render(await response.json());
    } catch (_) {
      root.dataset.status = 'error';
      update(status, 'Связь недоступна');
      update(heartbeat, 'Не удалось обновить данные; показаны последние полученные значения');
    } finally { clearTimeout(timeout); }
  }
  setTimeout(poll, 5000);
}
poll();
})();
