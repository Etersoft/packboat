"""The single job ledger of the board dispatcher (docs/design/2026-10-26-job-ledger.md).

Jobs, board events and the queue gate live in one store (board_ledger_store, LEDGER_STORE);
every change is one transaction, so a job is never half in the queue and half running.

  with ledger(QUEUE) as tx: ...                 exclusive transaction (snapshot(QUEUE) to read)
  enqueue(tx, row, first=False)                 a new job, state queued
  register(tx, row)                             a job already running outside the queue (session agent)
  claim(tx, limit, ready=None, ident=None)      the next queued job that may start -> claimed, or None
  transition(tx, ident, frm, to, **fields)      the only state change; repeating it is a no-op
  pause(tx, reason, category=None, job=None) / resume(tx, note)    the queue gate
  open_event / set_event / can_diagnose / spend / grant           events and their budget
  queued(tx), running(tx), busy_packages(tx)    views; agents_view/queue_view give the old files

Job states: queued -> claimed -> running -> done | needs-input | blocked | failed, plus dropped
(removed from the queue), lost (no completion receipt) and failed straight from claimed (launch
failed). Events: open, running, waiting-human, deferred, done, linked, blocked (no handler).
"""

from contextlib import contextmanager
from datetime import datetime, timezone

import board_ledger_store

JOB_STATES = ('queued', 'claimed', 'running', 'done', 'needs-input', 'blocked', 'failed', 'dropped', 'lost')
FINISHED = frozenset(('done', 'needs-input', 'blocked', 'failed', 'dropped', 'lost'))
ACTIVE = frozenset(('claimed', 'running'))
TRANSITIONS = {
    'queued': {'claimed', 'dropped'},
    'claimed': {'running', 'failed', 'lost'},
    'running': {'done', 'needs-input', 'blocked', 'failed', 'lost'},
}
STAMP = {'claimed': 'claimed_at', 'running': 'started_at'}
EVENT_STATES = ('open', 'running', 'waiting-human', 'deferred', 'done', 'linked', 'blocked')
EXECUTORS = ('codex-cli', 'claude-session')
# Unattended work per event (board_event_triage): each human answer grants one more diagnostic.
MAX_DIAGNOSTICS = 1
MAX_AUTOMATIC_RESUMES = 1
LOG_LIMIT = 50
# Launch inputs a finished job no longer needs: they stay in its cli-jobs/ID/job.json.
HEAVY = ('contract', 'role_text', 'prompt', 'input_snapshots')
RESULT_TEXT = 600  # the full summary and next action stay in cli-jobs/ID/result.json


class TransitionError(ValueError):
    pass


def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


@contextmanager
def ledger(directory, store=None):
    with (store or board_ledger_store.open_store(directory)).transaction() as tx:
        yield tx


@contextmanager
def snapshot(directory, store=None):
    with (store or board_ledger_store.open_store(directory)).snapshot() as view:
        yield view


def check_job(row):
    if not isinstance(row.get('id'), str) or not row['id']:
        raise ValueError('job without id')
    if row.get('state') not in JOB_STATES:
        raise ValueError(f'job {row["id"]}: unknown state {row.get("state")!r}')
    if row.get('executor') not in EXECUTORS:
        raise ValueError(f'job {row["id"]}: unknown executor {row.get("executor")!r}')
    if not isinstance(row.get('packages', []), list):
        raise ValueError(f'job {row["id"]}: packages must be a list')
    if row['state'] in FINISHED and not row.get('finished_at'):
        raise ValueError(f'job {row["id"]}: finished without finished_at')
    return row


def check_event(row):
    if not isinstance(row.get('sha'), str) or not row['sha']:
        raise ValueError('event without sha')
    if row.get('state') not in EVENT_STATES:
        raise ValueError(f'event {row["sha"][:12]}: unknown state {row.get("state")!r}')
    if not isinstance(row.get('jobs', []), list):
        raise ValueError(f'event {row["sha"][:12]}: jobs must be a list')
    return row


def next_seq(tx):
    seq = tx.meta('seq', 0) + 1
    tx.set_meta('seq', seq)
    return seq


def enqueue(tx, row, first=False):
    if tx.job(row['id']):
        raise TransitionError(f'job {row["id"]} already exists')
    row = dict(row, state='queued', queued_at=row.get('queued_at') or now(), seq=next_seq(tx),
               priority=1 if first else row.get('priority', 0))
    row.setdefault('executor', 'codex-cli')
    tx.put_job(check_job(row))
    return row


def register(tx, row):
    """A job that runs outside the dispatcher queue (a session agent): it starts as running."""
    if tx.job(row['id']):
        raise TransitionError(f'job {row["id"]} already exists')
    stamp = row.get('started_at') or now()
    row = dict(row, state='running', started_at=stamp, claimed_at=stamp, seq=next_seq(tx))
    row.setdefault('executor', 'claude-session')
    tx.put_job(check_job(row))
    return row


def transition(tx, ident, frm, to, **fields):
    row = tx.job(ident)
    if row is None:
        raise TransitionError(f'no job {ident}')
    if fields.get('result'):
        fields['result'] = brief(fields['result'])  # as stored, so a replay compares equal
    if row['state'] == to and all(row.get(k) == v for k, v in fields.items()):
        return row  # the same transition repeated after a crash
    if row['state'] != frm:
        raise TransitionError(f'job {ident} is {row["state"]}, not {frm}')
    if to not in TRANSITIONS.get(frm, ()):
        raise TransitionError(f'job {ident}: {frm} -> {to} is not a transition')
    row.update(fields, state=to)
    if to in STAMP:
        row.setdefault(STAMP[to], now())
    if to in FINISHED:
        row.setdefault('finished_at', now())
        for name in HEAVY:
            row.pop(name, None)
    tx.put_job(check_job(row))
    return row


def brief(result):
    return {k: (v[:RESULT_TEXT] if isinstance(v, str) else v) for k, v in result.items()}


def queued(tx):
    return sorted(tx.jobs(state='queued'), key=lambda r: (-r.get('priority', 0), r.get('seq', 0)))


def running(tx):
    return [r for r in tx.jobs() if r['state'] in ACTIVE]


def busy_packages(tx):
    return {p for r in running(tx) for p in r.get('packages', [])}


def gate(tx):
    return tx.meta('gate', {'paused': False})


def pause(tx, reason, category=None, job=None):
    state = gate(tx)
    if not state.get('paused'):
        state = {'paused': True, 'since': now(), 'reason': reason, 'categories': [], 'held': [],
                 'decision_id': None, 'manual': False}
    if category and category not in state['categories']:
        state['categories'].append(category)
    elif not category:
        state['manual'] = True
    if job and job not in state['held']:
        state['held'].append(job)
    tx.set_meta('gate', state)
    return state


def resume(tx, note):
    state = dict(gate(tx), paused=False, resumed=now(), resume_note=note)
    tx.set_meta('gate', state)
    return state


def claim(tx, limit, ready=None, ident=None):
    """The next queued job allowed to start, moved to claimed; None when nothing may start."""
    if gate(tx).get('paused') or len(running(tx)) >= limit:
        return None
    busy = busy_packages(tx)
    for row in queued(tx):
        if ident and row['id'] != ident:
            continue
        if busy.intersection(row.get('packages', [])) or (ready and not ready(row)):
            continue
        return transition(tx, row['id'], 'queued', 'claimed')
    return None


def log(row, entry):
    row['log'] = (row.get('log', []) + [dict(entry, at=now())])[-LOG_LIMIT:]


def open_event(tx, sha, **fields):
    if tx.event(sha):
        raise TransitionError(f'event {sha[:12]} already exists')
    row = dict(fields, sha=sha, state=fields.get('state', 'open'), jobs=fields.get('jobs', []),
               budget={'diagnostics': 0, 'resumes': 0, 'granted': 0, **fields.get('budget', {})},
               answers=fields.get('answers', []))
    log(row, {'state': row['state']})
    tx.put_event(check_event(row))
    return row


def set_event(tx, sha, state, **fields):
    row = tx.event(sha)
    if row is None:
        raise TransitionError(f'no event {sha[:12]}')
    row.update(fields, state=state)
    log(row, {'state': state, **{k: v for k, v in fields.items() if k in ('reason', 'decision_id', 'job')}})
    tx.put_event(check_event(row))
    return row


def can_diagnose(row):
    budget = row['budget']
    return budget['diagnostics'] < MAX_DIAGNOSTICS + budget['granted']


def can_resume(row):
    return row['budget']['resumes'] < MAX_AUTOMATIC_RESUMES


def spend(tx, sha, kind, job):
    """Count one unattended diagnostic or resume of the event and link its job."""
    row = tx.event(sha)
    if kind not in ('diagnostics', 'resumes'):
        raise ValueError(kind)
    if not (can_diagnose(row) if kind == 'diagnostics' else can_resume(row)):
        raise TransitionError(f'event {sha[:12]}: {kind} budget spent')
    row['budget'][kind] += 1
    row['jobs'].append(job)
    log(row, {'spent': kind, 'job': job})
    tx.put_event(row)
    return row


def grant(tx, sha, answer_id):
    """A human answer on the board buys one more diagnostic, once per answer."""
    row = tx.event(sha)
    if answer_id in row['answers']:
        return False  # an answer is consumed once: it is never adopted again
    row['answers'].append(answer_id)
    row['budget']['granted'] += 1
    log(row, {'answer': answer_id})
    tx.put_event(row)
    return True


def agents_view(tx):
    """agents.json as the old readers expect it: every started job, oldest first."""
    rows = []
    for row in sorted((r for r in tx.jobs() if r['state'] not in ('queued', 'dropped')), key=lambda r: r.get('seq', 0)):
        item = {k: row[k] for k in ('id', 'description', 'packages', 'kind', 'executor', 'model',
                                    'decision', 'cli_directory', 'noted') if row.get(k) is not None}
        item['started'] = row.get('started_at') or row.get('claimed_at')
        if row['state'] in FINISHED:
            result = row.get('result') or {}
            item.update(done=row['finished_at'], outcome=result.get('status') or row['state'],
                        note=result.get('summary', row.get('note', '')))
        rows.append(item)
    return rows


LEDGER_FIELDS = frozenset(('state', 'seq', 'priority', 'queued_at', 'claimed_at', 'started_at', 'finished_at',
                           'result', 'event', 'attempt', 'log'))


def queue_view(tx):
    """agent-queue.json as the old readers expect it."""
    return [{k: v for k, v in row.items() if k not in LEDGER_FIELDS} | {'queued': row['queued_at']}
            for row in queued(tx)]
