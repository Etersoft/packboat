/* Safe, paginated agent history. Server only returns compact public records. */
(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const rows = $('journal-rows');
  if (!rows) return;
  let offset = 0, busy = false;
  const limit = 50;
  const unknown = 'неизвестно';
  const text = value => value === null || value === undefined || value === '' ? unknown : String(value);
  const node = (tag, value) => { const el = document.createElement(tag); if (value !== undefined) el.textContent = value; return el; };
  const tokens = value => Number.isFinite(value) && value >= 0 ? value.toLocaleString('ru-RU') : unknown;
  function render(data) {
    const opened = new Set(Array.from(rows.querySelectorAll('details[open]')).map(el => el.dataset.job));
    rows.replaceChildren();
    for (const job of data.jobs || []) {
      const row = node('tr');
      row.append(node('td', [job.agent, job.model].filter(Boolean).join(' · ') || unknown));
      const task = node('td'); task.className = 'task';
      task.append(node('div', job.task_preview || 'Задание не записано'), node('small', text(job.id)));
      if ((job.events || []).length) {
        const details = node('details'); details.dataset.job = job.executor + ':' + job.id;
        details.open = opened.has(details.dataset.job);
        details.append(node('summary', 'События · ' + job.events.length + (job.events_total > job.events.length ? ' из ' + job.events_total : '')));
        details.append(node('p', 'Сохранённые события и отметки состояния; старые события могли быть удалены при ротации журнала.'));
        const list = node('ol');
        for (const event of job.events) list.append(node('li', [event.time, event.event, event.status,
          event.exit_code === null || event.exit_code === undefined ? '' : 'код ' + event.exit_code].filter(v => v !== null && v !== undefined && v !== '').join(' · ')));
        details.append(list); task.append(details);
      }
      if (job.executor === 'codex-cli') {
        const logs = node('a', 'Полные логи');
        logs.href = '/agent-logs?job=' + encodeURIComponent(job.id);
        task.append(logs);
      } else {
        task.append(node('p', 'Полные логи недоступны: вывод сессионного агента не сохранялся.'));
      }
      row.append(task);
      row.append(node('td', (job.packages || []).join(', ') + (job.package_count > (job.packages || []).length ? ' … (' + job.package_count + ')' : '') + (job.attribution === 'shared' ? ' · общий расход' : '')));
      row.append(node('td', text(job.status)));
      const times = node('td');
      for (const value of [text(job.started), text(job.finished), Number.isFinite(job.duration_seconds) ? Math.round(job.duration_seconds) + ' с' : unknown]) times.append(node('div', value));
      row.append(times);
      const usage = job.usage || {};
      row.append(node('td', [usage.input_tokens, usage.cached_input_tokens, usage.output_tokens].map(tokens).join(' / ')));
      rows.append(row);
    }
    if (!rows.children.length) { const row = node('tr'), cell = node('td', 'Записей нет'); cell.colSpan = 6; row.append(cell); rows.append(row); }
    $('journal-page').textContent = data.total ? (offset + 1) + '–' + Math.min(offset + limit, data.total) + ' из ' + data.total : '0 записей';
    $('journal-prev').disabled = offset === 0;
    $('journal-next').disabled = !data.has_more;
  }
  async function load(next = offset) {
    if (busy) return;
    busy = true;
    try {
      const response = await fetch('/api/agent-journal?offset=' + next + '&limit=' + limit, {signal: AbortSignal.timeout(10000)});
      if (!response.ok) throw new Error();
      const data = await response.json(); offset = next; render(data);
      $('journal-status').textContent = 'Обновлено ' + new Date().toLocaleTimeString('ru-RU');
    } catch (_) { $('journal-status').textContent = 'Журнал недоступен. Повторите обновление.'; }
    finally { busy = false; }
  }
  $('journal-prev').onclick = () => load(Math.max(0, offset - limit));
  $('journal-next').onclick = () => load(offset + limit);
  $('refresh').onclick = () => load();
  load();
  setInterval(() => { if (!document.hidden) load(); }, 15000);
})();
