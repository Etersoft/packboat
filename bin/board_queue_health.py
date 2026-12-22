#!/usr/bin/python3
"""Durable queue circuit breaker: cheap preflight, operator acknowledgement, continuation.

The state is the gate of the job ledger (board_ledger meta 'gate'), so a claim sees the pause in
the same transaction; guard(directory, tx) changes it inside a caller's transaction.
"""
import argparse
import copy
import datetime as dt
import hashlib
import json
import re
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

import board_env_probe
import board_ledger
import settings
from disk_space import minimum_free_gib, space_status

RESUME = 'Причина устранена — проверить ресурсы и продолжить задания'
PREFIX = 'queue-health-'
PROBE_INTERVAL = 120  # seconds between host rechecks of a paused queue
RESUMED_KEEP = 200  # continuation IDs kept for idempotent recovery


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def read(path, default):
    return json.loads(path.read_text()) if path.exists() else default


def checked(value):
    if not isinstance(value, dict) or (value and type(value.get('paused')) is not bool):
        raise ValueError('Invalid queue health state; admission refused')
    return value


def status(directory):
    with board_ledger.snapshot(directory) as view:
        return checked(board_ledger.gate(view))


def public_status(directory):
    try:
        state = status(directory)
    except (OSError, ValueError) as error:
        return {'paused': True, 'reason': str(error)}
    return {**{key: state[key] for key in ('paused', 'reason', 'decision_id', 'resumed') if key in state},
            'held_jobs': list(state.get('jobs', {}))}


@contextmanager
def guard(directory, tx=None):
    """The gate state to change, saved when the block ends (inside TX, or its own transaction)."""
    if tx is None:
        with board_ledger.ledger(directory) as tx:
            with guard(directory, tx) as state:
                yield state
        return
    state = copy.deepcopy(checked(board_ledger.gate(tx)))
    yield state
    state['resumed_jobs'] = dict(list(state.get('resumed_jobs', {}).items())[-RESUMED_KEEP:])
    tx.set_meta('gate', state)


def disk_problem():
    minimum = minimum_free_gib()
    paths = [settings.SETTINGS.tmp_base(), settings.hasher_dir()]
    seen = set()
    for target in paths:
        path = target
        while not path.exists() and path != path.parent:
            path = path.parent
        device = path.stat().st_dev
        if device in seen:
            continue
        seen.add(device)
        free = space_status(target, minimum)['free_gib']
        if free < minimum:
            return f'{target}: свободно {free:.1f} ГиБ, требуется минимум {minimum:g} ГиБ. Освободите место или перенесите рабочие каталоги.'
    return ''


def pause(state, reason, job=None, category=None):
    """category: the probe whose pass resumes the queue by itself; None waits for the operator."""
    if not state.get('paused'):
        resumed_jobs = state.get('resumed_jobs', {})
        state.clear()
        state.update(paused=True, created=now(), decision_id=PREFIX + uuid.uuid4().hex,
                     reason=reason, jobs={}, resumed_jobs=resumed_jobs, categories=[])
    if category and category not in state.setdefault('categories', []):
        state['categories'].append(category)
    elif not category:
        state['manual'] = True
    if job:
        # the snapshot inputs stay in evidence/cli-inputs: the claim of the continuation reads them
        state['jobs'].setdefault(job['id'], {k: v for k, v in job.items() if k != 'input_snapshots'})
        state.setdefault('reports', {})[job['id']] = reason


def admit(state, job):
    if state.get('paused'):
        return False
    build = 'package-build' in job.get('contract', {}).get('authorized_actions', []) or job.get('kind') in ('build', 'update')
    if build and (reason := disk_problem()):
        pause(state, reason, category='disk')
        return False
    return True


# the CLI's own error events; a package failure never reads like this (Codex 0.166)
REFUSALS = ('usage limit', 'not logged in', 'please log in', 'unauthorized', 'invalid api key',
            'insufficient_quota', 'account has been deactivated')


def provider_refusal(path):
    """The model provider's refusal (usage limit, lost login) from the CLI's own error events, or ''."""
    try:
        lines = (path / 'events.jsonl').read_text(errors='replace').splitlines()
    except OSError:
        return ''
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get('type') in ('turn.failed', 'error'):
            message = str(event.get('message') or (event.get('error') or {}).get('message', ''))
            if any(marker in message.lower() for marker in REFUSALS):
                return message
    return ''


def report(directory, path, result, legacy=False):
    """Only structured worker output, never transcripts. Legacy adoption is explicit."""
    if result.get('status') not in ('blocked', 'failed', 'needs-input'):
        return False
    action = result.get('next_action', '')
    match = re.match(r'SYSTEM_BLOCKER\[(disk|network|permissions|hasher|runtime)\]:\s*(.+)', action, re.S)
    reason = match.group(2) if match else ''
    if legacy:
        reason = result.get('summary', '') + '\n' + action
    thread = provider = None
    if not reason and (provider := provider_refusal(path)):
        # every next job fails the same way: hold them; the dispatcher service hands the queue to the
        # session (board_failover) until Codex answers again (2026-10-31)
        reason, match = 'Codex отказывается работать: ' + provider, None
        thread = read(path / 'state.json', {}).get('thread_id')
    if not reason:
        return False
    receipt = read(path / 'receipt.json', {})
    if type(receipt.get('exit_code')) is not int or not receipt.get('finished'):
        raise ValueError('Cannot hold an unconfirmed worker result')
    job = read(path / 'job.json', {})
    worker = read(path / 'worker.json', {})
    if (not legacy and match and match.group(1) in ('network', 'permissions')
            and worker.get('effective_sandbox') in ('read-only', 'workspace-write')):
        # Restricted worker access does not establish a host-wide outage.
        # Keep its terminal result for triage without stopping independent jobs.
        return False
    category = 'provider' if provider else match.group(1) if match and not legacy else None
    if category and category != 'provider':
        # The prefix is the worker's claim; only the host checks of its category stop the queue.
        found = board_env_probe.problems(category, job.get('packages', []))
        (path / 'env-probe.json').write_text(json.dumps(
            {'category': category, 'at': now(), 'problems': found}, ensure_ascii=False, indent=2) + '\n')
        if not found:
            return False
        reason += '\n\nПроверка окружения подтвердила: ' + '; '.join(found)
    with guard(directory) as state:
        if job['id'] in state.get('resumed_jobs', {}):
            return True  # Recovery of an already acknowledged receipt is idempotent.
        pause(state, reason, job, category)
        if thread:  # not the worker's fault: its continuation resumes the same Codex session
            state.setdefault('sessions', {})[job['id']] = thread
    return True


def question(directory, state):
    jobs = ', '.join(state['jobs']) or 'ещё не запущены, остаются в очереди'
    text = ('Новые запуски всей очереди остановлены. Уже работающие исполнители могут завершиться.\n\n'
            + state['reason'] + '\n\n' + '\n'.join(f'{ident}: {reason}' for ident, reason in state.get('reports', {}).items())
            + '\n\nЗадания для продолжения: ' + jobs
            + '\n\nУстраните причину и выберите первый вариант. Скрипт повторно проверит место; '
              'при успехе продолжит сохранённые задания с проверкой уже сделанной работы. '
              'Без ответа очередь остаётся на паузе, даже если место освободилось. '
              'Сеть, права и hasher, о которых сообщил исполнитель, необходимо проверить оператору.')
    if state.get('categories') and not state.get('manual'):
        text += ('\n\nПроверки окружения (' + ', '.join(state['categories']) + ') повторяются каждые '
                 f'{PROBE_INTERVAL // 60} мин.; когда они пройдут, очередь продолжится сама.')
    if state.get('probe_problems'):
        text += '\n\nПоследняя проверка: ' + '; '.join(state['probe_problems'])
    asked = hashlib.sha256((state['decision_id'] + text).encode()).hexdigest()
    if state.get('asked') == asked:
        return
    subprocess.run([sys.executable, str(Path(__file__).with_name('board-decision.py')), 'add',
                    '--id', state['decision_id'], '--if-absent', '--refresh-unanswered', '--title', 'Очередь приостановлена: проблема окружения',
                    '--text', text, '--option', RESUME, '--option', 'Оставить на паузе', str(directory)],
                   check=True, capture_output=True, timeout=20)
    state['asked'] = asked


def continuations(tx, directory, state, operator_note=''):
    """Explicit operator-authorized continuation, idempotent across crash/restart; a continuation
    of an event's job works on that event."""
    for old in state['jobs'].values():
        ident = ('resume-' + state['decision_id'][len(PREFIX):][:12] + '-' + old['id'][:48]
                 + '-' + hashlib.sha256(old['id'].encode()).hexdigest()[:8])
        state.setdefault('resumed_jobs', {})[old['id']] = ident
        if tx.job(ident) or (directory / 'evidence/cli-jobs' / ident).exists():
            continue
        original = tx.job(old['id'])
        if original and original['state'] in board_ledger.ACTIVE:
            raise ValueError('Original worker still reserved; finish recovery before continuation')
        job = copy.deepcopy(old)
        job.update(id=ident, queued=now(), resumed_from=old['id'])
        if state.get('sessions', {}).get(old['id']):
            job['session'] = {'from': old['id'], 'thread': state['sessions'][old['id']],
                              'prompt': 'The provider usage limit interrupted your work; it has been lifted. '
                                        'Continue the same task from where you stopped.'
                                        + (('\nOperator note: ' + operator_note) if operator_note else '')}
        job['contract']['id'] = ident
        job['contract']['prompt'] += ('\nOperator acknowledged the shared environment failure. Continue the original task. '
            'Within the original authorized scope and input mode, inspect available artifacts and task state; preserve completed work and do not repeat '
            'publication or submission already done. Do not read previous agent transcripts. If the environment '
            'still fails, report SYSTEM_BLOCKER as instructed. '
            'The operator resume invalidates the previous environment-failure assumption. '
            'Treat past failures in history and below as hypotheses, not current blockers. '
            'Re-run the specific failing check now in this attempt, using current runtime and the '
            'normal hasher slot selector; if it passes, continue the required build and remaining work. '
            'Do not stop merely because the required build has not passed yet: execute it. '
            'If the check fails again, include the exact command, affected path and fresh error '
            'in checks and next_action before reporting SYSTEM_BLOCKER. '
            'Previous reported failure to recheck: ' + state.get('reports', {}).get(old['id'], state.get('reason', ''))
            + '. Original attempt: ' + old['id'])
        if operator_note:
            job['contract']['prompt'] += (
                '\nOperator repair/check report for this resume (evidence to validate, '
                'not a scope expansion):\n' + operator_note)
        if job['contract'].get('input_mode') == 'snapshot':
            source = directory / 'evidence/cli-inputs' / (old['id'] + '.json')
            payload = source.read_bytes()
            if hashlib.sha256(payload).hexdigest() != job.get('snapshot_sha256'):
                raise ValueError('Snapshot changed; continuation refused: ' + old['id'])
            target = source.with_name(ident + '.json')
            temporary = target.with_suffix('.tmp')
            temporary.write_bytes(payload)
            temporary.chmod(0o444)
            temporary.replace(target)
        sha = (original or {}).get('event')
        board_ledger.enqueue(tx, dict(job, event=sha) if sha else job)
        row = tx.event(sha) if sha else None
        if row:
            board_ledger.save_event(tx, board_ledger.attach(row, ident, row.get('step', 'exec')))


def automatic(state):
    return bool(state.get('paused') and state.get('categories') and not state.get('manual'))


def provider(state):
    """A pause for the Codex provider: the dispatcher service hands the queue over, nobody is asked."""
    return bool(state.get('paused') and 'provider' in state.get('categories', []))


def recheck(state):
    """Problems the host checks of an automatic pause still find, or None when not due."""
    if not automatic(state) or provider(state) or time.time() < state.get('next_probe', 0):
        return None
    packages = sorted({p for job in state.get('jobs', {}).values() for p in job.get('packages', [])})
    found = []
    for category in state['categories']:
        found += [p for p in board_env_probe.problems(category, packages) if p not in found]
    return found


def close(directory, decision_id):
    subprocess.run([sys.executable, str(Path(__file__).with_name('board-decision.py')), 'close',
                    '--if-unanswered', decision_id, str(directory)], check=True, capture_output=True, timeout=20)


def tick(directory):
    seen = status(directory)
    if not seen.get('paused'):
        return False  # nothing to do: no transaction, no rewrite of the ledger
    found = recheck(seen)  # outside the lock: probes take seconds
    with board_ledger.ledger(directory) as tx, guard(directory, tx) as state:
        if not state.get('paused'):
            return False
        if found is not None and automatic(state) and state['decision_id'] == seen.get('decision_id'):
            if not found:
                note = 'Проверки окружения пройдены: ' + ', '.join(state['categories'])
                continuations(tx, directory, state, note)
                state.update(paused=False, resumed=now(), automatic_resume=note)
            else:
                state.update(next_probe=time.time() + PROBE_INTERVAL, probe_problems=found)
        if provider(state):
            return True  # board_failover.handover in the dispatcher service
        if state.get('paused'):
            question(directory, state)
            board = read(directory / 'review-board.json', {})
            decision = next((d for d in board.get('decisions', []) if d['id'] == state['decision_id']), {})
            if decision.get('answer') != RESUME:
                return True
            reason = disk_problem()
            if reason:
                state.update(reason=reason, decision_id=PREFIX + uuid.uuid4().hex)
                question(directory, state)
                return True
            continuations(tx, directory, state, decision.get('answer_text') or '')
            state.update(paused=False, resumed=now())
            return False
    close(directory, seen['decision_id'])
    return False


def resume(directory, decision_id, reason):
    """Apply explicit coordinator intervention without fabricating a board answer."""
    if not reason or not reason.strip():
        raise ValueError('A concrete intervention note is required')
    with board_ledger.ledger(directory) as tx, guard(directory, tx) as state:
        if not state.get('paused') or state.get('decision_id') != decision_id:
            raise ValueError('Pause changed; inspect the current incident before resuming')
        if problem := disk_problem():
            raise ValueError(problem)
        continuations(tx, directory, state, reason)
        state.update(paused=False, resumed=now(), coordinator_intervention=reason)
    close(directory, decision_id)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--queue', type=Path, default=settings.update_queue())
    parser.add_argument('command', choices=('status', 'tick', 'adopt', 'resume'))
    parser.add_argument('jobs', nargs='*')
    parser.add_argument('--reason', help='Operator-facing explanation for explicit adoption of historical failures')
    parser.add_argument('--decision-id', help='Exact paused incident for an explicit coordinator resume')
    args = parser.parse_args()
    if args.command == 'resume':
        resume(args.queue, args.decision_id, args.reason)
    if args.command == 'adopt':
        if not args.jobs:
            parser.error('adopt requires explicitly selected completed systemic failures')
        for ident in args.jobs:
            if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,95}', ident):
                parser.error('invalid job ID')
            path = args.queue / 'evidence/cli-jobs' / ident
            if not report(args.queue, path, read(path / 'state.json', {}), legacy=True):
                raise ValueError('Not a completed blocked/failed job: ' + ident)
        if args.reason:
            with guard(args.queue) as state:
                state['reason'] = args.reason
    if args.command != 'status':
        tick(args.queue)
    print(json.dumps(status(args.queue), ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
