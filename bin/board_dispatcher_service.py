"""Local deterministic queue service and compact, read-only dashboard."""

import argparse
import datetime as dt
import fcntl
import json
import os
import re
import stat
from pathlib import Path
import signal
import subprocess
import sys
import time
import threading
import uuid

import board_ledger
import host_env
import settings
import board_queue_health
import board_queue

SCRIPT = Path(__file__).with_name('board-dispatcher-service.py').resolve()
DISPATCHER = Path(__file__).with_name('board-dispatcher.py').resolve()
KEYS = ('input_tokens', 'cached_input_tokens', 'output_tokens')
LIMIT = 1024 * 1024


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def read(path, default=None, limit=LIMIT):
    try:
        with Path(path).open('rb') as stream:
            data = stream.read(limit + 1)
        return json.loads(data) if len(data) <= limit else default
    except (OSError, ValueError):
        return default


def atomic(path, value):
    temporary = path.with_suffix('.tmp')
    with temporary.open('w') as stream:
        json.dump(value, stream)
        stream.write('\n')
    temporary.replace(path)


def root(queue):
    return Path(queue) / 'evidence/dispatcher-service'


def identity(pid):
    try:
        # comm can contain spaces and parentheses; starttime is field 22.
        return Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[19]
    except (OSError, IndexError):
        return None


def alive(state, queue=None):
    if not isinstance(state, dict) or (queue and state.get('queue') != str(Path(queue).resolve())):
        return False
    pid = state.get('pid')
    if type(pid) is not int or pid <= 1 or not state.get('start_ticks'):
        return False
    if identity(pid) != state['start_ticks']:
        return False
    try:
        args = Path(f'/proc/{pid}/cmdline').read_bytes().split(b'\0')
        return str(SCRIPT).encode() in args and (not state.get('token') or state['token'].encode() in args)
    except OSError:
        return False


def event(path, kind, **fields):
    log = path / 'lifecycle.jsonl'
    if log.exists() and log.stat().st_size >= LIMIT:
        log.replace(path / 'lifecycle.previous.jsonl')
    with log.open('a') as stream:
        stream.write(json.dumps({'time': now(), 'event': kind, **fields}) + '\n')


def lines(path, limit=LIMIT):
    try:
        with path.open('rb') as stream:
            size = os.fstat(stream.fileno()).st_size
            if size > limit:
                stream.seek(size - limit)
                stream.readline()
            data = stream.read(limit)
        # Do not consume incomplete live records.
        for line in data.splitlines(keepends=True):
            if not line.endswith(b'\n'):
                continue
            try:
                value = json.loads(line)
                if isinstance(value, dict):
                    yield value
            except ValueError:
                pass
    except OSError:
        return


def usage_for(path, state):
    turns = state.get('turn_usage')
    source = 'final'
    if not isinstance(turns, list) or not turns:
        source = 'events'
        events_path = path / 'events.jsonl'
        try:
            if events_path.stat().st_size > 8 * LIMIT:
                return dict.fromkeys(KEYS), 'unknown'
        except OSError:
            pass
        turns = [e['usage'] for e in lines(events_path, 8 * LIMIT)
                 if e.get('type') == 'turn.completed' and isinstance(e.get('usage'), dict)]
    usage = {}
    for key in KEYS:
        values = [t.get(key) for t in turns if isinstance(t, dict)]
        usage[key] = sum(values) if values and all(type(v) is int and v >= 0 for v in values) else None
    return usage, source if any(v is not None for v in usage.values()) else 'unknown'


def sum_usage(jobs):
    return {key: sum(values) if (values := [j['usage'][key] for j in jobs
                                         if j['usage'][key] is not None]) else None for key in KEYS}


def get_service_status(queue_directory):
    queue = Path(queue_directory)
    runtime = read(root(queue) / 'state.json', {})
    if not isinstance(runtime, dict):
        runtime = {}
    age = None
    try:
        age = max(0, (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(runtime['heartbeat'])).total_seconds())
    except (KeyError, TypeError, ValueError):
        pass
    running = alive(runtime, queue)
    fresh = running and age is not None and age < 30
    return {'status': 'running' if fresh else 'stale' if running else 'stopped',
            'pid': runtime.get('pid') if type(runtime.get('pid')) is int else None,
            'heartbeat': runtime.get('heartbeat') if isinstance(runtime.get('heartbeat'), str) else None,
            'heartbeat_age_seconds': age, 'heartbeat_fresh': fresh,
            'queue_health': board_queue_health.public_status(queue)}


def get_dashboard(queue_directory):
    queue = Path(queue_directory)
    runtime = get_service_status(queue)
    jobs = []
    for path in (queue / 'evidence/cli-jobs').glob('*/state.json'):
        state = read(path, {})
        job = read(path.parent / 'job.json', {})
        if not isinstance(state, dict) or not isinstance(job, dict):
            continue
        usage, source = usage_for(path.parent, state)
        packages = job.get('packages', [])
        packages = sorted(set(p[:160] for p in packages if isinstance(p, str))) if isinstance(packages, list) else []
        jobs.append({'id': path.parent.name[:96], 'packages': packages, 'status': str(state.get('status', 'unknown'))[:32],
                     'started': state.get('started'), 'finished': state.get('finished'), 'attempts': 1,
                     'usage': usage, 'usage_source': source})
    jobs.sort(key=lambda j: str(j.get('started') or ''), reverse=True)
    groups = {}
    for job in jobs:
        groups.setdefault(tuple(job['packages']), []).append(job)
    packages = []
    for names, members in groups.items():
        measured = sum(j['usage_source'] != 'unknown' for j in members)
        packages.append({'packages': list(names), 'attribution': 'single' if len(names) == 1 else 'shared',
                         'job_count': len(members), 'measured_jobs': measured, 'missing_jobs': len(members) - measured,
                         'usage': sum_usage(members)})
    events = list(lines(root(queue) / 'lifecycle.jsonl'))[-30:]
    events = [{k: e[k] for k in ('time', 'event', 'job_id', 'status', 'exit_code') if k in e} for e in events]
    active = [r.get('id') for r in board_ledger.agent_rows(queue) if r.get('executor') == 'codex-cli' and not r.get('done')]
    measured = sum(j['usage_source'] != 'unknown' for j in jobs)
    return {'schema_version': 1, **runtime, 'active_job': active[0] if active else None, 'active_jobs': active,
            'queued_cli_count': len(board_ledger.queue_rows(queue)),
            'events': events, 'jobs': jobs[:30], 'packages': packages[:100],
            'coverage': {'jobs': len(jobs), 'measured_jobs': measured, 'missing_jobs': len(jobs) - measured},
            'usage': sum_usage(jobs)}


def journal_bytes(queue, path, limit=LIMIT):
    """Bound reads and reject external paths, symlinks and nonregular evidence."""
    try:
        if path.is_symlink() or not path.resolve().is_relative_to(queue):
            return None
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, 'rb') as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return None
            data = stream.read(limit + 1)
        return data if len(data) <= limit else None
    except (OSError, ValueError, RuntimeError):
        return None


def journal_json(queue, path, default):
    if path.name == 'review-board.json':
        data = journal_bytes(queue, path, limit=32 * LIMIT)
        if data is not None:
            from board_store import read as read_board
            return read_board(path)
        if (not path.is_symlink() and path.resolve().is_relative_to(queue)
                and path.is_file() and path.stat().st_size > 32 * LIMIT):
            raise ValueError('Board exceeds control-file limit; archive it, never treat it as empty')

    try:
        return json.loads(journal_bytes(queue, path, limit=32 * LIMIT if path.name in
                                       {'review-board.json'} else LIMIT))
    except (TypeError, ValueError):
        return default


def journal_text(value, length):
    if not isinstance(value, str):
        return None
    return ''.join(c for c in value[:length] if ord(c) >= 32 or c in '\n\t').strip() or None


def journal_stamp(value):
    value = journal_text(value, 64)
    if not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value)
        return parsed.isoformat() if parsed.tzinfo else None
    except ValueError:
        return None


def journal_usage(queue, directory, state):
    turns = state.get('turn_usage')
    source = 'final'
    if not isinstance(turns, list) or not turns:
        source = 'events'
        turns = []
        data = journal_bytes(queue, directory / 'events.jsonl', 8 * LIMIT)
        for line in (data or b'').splitlines(keepends=True):
            if not line.endswith(b'\n'):
                continue
            try:
                item = json.loads(line)
                if isinstance(item, dict) and item.get('type') == 'turn.completed' and isinstance(item.get('usage'), dict):
                    turns.append(item['usage'])
            except ValueError:
                pass
    usage = {}
    for key in KEYS:
        values = [turn.get(key) if isinstance(turn, dict) else None for turn in turns]
        usage[key] = sum(values) if values and all(type(v) is int and 0 <= v <= 10**15 for v in values) else None
    return usage, source if any(v is not None for v in usage.values()) else 'unknown'


def journal_record(ident, metadata, state, cli):
    contract = metadata.get('contract')
    contract = contract if isinstance(contract, dict) else {}
    raw_packages = metadata.get('packages')
    packages = sorted(set(p for p in (raw_packages if isinstance(raw_packages, list) else [])
                          if isinstance(p, str) and p))
    started = journal_stamp(state.get('started'))
    finished = journal_stamp(state.get('finished') if cli else state.get('done'))
    duration = None
    if started and finished:
        duration = (dt.datetime.fromisoformat(finished) - dt.datetime.fromisoformat(started)).total_seconds()
        if duration < 0:
            duration = None
    outcome = state.get('status') if cli else state.get('outcome')
    known = ('done', 'failed', 'blocked', 'needs-input', 'claimed', 'running', 'interrupted')
    status = outcome if outcome in known else 'completed' if finished else 'unknown'
    preview = journal_text(contract.get('prompt') if cli else metadata.get('description'), 320)
    return {'id': ident, 'executor': 'codex-cli' if cli else 'legacy',
            'agent': 'Codex CLI' if cli else journal_text(metadata.get('agent'), 120),
            'model': journal_text(contract.get('model') or metadata.get('model'), 120),
            'task_preview': preview, 'task_source': ('contract.prompt' if cli else 'description') if preview else None,
            'packages': [p[:160] for p in packages[:64]], 'package_count': len(packages),
            'attribution': 'single' if len(packages) == 1 else 'shared',
            'status': status, 'started': started, 'finished': finished, 'duration_seconds': duration,
            'attempts': 1 if cli else None, 'usage': dict.fromkeys(KEYS), 'usage_source': 'unknown'}


def get_agent_history(queue_directory, offset=0, limit=50):
    """Paginated evidence journal; no inferred agents, outcomes, usage or raw logs."""
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError('offset must be nonnegative; limit must be between 1 and 100')
    queue = Path(queue_directory).resolve()
    directory = queue / 'evidence/cli-jobs'
    records = []
    cli_ids = set()
    if directory.resolve().is_relative_to(queue):
        for path in directory.glob('*'):
            ident = path.name
            if path.is_symlink() or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,95}', ident):
                continue
            metadata = journal_json(queue, path / 'job.json', {})
            state = journal_json(queue, path / 'state.json', {})
            if not isinstance(metadata, dict) or not isinstance(state, dict) or not (metadata or state):
                continue
            if metadata.get('id', ident) != ident or state.get('id', ident) != ident:
                continue
            record = journal_record(ident, metadata, state, True)
            records.append((record, path, state))
            cli_ids.add(ident)
    legacy = board_ledger.history_rows(queue)
    for row in legacy:
        if not isinstance(row, dict):
            continue
        ident = row.get('id')
        if not isinstance(ident, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,95}', ident):
            continue
        if ident in cli_ids or row.get('executor') == 'codex-cli':
            continue
        records.append((journal_record(ident, row, row, False), None, {}))
    # Tie-break explicitly so directory enumeration never changes page boundaries.
    records.sort(key=lambda item: (-(dt.datetime.fromisoformat(item[0]['started']).timestamp()
                                    if item[0]['started'] else 0), item[0]['id'], item[0]['executor']))
    selected = records[offset:offset + limit]
    selected_ids = {item[0]['id'] for item in selected}
    lifecycle = {ident: [] for ident in selected_ids}
    for filename in ('lifecycle.previous.jsonl', 'lifecycle.jsonl'):
        data = journal_bytes(queue, root(queue) / filename, LIMIT + 4096)
        for line in (data or b'').splitlines(keepends=True):
            if not line.endswith(b'\n'):
                continue
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if not isinstance(item, dict) or not isinstance(item.get('job_id'), str) or item['job_id'] not in selected_ids:
                continue
            event_name = journal_text(item.get('event'), 64)
            stamp = journal_stamp(item.get('time'))
            if not event_name or not stamp:
                continue
            entry = {'time': stamp, 'event': event_name}
            status = journal_text(item.get('status'), 32)
            if status:
                entry['status'] = status
            if type(item.get('exit_code')) is int:
                entry['exit_code'] = item['exit_code']
            lifecycle[item['job_id']].append(entry)
    result = []
    for record, path, state in selected:
        if path:
            record['usage'], record['usage_source'] = journal_usage(queue, path, state)
        events = lifecycle.get(record['id'], []) if path else []
        for field, name in (('started', 'job_started'), ('finished', 'job_finished')):
            if record[field]:
                events.append({'time': record[field], 'event': name,
                               **({'status': record['status']} if field == 'finished' else {})})
        events.sort(key=lambda e: (e['time'], e['event']))
        record.update(events=events[-50:], events_total=len(events),
                      events_source='retained-service-log-and-state' if path else 'state')
        result.append(record)
    return {'schema_version': 1, 'offset': offset, 'limit': limit, 'total': len(records),
            'has_more': offset + limit < len(records), 'jobs': result}


def capture_output(pipe, path):
    """Drain without blocking the dispatcher; retain only a bounded private prefix."""
    remaining = LIMIT
    try:
        with pipe, path.open('wb') as output:
            while chunk := pipe.read(65536):
                if remaining:
                    kept = chunk[:remaining]
                    output.write(kept)
                    output.flush()
                    remaining -= len(kept)
    except OSError:
        pass


def serve(args, queue):
    from board_queue import ownership
    path = root(queue)
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    with (path / 'service.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 4
        import board_failover
        if not board_failover.standby(queue):  # a failover keeps the service up to take the queue back
            with ownership(queue, 'dispatcher'):
                pass
        stopping = False

        def stop(signum, frame):
            nonlocal stopping
            stopping = True

        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        state = {'queue': str(queue), 'pid': os.getpid(), 'start_ticks': identity(os.getpid()), 'token': args.token,
                 'started': now(), 'status': 'running', 'heartbeat': now()}
        atomic(path / 'state.json', state)
        event(path, 'started')
        children = {}
        next_scan = 0
        attempted = set()
        preview_error = None
        execution_error = None
        try:
            while not stopping:
                state['heartbeat'] = now()
                atomic(path / 'state.json', state)
                for current_id, (child, reader) in list(children.items()):
                    if child.poll() is None:
                        continue
                    event(path, 'dispatch_exited', job_id=current_id, exit_code=child.returncode)
                    if child.returncode == 4:
                        attempted.discard(current_id)
                    reader.join(timeout=1)
                    del children[current_id]
                if time.monotonic() >= next_scan and not children and board_failover.standby(queue):
                    # the session runs the queue while Codex refuses; only probe it
                    if board_failover.take_back(queue, args.codex):
                        event(path, 'failover_back')
                    next_scan = time.monotonic() + max(args.interval, 60)
                elif time.monotonic() >= next_scan:
                    try:
                        paused = board_queue_health.tick(queue)
                        if paused and board_failover.handover(queue):
                            event(path, 'failover_to_session')
                            paused = True  # this scan launches nothing more
                    except (OSError, ValueError, subprocess.SubprocessError) as error:
                        paused = True
                        event(path, 'queue_health_error', reason=str(error)[:500])
                    # Disabled unless a bounded preview campaign was explicitly created.
                    from board_event_preview import tick
                    try:
                        if not paused:
                            tick(queue)
                        preview_error = None
                    except (OSError, ValueError, TypeError, KeyError) as error:
                        failure = (type(error).__name__, str(error)[:240])
                        if failure != preview_error:
                            event(path, 'preview_error', status=failure[0])
                        preview_error = failure
                    from board_event_execution import tick as execution_tick
                    try:
                        if not paused:
                            execution_tick(queue)
                        execution_error = None
                    except (OSError, ValueError, TypeError, KeyError) as error:
                        failure = (type(error).__name__, str(error)[:240])
                        if failure != execution_error:
                            event(path, 'execution_error', status=failure[0])
                        execution_error = failure
                    active = board_ledger.agent_rows(queue)
                    from board_event_preview import module
                    agents = module('service_agents', 'board-agents.py')
                    recoveries = [r for r in active if r.get('executor') == 'codex-cli' and not r.get('done')
                                  and (queue / 'evidence/cli-jobs' / str(r.get('id')) / 'receipt.json').is_file()]
                    queued = [] if paused or board_failover.standby(queue) else board_ledger.queue_rows(queue)
                    occupied = {p for r in active if not r.get('done') for p in r.get('packages', [])}
                    free = max(0, agents.limit() - len(agents.running(active)))
                    # a job of one external action (a Commit, a branch send...) takes no build slot: up to
                    # EXTERNAL_ACTION_CONCURRENCY of them start beside the builds (board-dispatcher.py light)
                    light_free = max(0, int(settings.get('EXTERNAL_ACTION_CONCURRENCY') or 1)
                                     - sum(1 for r in active if r.get('light') and not r.get('done')))
                    light_ids = {r.get('id') for r in active + queued if r.get('light')}
                    for selected in recoveries + queued:
                        current_id = selected.get('id')
                        if current_id in attempted or current_id in children:
                            continue
                        recover = selected in recoveries
                        packages = set(selected.get('packages', []))
                        light = bool(selected.get('light'))
                        if not light and sum(1 for c in children if c not in light_ids) >= agents.limit():
                            continue
                        if not recover and (not (light_free if light else free) or occupied.intersection(packages)
                                            or not board_queue.ready(selected)):
                            continue
                        command = [sys.executable, str(DISPATCHER), '--queue', str(queue)]
                        if recover:
                            command += ['recover', str(current_id)]
                        else:
                            command += ['run', '--id', str(current_id), '--codex', args.codex]
                        # Separate bounded captures avoid concurrent writers. Validated
                        # IDs only; CLI independently validates the selected contract.
                        if not isinstance(current_id, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,95}', current_id):
                            continue
                        capture = path / ('dispatch-' + current_id + '.log')
                        child = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                                 stderr=subprocess.STDOUT, start_new_session=True)
                        reader = threading.Thread(target=capture_output, args=(child.stdout, capture), daemon=True)
                        reader.start()
                        children[current_id] = (child, reader)
                        event(path, 'recovery_started' if recover else 'dispatch_started', job_id=current_id)
                        attempted.add(current_id)
                        if not recover:
                            if light:
                                light_free -= 1
                            else:
                                free -= 1
                            occupied.update(packages)
                    next_scan = time.monotonic() + args.interval
                host_env.refresh()  # keeps the agent link of running workers on a live agent (once a minute)
                time.sleep(min(args.interval, 1.0))
        except (OSError, ValueError, TypeError) as error:
            event(path, 'service_error', status=type(error).__name__)
            raise
        finally:
            state.update(status='stopped', heartbeat=now())
            atomic(path / 'state.json', state)
            event(path, 'stopped')
        return 0


UNIT = 'packboat-dispatcher.service'
FOREIGN_HOST = 3  # not the board host: the units keep systemd from restarting it (RestartPreventExitStatus)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--queue', type=Path)
    parser.add_argument('command', choices=('start', 'stop', 'status', 'run'))
    parser.add_argument('--codex', default='codex')
    parser.add_argument('--interval', type=float, default=5)
    parser.add_argument('--token', default=None, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.interval < 0.1 or args.interval > 60:
        parser.error('--interval must be between 0.1 and 60 seconds')
    queue = (args.queue or settings.require_queue()).resolve()
    path = root(queue)
    foreign = settings.foreign_board_host() if args.command in ('run', 'start') else None
    if foreign:
        print(f'board-dispatcher-service: {foreign}', file=sys.stderr)
        return FOREIGN_HOST
    if args.command == 'status':
        print(json.dumps(get_dashboard(queue)))
        return 0
    if args.command == 'run':
        # Foreground identity is pinned by starttime and script; detached runs also use a token.
        return serve(args, queue)
    if args.queue is None and host_env.systemd_unit(UNIT):
        # The service runs under systemd (install-services.sh), independent of any
        # agent session: start/stop go through systemctl, never a detached copy.
        code = host_env.systemctl(args.command, UNIT)
        print(json.dumps(get_service_status(queue)))
        return code
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    state = read(path / 'state.json', {})
    if args.command == 'stop':
        if not alive(state, queue):
            print(json.dumps({'status': 'stopped'}))
            return 0
        # A pidfd pins process identity against PID reuse between check and signal.
        fd = os.pidfd_open(state['pid'])
        try:
            if alive(state, queue):
                signal.pidfd_send_signal(fd, signal.SIGTERM)
        finally:
            os.close(fd)
        deadline = time.monotonic() + 10
        while alive(state, queue) and time.monotonic() < deadline:
            time.sleep(0.1)
        print(json.dumps({'status': 'stopping' if alive(state, queue) else 'stopped'}))
        return 1 if alive(state, queue) else 0
    if alive(state, queue):
        print(json.dumps({'status': 'running', 'pid': state['pid']}))
        return 0
    token = uuid.uuid4().hex
    command = [sys.executable, str(SCRIPT), '--queue', str(queue), 'run', '--token', token,
               '--codex', args.codex, '--interval', str(args.interval)]
    with (path / 'process.log').open('w') as log:
        child = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        state = read(path / 'state.json', {})
        if alive(state, queue) and state.get('status') == 'running':
            print(json.dumps({'status': 'running', 'pid': state['pid']}))
            return 0
        if child.poll() is not None:
            break
        time.sleep(0.1)
    print(json.dumps({'status': 'failed', 'reason': 'service did not confirm readiness'}))
    return 1
