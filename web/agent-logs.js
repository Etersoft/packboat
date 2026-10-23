/* Byte cursors preserve every byte, including split UTF-8 and incomplete JSONL. */
(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const job = new URLSearchParams(location.search).get('job') || '';
  $('log-job').textContent = job;
  let offset = 0, identity = '', busy = false, generation = 0, shownFrom = 0;
  let decoder = new TextDecoder(), parts = [], bytes = 0;
  const base = () => '/api/agent-log?job=' + encodeURIComponent(job) + '&file=' + encodeURIComponent($('log-file').value);
  const node = (tag, text, className) => {
    const element = document.createElement(tag);
    if (text !== undefined) element.textContent = text;
    if (className) element.className = className;
    return element;
  };
  const printable = value => typeof value === 'string' ? value : JSON.stringify(value, null, 2);
  function details(title, text, key) {
    const element = node('details');
    element.dataset.key = key;
    element.append(node('summary', title), node('pre', text));
    return element;
  }
  function body(card, text, key, code = false) {
    if (!text) return;
    const lines = text.split('\n');
    if (lines.length > 18 || text.length > 2400) {
      card.append(node(code ? 'pre' : 'div', lines.slice(0, 8).join('\n').slice(0, 1000) + '\n…', 'preview'));
      card.append(details('Показать полностью · ' + lines.length + ' строк', text, key));
    } else card.append(node(code ? 'pre' : 'div', text, code ? 'output' : 'message'));
  }
  function render() {
    const text = parts.map(part => part.value).join('');
    $('log-content').textContent = text;
    const formatted = $('log-view').value !== 'raw';
    $('log-content').hidden = formatted;
    $('log-timeline').hidden = !formatted;
    if (!formatted) return;
    const timeline = $('log-timeline');
    const opened = new Set(Array.from(timeline.querySelectorAll('details[open]')).map(el => el.dataset.key));
    const cards = [];
    const items = new Map();
    if ($('log-file').value === 'events.jsonl') {
      const lines = text.split('\n');
      let position = shownFrom;
      lines.forEach((line, index) => {
        const key = String(position);
        position += new TextEncoder().encode(line + '\n').length;
        if (!line.trim()) return;
        let event;
        try { event = JSON.parse(line); } catch (_) {
          cards.push({key, title: index === lines.length - 1 ? 'Строка ещё дописывается' : 'Текст / фрагмент записи', text: line, kind: 'system'});
          return;
        }
        if (!event || typeof event !== 'object' || Array.isArray(event)) {
          cards.push({key, title: 'Запись', text: printable(event), kind: 'system'});
          return;
        }
        const item = event.item;
        if (item && typeof item === 'object' && !Array.isArray(item)) {
          const id = item.id;
          let entry = id && items.get(id);
          if (!entry) {
            entry = {key, item: {}, events: []};
            cards.push(entry);
            if (id) items.set(id, entry);
          }
          Object.assign(entry.item, item);
          entry.events.push(event);
          entry.eventType = event.type;
        } else {
          const titles = {'thread.started': 'Сессия начата', 'turn.started': 'Агент приступил к работе',
            'turn.completed': 'Работа завершена', 'turn.failed': 'Ошибка выполнения', 'error': 'Ошибка'};
          const usage = event.usage;
          cards.push({key, title: titles[event.type] || event.type || 'Событие',
            kind: event.type === 'error' || event.type === 'turn.failed' ? 'error' : 'system',
            text: event.message || (event.error && printable(event.error)) || (usage ?
              'Токены: вход ' + (usage.input_tokens ?? '—') + ' · из кэша ' + (usage.cached_input_tokens ?? '—') +
              ' · выход ' + (usage.output_tokens ?? '—') : ''), events: [event]});
        }
      });
    } else {
      let value = text;
      try { value = JSON.stringify(JSON.parse(text), null, 2); } catch (_) { /* Plain text or a partial file. */ }
      cards.push({key: 'file', title: $('log-file').value, text: value, kind: 'file'});
    }
    timeline.replaceChildren();
    cards.forEach((entry, index) => {
      const item = entry.item;
      let kind = entry.kind, title = entry.title;
      if (item) {
        const labels = {agent_message: 'Сообщение агента', reasoning: 'Рассуждение', command_execution: 'Команда',
          file_change: 'Изменение файлов', mcp_tool_call: 'Вызов инструмента', web_search: 'Поиск', todo_list: 'План'};
        kind = item.type === 'agent_message' ? 'message' : item.type === 'command_execution' ? 'command' : 'tool';
        title = labels[item.type] || item.type || 'Событие агента';
        if (item.status === 'failed' || (typeof item.exit_code === 'number' && item.exit_code !== 0)) kind = 'error';
      }
      const card = node('article', undefined, 'log-card ' + kind);
      const header = node('header');
      header.append(node('span', String(index + 1).padStart(2, '0'), 'number'), node('h2', title));
      if (item) {
        const states = {in_progress: 'Выполняется', completed: 'Готово', failed: 'Ошибка'};
        const state = states[item.status] || (entry.eventType === 'item.completed' ? 'Готово' : 'Выполняется');
        header.append(node('span', state + (typeof item.exit_code === 'number' ? ' · код ' + item.exit_code : ''), 'badge'));
      }
      card.append(header);
      if (item) {
        if (item.command) card.append(node('pre', item.command, 'command-line'));
        if (item.text) body(card, printable(item.text), entry.key + ':text');
        if (item.aggregated_output) body(card, printable(item.aggregated_output), entry.key + ':output', true);
        if (Array.isArray(item.changes)) {
          const list = node('ul', undefined, 'changes');
          for (const change of item.changes) list.append(node('li', (change.kind || 'изменение') + ' · ' + (change.path || '')));
          card.append(list);
        }
        if (item.tool || item.server) card.append(node('p', [item.server, item.tool].filter(Boolean).join(' · ')));
        for (const field of ['arguments', 'result', 'error', 'query', 'items']) {
          if (item[field] !== undefined) body(card, printable(item[field]), entry.key + ':' + field, true);
        }
      } else body(card, printable(entry.text), entry.key + ':text', kind !== 'system');
      if (entry.events) card.append(details('Исходные события · ' + entry.events.length,
        entry.events.map(event => JSON.stringify(event, null, 2)).join('\n'), entry.key + ':raw'));
      timeline.append(card);
    });
    if (!cards.length) timeline.append(node('p', 'Ожидание записей…', 'empty'));
    for (const element of timeline.querySelectorAll('details')) element.open = opened.has(element.dataset.key);
  }
  function reset(start = 0) {
    generation++; offset = start; identity = ''; shownFrom = start;
    decoder = new TextDecoder(); parts = []; bytes = 0;
    $('log-content').textContent = '';
    $('log-timeline').replaceChildren();
    $('log-download').href = base() + '&download=1';
  }
  async function load() {
    if (busy) return;
    busy = true;
    const current = generation;
    try {
      const response = await fetch(base() + '&offset=' + offset, {credentials: 'include', signal: AbortSignal.timeout(10000)});
      if (current !== generation) return;
      if (!response.ok) throw new Error(response.status === 401 || response.status === 403
        ? 'Для полных логов нужен разрешённый вход Kerberos. Откройте доску по полному имени сервера и войдите.'
        : 'Файл недоступен: ещё не создан, не сохранён или чтение запрещено. У сессионных агентов полных логов нет.');
      const data = await response.json();
      if (current !== generation) return;
      if ((identity && identity !== data.identity) || data.offset !== offset) {
        reset(); $('log-status').textContent = 'Файл заменён или сокращён. Чтение начнётся заново.';
        return;
      }
      identity = data.identity;
      const raw = Uint8Array.from(atob(data.data_base64), c => c.charCodeAt(0));
      const value = decoder.decode(raw, {stream: true});
      if (raw.length) { parts.push({value, size: raw.length}); bytes += raw.length; }
      while (bytes > 1024 * 1024 && parts.length > 1) { const old = parts.shift(); bytes -= old.size; shownFrom += old.size; }
      offset = data.next_offset;
      if (raw.length || !parts.length) render();
      $('log-status').textContent = 'Прочитано байтов: ' + offset + ' / ' + data.size +
        (shownFrom ? '. Начало просмотра удалено из памяти: ' + shownFrom + ' байтов; полный файл доступен для скачивания.' : '') +
        (data.has_more ? ' · Есть продолжение.' : ' · Достигнут текущий конец файла.');
      $('log-next').disabled = !data.has_more;
      $('log-prev').disabled = shownFrom === 0;
    } catch (error) {
      if (current === generation) $('log-status').textContent = error.message || 'Ошибка чтения лога';
    } finally {
      busy = false;
      if (current !== generation) load();
    }
  }
  $('log-view').onchange = render;
  $('log-file').onchange = () => { reset(); load(); };
  $('log-reload').onclick = () => { reset(); load(); };
  $('log-next').onclick = load;
  $('log-prev').onclick = () => { reset(Math.max(0, shownFrom - 65536)); load(); };
  $('log-jump').onclick = () => {
    const start = Number($('log-offset').value);
    if (!Number.isSafeInteger(start) || start < 0) {
      $('log-status').textContent = 'Укажите целое неотрицательное смещение в байтах.';
      return;
    }
    reset(start); load();
  };
  setInterval(() => { if ($('log-live').checked && !document.hidden) load(); }, 3000);
  reset(); load();
})();
