"""The single job ledger of the board dispatcher (docs/design/2026-10-26-job-ledger.md).

Jobs, board events and the queue gate live in one store (board_ledger_store, LEDGER_STORE);
every change is one transaction, so a job is never half in the queue and half running.

  with ledger(QUEUE) as tx: ...                 exclusive transaction (snapshot(QUEUE) to read)
  enqueue(tx, row, first=False)                 a new job, state queued
  register(tx, row)                             a job already running outside the queue (session agent)
  claim(tx, limit, ready=None, ident=None, executor='codex-cli')   the next job that may start -> claimed
  transition(tx, ident, frm, to, **fields)      the only state change; repeating it is a no-op
  gate(tx)                                      the queue gate (board_queue_health owns its changes)
  new_event / move / attach / spend / grant / save_event          events and their budget
  update_job(tx, ident, **fields)               fields other than the state (note, noted, stale, decision)
  queued(tx), running(tx), busy_packages(tx)    views
  agent_rows(QUEUE), queue_rows(QUEUE)          readers: started and waiting jobs in the shape of the
                                                old agents.json and agent-queue.json rows

ledger(QUEUE) hourly moves jobs finished more than a day ago to QUEUE/jobs-archive-YYYY-MM.jsonl.

Job states: queued -> claimed -> running -> done | needs-input | blocked | failed, plus dropped
(removed from the queue), lost (no completion receipt) and failed straight from claimed (launch
failed). Events (board_event_execution): open (a job is due), running, waiting-human (a board
question), waiting-gpg (the submission waits for the signing passphrase in gpg-agent: gpg_cache.py),
repair (the main session fixes the automation), deferred, done, linked, session (no handler: the main
session's, by the board-events.py cursor).
"""

import json
import re
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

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
EVENT_STATES = ('open', 'running', 'waiting-human', 'waiting-gpg', 'repair', 'deferred', 'done', 'linked', 'session')
EXECUTORS = ('codex-cli', 'claude-session')
# Unattended work per event (board_event_execution): each human answer grants one more diagnostic.
MAX_DIAGNOSTICS = 1
MAX_AUTOMATIC_RESUMES = 1
LOG_LIMIT = 50
KEEP_FINISHED = timedelta(days=1)  # older finished jobs live in the monthly archive
ARCHIVE_EVERY = timedelta(hours=1)
# Launch inputs a finished dispatcher job no longer needs: they stay in its cli-jobs/ID/job.json
# (a session agent has no such file: its prompt stays in its row).
HEAVY = ('contract', 'role_text', 'prompt', 'input_snapshots')
HIDDEN = ('contract', 'role_text', 'input_snapshots')  # not shown in agent rows
RESULT_TEXT = 600  # the full summary and next action stay in cli-jobs/ID/result.json
ACTION_TEXT = 4000  # a diagnosis is JSON in next_action; a session job has no result.json


class TransitionError(ValueError):
    pass


def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def migrated(directory, store):
    """Refuse to work on a queue whose old files were never moved into a ledger: it would look
    empty and lose them (board-ledger-migrate.py --switch moves them)."""
    if directory and not store.path.exists() and any(
            (Path(directory) / name).exists() for name in ('agents.json', 'agent-queue.json')):
        raise board_ledger_store.LedgerCorrupt(f'{directory}: queue not migrated to the job ledger yet')


@contextmanager
def ledger(directory, store=None):
    store = store or board_ledger_store.open_store(directory)
    migrated(directory, store)
    with store.transaction() as tx:
        yield tx
        last = stamp(tx.meta('archived_at'))
        due = directory and tx.dirty and (last is None or last < datetime.now(timezone.utc) - ARCHIVE_EVERY)
        if due:
            archive(tx, Path(directory))


def stamp(value):
    """An aware datetime, or None when VALUE is not a time."""
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def archive_path(directory, row):
    return directory / f'jobs-archive-{row["finished_at"][:7]}.jsonl'


def retire(tx, directory, row):
    """Move a finished job to the monthly archive (appended before the ledger commit: a crash
    leaves at most a duplicate line, which readers of the archive skip by id)."""
    with open(archive_path(directory, row), 'a') as stream:
        stream.write(json.dumps(row, ensure_ascii=False) + '\n')
    tx.delete_job(row['id'])


def archive(tx, directory, now_=None):
    limit = (now_ or datetime.now(timezone.utc)) - KEEP_FINISHED
    moved = 0
    for row in tx.jobs():
        finished = stamp(row.get('finished_at')) if row['state'] in FINISHED else None
        if finished and finished < limit:  # an undated job stays
            retire(tx, directory, row)
            moved += 1
    tx.set_meta('archived_at', now())
    return moved


def archived(directory):
    """Archived jobs, newest month first, each id once (the latest line wins)."""
    rows = {}
    for path in sorted(Path(directory).glob('jobs-archive-*.jsonl')):
        for line in path.read_text().splitlines():
            if line.strip():
                row = json.loads(line)
                rows[row['id']] = row
    return list(rows.values())


@contextmanager
def snapshot(directory, store=None):
    store = store or board_ledger_store.open_store(directory)
    migrated(directory, store)
    with store.snapshot() as view:
        yield view


def check_job(row):
    if not isinstance(row.get('id'), str) or not row['id']:
        raise ValueError('job without id')
    if row.get('state') not in JOB_STATES:
        raise ValueError(f'job {row["id"]}: unknown state {row.get("state")!r}')
    # A queued job may wait for whichever consumer owns the queue (dispatcher or session).
    if row.get('executor') not in EXECUTORS and not (row['state'] in ('queued', 'dropped') and row.get('executor') is None):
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
    old = tx.job(row['id'])
    if old and old['state'] != 'dropped':  # a dropped job may be queued again (decision waits)
        raise TransitionError(f'job {row["id"]} already exists ({old["state"]})')
    row = {k: v for k, v in row.items() if k != 'queued'}
    row.update(state='queued', queued_at=row.get('queued_at') or now(), seq=next_seq(tx),
               priority=top_priority(tx) + 1 if first else row.get('priority', 0))
    tx.put_job(check_job(row))
    return row


def top_priority(tx):
    return max((r.get('priority', 0) for r in tx.jobs(state='queued')), default=0)


def reuse(tx, directory, ident):
    """Free IDENT for a new job: a finished one goes to the archive, a running session agent that
    is registered again was lost. Queued and dispatcher jobs are never replaced."""
    row = tx.job(ident)
    if row is None:
        return
    if row['state'] == 'running' and row.get('executor') == 'claude-session':
        row = transition(tx, ident, 'running', 'lost', result={'status': 'lost', 'summary': 'registered again'})
    if row['state'] not in FINISHED:
        raise TransitionError(f'job {ident} is {row["state"]}')
    retire(tx, Path(directory), row)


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
        for name in HEAVY if row.get('cli_directory') else ():
            row.pop(name, None)
    tx.put_job(check_job(row))
    return row


def brief(result):
    return {k: (v[:ACTION_TEXT if k == 'next_action' else RESULT_TEXT] if isinstance(v, str) else v)
            for k, v in result.items()}


EDITABLE = frozenset(('note', 'noted', 'stale', 'decision', 'description', 'bumped', 'priority'))


def update_job(tx, ident, **fields):
    row = tx.job(ident)
    if row is None:
        raise TransitionError(f'no job {ident}')
    unknown = set(fields) - EDITABLE
    if unknown:
        raise ValueError(f'job {ident}: {", ".join(sorted(unknown))} change only through a transition')
    for name, value in fields.items():
        if value is None:
            row.pop(name, None)
        else:
            row[name] = value
    tx.put_job(row)
    return row


CVE = re.compile(r'\bCVE-\d{4}-\d{4,}\b')


SECURITY_WORD = re.compile(r'\bsecurity\b|безопасност', re.I)


def security(row):
    """A job about a vulnerability: a CVE id in its description or prompt, or «security» in the description
    (a security release without CVE ids yet: roundcube 1.7.6, certbot 5.10.0)."""
    description = str(row.get('description') or '')
    return bool(CVE.search(description) or CVE.search(str(row.get('prompt') or '')) or SECURITY_WORD.search(description))


_PRIORITY_CACHE = {}


def priority_packages():
    """Packages of the groups marked "priority": true in package-groups.json: the projects the user made
    priority (lav 2026-11-29: GitLab must not be overtaken by less important jobs). Re-read on change of
    the file, the dispatcher runs for days."""
    try:
        import package_groups
        path = package_groups.path()
        mtime = path.stat().st_mtime
    except Exception:  # no groups file, no settings: no priority projects
        return frozenset()
    if _PRIORITY_CACHE.get('mtime') != mtime:
        try:
            data = json.loads(path.read_text()).get('groups', {})
        except (OSError, ValueError):
            data = {}
        _PRIORITY_CACHE.update(mtime=mtime, packages=frozenset(
            p for g in data.values() if g.get('priority') for p in g.get('order', []) + g.get('optional', [])))
    return _PRIORITY_CACHE['packages']


def queued(tx):
    """Waiting jobs in the order they are taken: security fixes (a CVE id in the job) first, before any other
    job even one put to the head with --first (lav 2026-11-12: «пакеты с CVE были в очереди первыми»);
    then jobs of priority projects (groups with "priority": true), then priority, then the order of arrival."""
    urgent = priority_packages()
    return sorted(tx.jobs(state='queued'), key=lambda r: (
        not security(r), not urgent.intersection(r.get('packages') or []), -r.get('priority', 0), r.get('seq', 0)))


def running(tx):
    return [r for r in tx.jobs() if r['state'] in ACTIVE]


def busy_packages(tx):
    return {p for r in running(tx) for p in r.get('packages', [])}


def gate(tx):
    return tx.meta('gate', {'paused': False})


def claim(tx, limit, ready=None, ident=None, executor='codex-cli'):
    """The next queued job allowed to start, moved to claimed by EXECUTOR; None when nothing may start."""
    if gate(tx).get('paused') or len(running(tx)) >= limit:
        return None
    busy = busy_packages(tx)
    for row in queued(tx):
        if ident and row['id'] != ident:
            continue
        if busy.intersection(row.get('packages', [])) or (ready and not ready(row)):
            continue
        return transition(tx, row['id'], 'queued', 'claimed', executor=executor)
    return None


def log(row, entry):
    row['log'] = (row.get('log', []) + [dict(entry, at=now())])[-LOG_LIMIT:]


# Events are changed as rows: read tx.event(sha), change it with these, then save_event(tx, row).

def new_event(sha, **fields):
    row = dict(fields, sha=sha, state=fields.get('state', 'open'), jobs=fields.get('jobs', []),
               budget={'diagnostics': 0, 'resumes': 0, 'granted': 0, **fields.get('budget', {})},
               answers=fields.get('answers', []))
    log(row, {'state': row['state']})
    return check_event(row)


def move(row, state, **fields):
    row.update(fields, state=state)
    log(row, {'state': state, **{k: v for k, v in fields.items() if k in ('reason', 'decision_id', 'step')}})
    return check_event(row)


def attach(row, job, step):
    """JOB now works on the event (its exec, diagnostic or resume)."""
    row['jobs'].append(job)
    row['step'] = step
    log(row, {'job': job, 'step': step})
    return move(row, 'running')


def can_diagnose(row):
    budget = row['budget']
    return budget['diagnostics'] < MAX_DIAGNOSTICS + budget['granted']


def can_resume(row):
    return row['budget']['resumes'] < MAX_AUTOMATIC_RESUMES


def spend(row, kind):
    """Count one unattended diagnostic or resume of the event."""
    if kind not in ('diagnostics', 'resumes'):
        raise ValueError(kind)
    if not (can_diagnose(row) if kind == 'diagnostics' else can_resume(row)):
        raise TransitionError(f'event {row["sha"][:12]}: {kind} budget spent')
    row['budget'][kind] += 1
    log(row, {'spent': kind})


def grant(row, answer_id):
    """A human answer on the board buys one more diagnostic, once per answer."""
    if answer_id in row['answers']:
        return False  # an answer is consumed once: it is never adopted again
    row['answers'].append(answer_id)
    row['budget']['granted'] += 1
    log(row, {'answer': answer_id})
    return True


def save_event(tx, row):
    tx.put_event(check_event(row))
    return row


LEDGER_FIELDS = frozenset(('state', 'seq', 'priority', 'queued_at', 'claimed_at', 'started_at', 'finished_at',
                           'result', 'event', 'attempt', 'log'))


def agents_view(tx):
    """Every started job in the ledger as the old agents.json rows, oldest first."""
    return [agent_row(row) for row in sorted((r for r in tx.jobs() if r['state'] not in ('queued', 'dropped')),
                                             key=lambda r: r.get('seq', 0))]


def agent_row(row):
    hidden = HIDDEN if row.get('cli_directory') else ()  # a session agent's row is its only evidence
    item = {k: v for k, v in row.items() if k not in LEDGER_FIELDS and k not in hidden}
    if row.get('queued_at'):
        item['queued'] = row['queued_at']
    started = row.get('started_at') or row.get('claimed_at')
    if started:
        item['started'] = started
    if row['state'] in FINISHED:
        result = row.get('result') or {}
        item.update(done=row['finished_at'], note=result.get('summary') or row.get('note', ''))
        if result.get('status'):  # a session agent's completion reports no verified outcome
            item['outcome'] = result['status']
    return item


def legacy_queue_row(row):
    """A queued job as the launchers know it (no ledger bookkeeping)."""
    return {k: v for k, v in row.items() if k not in LEDGER_FIELDS} | {'queued': row['queued_at']}


def queue_view(tx):
    """Waiting jobs as the old agent-queue.json rows."""
    return [legacy_queue_row(row) for row in queued(tx)]


def agent_rows(directory):
    """Started jobs (running, and finished within a day) as the old agents.json rows."""
    with snapshot(directory) as view:
        return agents_view(view)


def history_rows(directory):
    """Every started job ever, the archived ones too, as agent rows (the agent history page)."""
    with snapshot(directory) as view:
        live = agents_view(view)
    ids = {row['id'] for row in live}
    return [agent_row(row) for row in archived(directory)
            if row['id'] not in ids and row['state'] not in ('queued', 'dropped')] + live


def queue_rows(directory):
    """Waiting jobs, in the order they are taken, as the old agent-queue.json rows."""
    with snapshot(directory) as view:
        return queue_view(view)
