"""Durable queue circuit breaker: cheap preflight, operator acknowledgement, continuation."""
import argparse
import copy
import datetime as dt
import hashlib
import json
import re
import subprocess
import sys
import uuid
from contextlib import contextmanager
from pathlib import Path

import settings
from disk_space import minimum_free_gib, space_status
from jsonstore import locked

RESUME = 'Причина устранена — проверить ресурсы и продолжить задания'
PREFIX = 'queue-health-'


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def read(path, default):
    return json.loads(path.read_text()) if path.exists() else default


def status(directory):
    value = read(directory / 'queue-health.json', {})
    if not isinstance(value, dict) or (value and type(value.get('paused')) is not bool):
        raise ValueError('Invalid queue health state; admission refused')
    return value


def public_status(directory):
    try:
        state = status(directory)
    except (OSError, ValueError) as error:
        return {'paused': True, 'reason': str(error)}
    return {**{key: state[key] for key in ('paused', 'reason', 'decision_id', 'resumed') if key in state},
            'held_jobs': list(state.get('jobs', {}))}


@contextmanager
def guard(directory):
    with locked(directory / 'queue-health.json', {}) as state:
        status(directory)  # jsonstore's malformed-file fallback must never reopen admission.
        yield state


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


def pause(state, reason, job=None):
    if not state.get('paused'):
        resumed_jobs = state.get('resumed_jobs', {})
        state.clear()
        state.update(paused=True, created=now(), decision_id=PREFIX + uuid.uuid4().hex,
                     reason=reason, jobs={}, resumed_jobs=resumed_jobs)
    if job:
        state['jobs'].setdefault(job['id'], job)
        state.setdefault('reports', {})[job['id']] = reason


def admit(state, job):
    if state.get('paused'):
        return False
    build = 'package-build' in job.get('contract', {}).get('authorized_actions', []) or job.get('kind') in ('build', 'update')
    if build and (reason := disk_problem()):
        pause(state, reason)
        return False
    return True


def report(directory, path, result, legacy=False):
    """Only structured worker output, never transcripts. Legacy adoption is explicit."""
    if result.get('status') not in ('blocked', 'failed', 'needs-input'):
        return False
    action = result.get('next_action', '')
    match = re.match(r'SYSTEM_BLOCKER\[(disk|network|permissions|hasher|runtime)\]:\s*(.+)', action, re.S)
    reason = match.group(2) if match else ''
    if legacy:
        reason = result.get('summary', '') + '\n' + action
    if not reason:
        return False
    receipt = read(path / 'receipt.json', {})
    if type(receipt.get('exit_code')) is not int or not receipt.get('finished'):
        raise ValueError('Cannot hold an unconfirmed worker result')
    job = read(path / 'job.json', {})
    worker = read(path / 'worker.json', {})
    if (not legacy and match.group(1) in ('network', 'permissions')
            and worker.get('effective_sandbox') in ('read-only', 'workspace-write')):
        # Restricted worker access does not establish a host-wide outage.
        # Keep its terminal result for triage without stopping independent jobs.
        return False
    with guard(directory) as state:
        if job['id'] in state.get('resumed_jobs', {}):
            return True  # Recovery of an already acknowledged receipt is idempotent.
        pause(state, reason, job)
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
    subprocess.run([sys.executable, str(Path(__file__).with_name('board-decision.py')), 'add',
                    '--id', state['decision_id'], '--if-absent', '--refresh-unanswered', '--title', 'Очередь приостановлена: проблема окружения',
                    '--text', text, '--option', RESUME, '--option', 'Оставить на паузе', str(directory)],
                   check=True, capture_output=True, timeout=20)


def continuations(directory, state, operator_note=''):
    """Explicit operator-authorized continuation, idempotent across crash/restart."""
    with locked(directory / 'agents.json', []) as active, locked(directory / 'agent-queue.json', []) as queued:
        for name in ('agents.json', 'agent-queue.json'):
            rows = read(directory / name, [])
            if not isinstance(rows, list) or any(not isinstance(row, dict) or not row.get('id') for row in rows):
                raise ValueError('Invalid queue accounting: ' + name)
        for old in state['jobs'].values():
            ident = ('resume-' + state['decision_id'][len(PREFIX):][:12] + '-' + old['id'][:48]
                     + '-' + hashlib.sha256(old['id'].encode()).hexdigest()[:8])
            state.setdefault('resumed_jobs', {})[old['id']] = ident
            if any(r['id'] == ident for r in active + queued) or (directory / 'evidence/cli-jobs' / ident).exists():
                continue
            if any(r['id'] == old['id'] and not r.get('done') for r in active):
                raise ValueError('Original worker still reserved; finish recovery before continuation')
            job = copy.deepcopy(old)
            job.update(id=ident, queued=now(), resumed_from=old['id'])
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
            queued.append(job)


def tick(directory):
    with guard(directory) as state:
        if not state.get('paused'):
            return False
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
        continuations(directory, state, decision.get('answer_text') or '')
        state.update(paused=False, resumed=now())
        return False


def resume(directory, decision_id, reason):
    """Apply explicit coordinator intervention without fabricating a board answer."""
    if not reason or not reason.strip():
        raise ValueError('A concrete intervention note is required')
    with guard(directory) as state:
        if not state.get('paused') or state.get('decision_id') != decision_id:
            raise ValueError('Pause changed; inspect the current incident before resuming')
        if problem := disk_problem():
            raise ValueError(problem)
        continuations(directory, state, reason)
        state.update(paused=False, resumed=now(), coordinator_intervention=reason)
    subprocess.run([sys.executable, str(Path(__file__).with_name('board-decision.py')), 'close',
                    '--if-unanswered', decision_id, str(directory)], check=True, capture_output=True, timeout=20)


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
