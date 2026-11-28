"""Automatic girar writes of the board as jobs without a model (lav, 2026-11-28).

The buttons stay synchronous in the service (a press is the user's decision; the approved commit is the user's
policy). What the service did on its own, without a press, is a job now: the chain Sisyphus -> branch (gita deps +
run of a tested branch task, girar-deps), the removal of test rebuild tasks after their main commit
(rdeps-cleanup) and of the member tasks of a committed group (group-cleanup). A poller records a request line:

  {"at", "kind": "external-action", "task", "action", "request": ID, "trigger": "auto", "user": null,
   "title", "packages": [], "params": {...}}

The event executor (board_event_execution.make_contract -> contract() here) turns it into one dispatcher job of
the kind "command": the dispatcher runs

  board-external-action.py run --queue QUEUE ID      the action, at most once (exit 0 ok, 1 failed, 3 refused)

itself, without codex or claude (board-dispatcher.py supervise), outside the AGENT_CONCURRENCY places
(EXTERNAL_ACTION_CONCURRENCY). The executor writes QUEUE/evidence/external-actions/ID.json (the marker:
started, finished, rc, output tail), ID.log and the result line (branch-chain, rdeps-cleanup, group-cleanup);
an interrupted attempt is ambiguous and never repeated. `status ID` shows the state.
"""
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

BIN = Path(__file__).resolve().parent
ROOT = BIN.parent
KIND = 'external-action'
EXECUTOR = BIN / 'board-external-action.py'
OPEN_STATES = ('open', 'running', 'waiting-human', 'repair')  # the ledger event still owns the request
NAME = re.compile(r'[\w.+-]+')


class Action:
    def __init__(self, authorized, title, trigger, timeout, result):
        self.authorized, self.title, self.trigger, self.timeout, self.result = authorized, title, trigger, timeout, result


# action -> authorized action of its job (board-dispatcher.py checks it), Russian title, who may create it (auto: only a
# poller of the board; a button press runs in the service itself), timeout in seconds, kind of the result line
ACTIONS = {
    'girar-deps': Action('girar-deps', 'Задача ветки ждёт задачу Сизифа', 'auto', 1800, 'branch-chain'),
    'rdeps-cleanup': Action('task-remove', 'Удаление тестовых пересборок', 'auto', 3600, 'rdeps-cleanup'),
    'group-cleanup': Action('task-remove', 'Уборка задач группы', 'auto', 3600, 'group-cleanup'),
}
AUTHORIZED = frozenset(a.authorized for a in ACTIONS.values())
# result kinds: board-events.py DONE_BY_BOARD has them
RESULT_KINDS = frozenset(a.result for a in ACTIONS.values())


def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def directory(queue):
    return Path(queue) / 'evidence/external-actions'


def marker_path(queue, ident):
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,120}', str(ident)):
        raise ValueError(f'bad request id {ident!r}')
    return directory(queue) / f'{ident}.json'


def marker(queue, ident):
    try:
        return json.loads(marker_path(queue, ident).read_text())
    except (OSError, ValueError):
        return {}


def job_id(record):
    """The exec job the event executor gives this request line (event-exec- + sha256 of the line)."""
    line = json.dumps(record, ensure_ascii=False)
    return 'event-exec-' + hashlib.sha256(line.encode('utf-8')).hexdigest()[:40]


def request(action, task=None, user=None, trigger='auto', packages=(), **params):
    """The fields of a new request line (the board's event() adds at/kind/task). Refuses what the action forbids."""
    spec = ACTIONS.get(action)
    if not spec:
        raise ValueError(f'unknown external action {action}')
    if trigger != spec.trigger:
        raise ValueError(f'{action}: only by {spec.trigger}')
    stamp = datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')
    ident = f"{action}-{task or 'x'}-{stamp}-{secrets.token_hex(3)}"
    return {'action': action, 'request': ident, 'trigger': trigger, 'user': user, 'title': spec.title,
            'packages': [p for p in packages if NAME.fullmatch(str(p))], 'params': params}


_CACHE = {}
_OVERVIEW = {}
OVERVIEW_SECONDS = 5  # tests set 0


def requests(queue):
    """{request id: (line number, record)} of the request lines in the journal (cached by size and mtime)."""
    path = Path(queue) / 'review-events.jsonl'
    try:
        stat = path.stat()
    except OSError:
        return {}
    key = (str(path), stat.st_size, stat.st_mtime_ns)
    if _CACHE.get('key') == key:
        return _CACHE['value']
    found = {}
    with path.open() as stream:
        for number, raw in enumerate(stream, 1):
            if f'"{KIND}"' not in raw:
                continue
            try:
                record = json.loads(raw)
            except ValueError:
                continue
            if isinstance(record, dict) and record.get('kind') == KIND and record.get('request'):
                found[record['request']] = (number, record)
    _CACHE.update(key=key, value=found)
    return found


def ledger_states(queue):
    """{request id: state of its ledger event}; {} when the ledger cannot be read."""
    try:
        import board_ledger
        with board_ledger.snapshot(Path(queue)) as view:
            return {(r.get('event') or {}).get('request'): r['state'] for r in view.events()
                    if (r.get('event') or {}).get('kind') == KIND}
    except Exception:  # noqa: BLE001 - a missing or locked ledger: the requests count as waiting
        return {}


def overview(queue, hours=24):
    """Requests still waiting or running, and those finished within HOURS, newest first, for the board:
    [{request, action, title, task, user, trigger, at, job, state, rc, output, params, packages}].
    state: queued (no job yet or waiting in the queue), running, finished, refused, abandoned (the event was
    closed without a result)."""
    journal = requests(queue)  # first: it refreshes the cache key of the journal
    key = (str(queue), hours, _CACHE.get('key'))
    memo = _OVERVIEW.get(key)
    if memo and time.time() - memo[0] < OVERVIEW_SECONDS:  # commit_blockers asks for every card of a page
        return memo[1]
    states = ledger_states(queue)
    since = time.time() - hours * 3600
    oldest = datetime.fromtimestamp(time.time() - max(hours * 3600, 7 * 86400), timezone.utc).isoformat(timespec='seconds')
    result = []
    for ident, (_, record) in journal.items():
        if (record.get('at') or '') < oldest:
            continue  # a week old: finished or abandoned long ago
        mark = marker(queue, ident)
        ledger = states.get(ident)
        if mark.get('finished'):
            state = 'refused' if mark.get('refused') else 'finished'
            try:
                if datetime.fromisoformat(mark['finished']).timestamp() < since:
                    continue
            except ValueError:
                continue
        elif mark.get('started'):
            state = 'running'
        elif ledger is None or ledger in OPEN_STATES:
            state = 'queued'
        else:
            state = 'abandoned'
            try:
                if datetime.fromisoformat(record.get('at') or '').timestamp() < since:
                    continue
            except ValueError:
                continue
        result.append({'request': ident, 'action': record.get('action'), 'title': record.get('title'),
                       'task': record.get('task'), 'user': record.get('user'), 'trigger': record.get('trigger'),
                       'at': record.get('at'), 'job': job_id(record), 'state': state, 'ledger': ledger,
                       'rc': mark.get('rc'), 'output': (mark.get('output') or '')[-600:],
                       'params': record.get('params') or {}, 'packages': record.get('packages') or []})
    result = sorted(result, key=lambda r: r.get('at') or '', reverse=True)
    _OVERVIEW.clear()
    _OVERVIEW[key] = (time.time(), result)
    return result


def pending(queue, action=None, task=None):
    """Requests not finished yet (queued or running), optionally of ACTION and TASK."""
    actions = {action} if isinstance(action, str) else set(action or ())
    return [r for r in overview(queue) if r['state'] in ('queued', 'running')
            and (not actions or r['action'] in actions) and (task is None or r['task'] == task)]


def finished(queue, action=None):
    """Every request of ACTION that finished with rc 0, oldest first ({request, record, marker})."""
    result = []
    for ident, (_, record) in requests(queue).items():
        if action and record.get('action') != action:
            continue
        mark = marker(queue, ident)
        if mark.get('finished') and mark.get('rc') == 0:
            result.append({'request': ident, 'record': record, 'marker': mark})
    return sorted(result, key=lambda r: r['marker']['finished'])


# --- the job -------------------------------------------------------------------------------------------------

def contract(queue, row, api):
    """The dispatcher contract of request ROW (board_event_execution.record()): a command job, no model. The
    dispatcher runs `board-external-action.py run --queue QUEUE ID` itself (external_request), nothing else."""
    event = row['event']
    action = event.get('action')
    spec = ACTIONS.get(action)
    if not spec:
        raise ValueError(f'Unknown external action {action!r}')
    ident = event.get('request')
    marker_path(queue, ident)  # validates the id
    if event.get('trigger') != spec.trigger:
        raise ValueError(f'External action {action} requires trigger {spec.trigger}')
    if marker(queue, ident).get('finished'):
        raise ValueError('External action already executed; no longer actionable')
    command = f'{EXECUTOR} run --queue {queue} {ident}'
    what = f" #{event['task']}" if event.get('task') else ''
    return {'id': row['job_id'], 'description': f'{spec.title}{what} (автоматически, без модели)',
            'cwd': str(ROOT), 'role_file': str(EXECUTOR), 'prompt': f'Command job: {command}',
            'model': 'none', 'reasoning_effort': 'low', 'sandbox': 'workspace-write',
            'allowed_scope': [f'Only {command}, once.'], 'authorized_actions': [spec.authorized],
            'input_artifacts': [], 'external_request': {'request': ident, 'action': action, 'queue': str(queue)},
            'expected_outcome': f'Request {ident} executed once by {EXECUTOR.name}.',
            'packages': list(event.get('packages') or [])}


def command_result(queue, ident, code):
    """The structured outcome of a command job from the executor's exit CODE and marker (result.json)."""
    current = status(queue, ident)
    tail = (current.get('output') or current.get('refused') or '')[-1500:]
    log = str(marker_path(queue, ident).with_suffix('.log'))
    if code == 0:
        state, summary = 'done', f'Выполнено (rc 0): {tail[-600:]}'
    elif code == 1:
        state, summary = 'done', f"Ошибка: rc {current.get('rc')}: {tail[-600:]}"  # final; the poller may try anew
    else:
        state, summary = 'blocked', f"Не выполнено ({current.get('state')}): {tail[-600:]}"
    return {'status': state, 'summary': summary, 'artifacts': [log], 'checks': [f'{EXECUTOR.name} run {ident}: exit {code}'],
            'next_action': '' if state == 'done' else 'Проверить состояние задачи girar вручную; запрос не повторяется.'}


# --- the executor (the worker runs it) -----------------------------------------------------------------------

def alive(pid):
    try:
        return Path(f'/proc/{int(pid)}/cmdline').read_bytes().find(b'board-external-action') >= 0
    except (OSError, ValueError, TypeError):
        return False


def status(queue, ident):
    mark = marker(queue, ident)
    if not mark:
        return {'request': ident, 'state': 'not-started'}
    if mark.get('refused'):
        return {**mark, 'state': 'refused'}
    if mark.get('finished'):
        return {**mark, 'state': 'finished'}
    return {**mark, 'state': 'running' if alive(mark.get('pid')) else 'ambiguous'}


def write_marker(path, value):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=1) + '\n')
    temporary.replace(path)


def append_result(queue, record):
    with open(Path(queue) / 'review-events.jsonl', 'a') as stream:
        stream.write(json.dumps(record, ensure_ascii=False) + '\n')


class Run:
    """One execution: the commands, their output (the log) and the deadline."""

    def __init__(self, log, timeout):
        self.log, self.deadline, self.lines = log, time.time() + timeout, []

    def __call__(self, command, timeout=600, cwd=None):
        left = max(30, int(self.deadline - time.time()))
        self.say('$ ' + ' '.join(map(str, command)))
        try:
            result = subprocess.run([str(c) for c in command], capture_output=True, text=True,
                                    timeout=min(timeout, left), cwd=cwd, stdin=subprocess.DEVNULL)
            output, code = (result.stdout + result.stderr).strip(), result.returncode
        except subprocess.TimeoutExpired as error:
            output, code = f'timeout after {error.timeout} s', 124
        self.say(output)
        return code, output

    def say(self, text):
        if text:
            self.lines.append(text)
            with self.log.open('a') as stream:
                stream.write(text + '\n')

    def output(self):
        return '\n'.join(self.lines)


def act_group_cleanup(queue, record, run):
    from girar_tasks import remove, task_rows
    removable = {'NEW', 'FAILED', 'TESTED', 'EPERM', 'POSTPONED'}  # review-board.py ALLOWED['rm']
    states = {r['task']: r['state'] for r in task_rows(fresh=True)}
    code = 0
    for task in [int(t) for t in record['params']['tasks']]:
        if states.get(task) in removable:
            if not remove(task, timeout=300, log=run.say):
                code = 1
        else:
            run.say(f'#{task}: {states.get(task) or "нет в girar"}, не удаляется')
    return code, {'tasks': record['params']['tasks']}


def act_rdeps_cleanup(queue, record, run):
    mains = [str(int(m)) for m in record['params'].get('mains') or []]
    code, _ = run([sys.executable, BIN / 'rdeps-task.py', 'cleanup', *mains, '--queue', queue], timeout=3600)
    return code, {'mains': mains}


def act_girar_deps(queue, record, run):
    code, _ = run([sys.executable, BIN / 'branch-watch.py', 'chain', '--task', str(record['task'])], timeout=1800)
    return code, {'deps': record['params'].get('deps') or []}


HANDLERS = {'group-cleanup': act_group_cleanup, 'rdeps-cleanup': act_rdeps_cleanup, 'girar-deps': act_girar_deps}


def refuse(queue, ident, reason):
    path = marker_path(queue, ident)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open('x') as stream:
            json.dump({'request': ident, 'refused': reason, 'finished': now(), 'rc': None}, stream, ensure_ascii=False)
    except FileExistsError:
        pass
    print(f'refused: {reason}')
    return 3


def execute(queue, ident):
    """Run request IDENT once. 0: done, 1: the action failed, 3: refused (invalid, already started/finished)."""
    queue = Path(queue)
    path = marker_path(queue, ident)
    found = requests(queue).get(ident)
    current = status(queue, ident)
    if current['state'] != 'not-started':
        print(f"request {ident}: {current['state']}"
              + (f", rc {current.get('rc')}" if current['state'] == 'finished' else '')
              + ' — not run again' + ('; poll status' if current['state'] == 'running' else ''))
        return 3
    if not found:
        return refuse(queue, ident, 'no such request in review-events.jsonl')
    _, record = found
    spec = ACTIONS.get(record.get('action'))
    if not spec or record.get('trigger') != spec.trigger:
        return refuse(queue, ident, f"action {record.get('action')!r} with trigger {record.get('trigger')!r} is not allowed")
    path.parent.mkdir(parents=True, exist_ok=True)
    log = path.with_suffix('.log')
    start = {'request': ident, 'action': record['action'], 'task': record.get('task'), 'started': now(),
             'pid': os.getpid(), 'log': str(log)}
    try:
        with path.open('x') as stream:  # exactly once: a second run finds the marker
            json.dump(start, stream, ensure_ascii=False)
    except FileExistsError:
        print(f'request {ident}: started by another run — not run again; poll status')
        return 3
    run = Run(log, spec.timeout)
    try:
        code, data = HANDLERS[record['action']](queue, record, run)
    except Exception as error:  # noqa: BLE001 - recorded: the request is finished, never retried
        run.say(f'{type(error).__name__}: {error}')
        code, data = 1, {}
    output = run.output()
    result = {'at': now(), 'kind': spec.result, 'task': record.get('task'), 'user': None, 'rc': code,
              'output': output[-3000:], 'request': ident, 'via': 'job', **data}
    append_result(queue, result)
    write_marker(path, {**start, 'finished': now(), 'rc': code, 'output': output[-4000:]})
    print(output[-4000:])
    print(f'request {ident}: rc {code}')
    return 0 if code == 0 else 1
