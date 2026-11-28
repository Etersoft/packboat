"""Compact live actions and cumulative card usage; never expose raw worker output."""
import datetime as dt
import json
import os
from pathlib import Path
import re
import threading
import time

import board_ledger
from board_agent_logs import open_log
from board_dispatcher_service import journal_json, journal_usage, KEYS

_LOCK = threading.Lock()
_CACHE = {}
_ACTIONS = (
    (r'hasher-build|rpmbsh|\bhsh\b', 'Сборка в hasher'),
    (r'package-docker-test|docker.*(?:run|exec)|smoke-tests|gui-tests|service-tests|tests/(?:smoke|gui|service)/',
     'Проверка пакета'),
    (r'review-task|patch-audit|changelog-lint', 'Ревью пакета'),
    (r'rpmbb|cargo.*build|npm.*build|make\b|ninja\b', 'Сборка'),
    (r'rpmgs|cargo.*(?:fetch|vendor)|npm.*(?:install|ci)', 'Подготовка исходников'),
    (r'rpmbs|gpush', 'Отправка на сборку'),
    (r'altrepo|package-past|repology|distro_sources', 'Проверка пакета и зависимостей'),
    (r'git.*(?:commit|add|amend)|gamend|gammit|apply_patch', 'Изменение пакета'),
    (r'git\b|rg\b|sed\b|cat\b|read_file', 'Изучение файлов'),
)



def job_tasks(queue, path):
    """girar tasks a job reports (#NNNNNN in its result): the card counts the work of its own task."""
    result = journal_json(queue, path / 'result.json', {})
    text = json.dumps(result, ensure_ascii=False) if isinstance(result, dict) else ''
    return sorted({int(n) for n in re.findall(r'#(\d{6})\b', text)})


def job_event(name):
    """The board event a job serves (exec, diagnose and resume jobs of one event share it)."""
    m = re.match(r'event-(?:exec|diagnose|resume)-([0-9a-f]{24})', name)
    return m[1] if m else name

def stamp(value):
    return dt.datetime.fromtimestamp(value, dt.timezone.utc).isoformat()


def event_action(event, index, detailed=False):
    """Allowlisted labels only: no arguments, message bodies, output or reasoning."""
    kind = event.get('type')
    item = event.get('item')
    if kind not in ('item.started', 'item.updated', 'item.completed') or not isinstance(item, dict):
        return None
    item_type = item.get('type')
    if not isinstance(item_type, str):
        return None
    if item_type == 'reasoning':
        return None
    labels = {'command_execution': 'Команда', 'mcp_tool_call': 'Вызов инструмента',
              'file_change': 'Изменение файлов', 'web_search': 'Поиск информации',
              'agent_message': 'Сообщение исполнителя', 'todo_list': 'Обновление плана'}
    label = labels.get(item_type)
    if not label:
        return None
    command = item.get('command') if item_type == 'command_execution' else ''
    command = command if isinstance(command, str) else ''
    for pattern, title in _ACTIONS:
        if command and re.search(pattern, command):
            label = title
            break
    status = item.get('status')
    failed = status == 'failed' or (type(item.get('exit_code')) is int and item['exit_code'] != 0)
    status = 'failed' if failed else 'completed' if kind == 'item.completed' else 'running'
    result = {'id': str(item.get('id') or index)[:96], 'label': label, 'status': status,
              'exit_code': item.get('exit_code') if type(item.get('exit_code')) is int else None}
    if detailed:
        text = command or (item.get('text') if item_type == 'agent_message' else '')
        if isinstance(text, str):
            result['detail'] = ''.join(c for c in text[:1200] if ord(c) >= 32 or c in '\n\t')
    return result


def activity(queue, ident, detailed=False):
    try:
        with open_log(queue, ident, 'events.jsonl') as (fd, info):
            offset = max(0, info.st_size - 512 * 1024)
            data = os.pread(fd, 512 * 1024, offset)
        if offset:
            data = data.partition(b'\n')[2]
        actions = {}
        for index, line in enumerate(data.splitlines(keepends=True)):
            if not line.endswith(b'\n'):
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            action = event_action(event, index, detailed)
            if action:
                actions.pop(action['id'], None)
                actions[action['id']] = action
        entries = list(actions.values())[-30:]
        current = next((a for a in reversed(entries) if a['status'] == 'running'), None)
        last = entries[-1] if entries else None
        label = current['label'] if current else ('Между действиями' if last else 'Исполнитель запущен')
        return {'stage': label, 'last_action': last, 'actions': entries,
                'updated_at': stamp(info.st_mtime), 'truncated': bool(offset)}
    except (OSError, ValueError):
        return {'stage': 'Подготовка запуска', 'last_action': None, 'actions': [], 'updated_at': None}


def snapshot(directory):
    """Cache historical usage by file version; active activity is a bounded tail read."""
    queue = Path(directory).resolve()
    with _LOCK:
        cached = _CACHE.setdefault(str(queue), {'at': 0, 'records': {}, 'jobs': []})
        if time.monotonic() - cached['at'] >= 10:
            root = queue / 'evidence/cli-jobs'
            jobs = []
            seen = set()
            if root.resolve().is_relative_to(queue):
                for path in root.iterdir() if root.is_dir() else []:
                    if path.is_symlink() or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,95}', path.name):
                        continue
                    metadata = journal_json(queue, path / 'job.json', {})
                    state = journal_json(queue, path / 'state.json', {})
                    if not isinstance(metadata, dict) or not isinstance(state, dict) or not metadata:
                        continue
                    if metadata.get('id') != path.name or state.get('id', path.name) != path.name:
                        continue
                    names = metadata.get('packages', [])
                    names = sorted({p for p in names if isinstance(p, str) and p}) if isinstance(names, list) else []
                    if not names:
                        continue
                    signature = []
                    for name in ('state.json', 'events.jsonl', 'worker.json'):
                        try:
                            s = (path / name).stat()
                            signature.append((s.st_ino, s.st_size, s.st_mtime_ns))
                        except OSError:
                            signature.append(None)
                    previous = cached['records'].get(path.name)
                    if not previous or previous[0] != signature:
                        usage, source = journal_usage(queue, path, state)
                        worker = journal_json(queue, path / 'worker.json', {})
                        cli = bool(worker.get('pid')) and not (metadata.get('contract') or {}).get('runtime_preflight')
                        record = {'id': path.name, 'packages': names, 'usage': usage,
                                  'cli_calls': int(cli), 'started': worker.get('started') or state.get('started'),
                                  'usage_source': source, 'status': state.get('status', 'unknown'),
                                  'tasks': job_tasks(queue, path), 'event': job_event(path.name)}
                        cached['records'][path.name] = (signature, record)
                    jobs.append(cached['records'][path.name][1])
                    seen.add(path.name)
            # Session work has no measured token receipt; keep it in coverage, never invent zero.
            legacy = board_ledger.agent_rows(queue)
            for row in legacy:
                if (not isinstance(row, dict) or not isinstance(row.get('id'), str)
                        or row['id'] in seen):
                    continue
                names = row.get('packages')
                names = [p for p in names if isinstance(p, str) and p] if isinstance(names, list) else []
                if names:
                    seen.add(row['id'])
                    jobs.append({'id': row.get('id'), 'packages': names, 'usage': dict.fromkeys(KEYS),
                                 'usage_source': 'unknown', 'status': 'done' if row.get('done') else 'running'})
            cached.update(at=time.monotonic(), jobs=jobs)
        jobs = list(cached['jobs'])
    active = board_ledger.agent_rows(queue)
    live = {r['id']: activity(queue, r['id']) for r in active
            if isinstance(r, dict) and isinstance(r.get('id'), str) and not r.get('done')
            and r.get('executor') == 'codex-cli'}
    return {'jobs': jobs, 'live': live, 'updated_at': stamp(time.time())}
