#!/usr/bin/python3
"""Build the job ledger (board_ledger.py) from the old dispatcher files and report what does not agree.

  board-ledger-migrate.py [--queue DIR]                       dry run: counts and discrepancies
  board-ledger-migrate.py --apply --to DIR [--store json|sqlite]   also write the ledger into DIR
  board-ledger-migrate.py --switch [--queue DIR]              move the live queue to the ledger (stage 2)
  board-ledger-migrate.py --events [--apply] [--queue DIR]    move events and the queue pause (stage 3)

Sources: agent-queue.json, agents.json, evidence/cli-jobs/*/{job,state,receipt}.json,
queue-owner.json. Nothing in the queue directory is changed; --to must be another directory.
Exit code 1 when there are discrepancies.

--switch (stage 2 of docs/design/2026-10-26-job-ledger.md): with the dispatcher stopped and no
ledger yet, it refuses on any discrepancy, keeps agents.json and agent-queue.json as
*.before-ledger, writes the jobs into the configured store (events and the queue pause stay in
their files until stage 3), archives jobs finished more than a day ago, publishes the old files
and checks that the running and queued jobs are the same as before.

--events (stage 3): the receipts of evidence/event-execution/receipts become ledger events in the
states of board_event_execution, queue-health.json becomes the ledger gate (kept as
queue-health.json.before-ledger; the receipts stay as an archive). Without --apply it only prints
the result; --apply needs the dispatcher stopped.
"""

import argparse
import fcntl
import json
import shutil
import sys
from collections import Counter
from contextlib import contextmanager, nullcontext
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import board_ledger as ledger  # noqa: E402
import board_ledger_store  # noqa: E402
import settings  # noqa: E402

FINISHED_STATUS = {'done': 'done', 'needs-input': 'needs-input', 'blocked': 'blocked', 'failed': 'failed'}
LIVE_RECEIPT = {'intent', 'queued', 'running', 'reserved'}


def read(path, default=None):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return default
    except ValueError as error:
        raise SystemExit(f'{path}: unreadable: {error}')


class Migration:
    def __init__(self, queue):
        self.queue = queue
        self.jobs = {}
        self.events = {}
        self.problems = []

    def problem(self, text):
        self.problems.append(text)

    def cli_jobs(self):
        for directory in sorted((self.queue / 'evidence/cli-jobs').iterdir()):
            job = read(directory / 'job.json')
            if job is None:
                self.problem(f'{directory.name}: job directory without job.json')
                continue
            state = read(directory / 'state.json', {})
            worker = read(directory / 'worker.json', {})
            row = {k: job[k] for k in ('id', 'description', 'packages', 'kind', 'model', 'decision',
                                       'resumed_from', 'snapshot_sha256') if job.get(k) is not None}
            row.update(executor='codex-cli', cli_directory=str(directory), queued_at=job.get('queued') or state.get('started'),
                       claimed_at=state.get('started'), started_at=worker.get('started') or state.get('started'))
            status = state.get('status')
            if state.get('finished') and status in FINISHED_STATUS:
                row.update(state=FINISHED_STATUS[status], finished_at=state['finished'],
                           result=ledger.brief({k: state.get(k) for k in ('status', 'summary', 'next_action', 'exit_code')}))
            elif status in ('running', 'interrupted'):
                row['state'] = 'running'
            elif status == 'claimed':
                row['state'] = 'claimed'
            else:
                self.problem(f'{directory.name}: unknown worker state {status!r}')
                continue
            if row['state'] in ledger.ACTIVE:
                row.update(contract=job.get('contract'), role_text=job.get('role_text'))
            if row['id'] != directory.name:
                self.problem(f'{directory.name}: job.json id is {row["id"]}')
            self.jobs[directory.name] = row

    def agents(self):
        for item in read(self.queue / 'agents.json', []):
            ident = item['id']
            row = self.jobs.get(ident)
            if row:
                if item.get('done') and row['state'] in ledger.ACTIVE:
                    self.problem(f'{ident}: agents.json done ({item.get("outcome")}) but worker state is {row["state"]}')
                elif not item.get('done') and row['state'] in ledger.FINISHED:
                    self.problem(f'{ident}: worker finished ({row["state"]}) but agents.json still running')
                elif item.get('done') and item.get('outcome') != row.get('result', {}).get('status'):
                    self.problem(f'{ident}: outcome {item.get("outcome")} in agents.json, {row["state"]} in state.json')
                row.update({k: item[k] for k in ('decision', 'noted') if item.get(k)})
                continue
            if item.get('executor') == 'codex-cli':
                self.problem(f'{ident}: codex-cli row in agents.json without a job directory')
            row = {k: item[k] for k in ('id', 'description', 'packages', 'kind', 'model', 'decision', 'noted')
                   if item.get(k) is not None}
            row.update(executor='claude-session', started_at=item.get('started'), claimed_at=item.get('started'))
            if item.get('done'):
                outcome = item.get('outcome') or 'done'
                row.update(state=FINISHED_STATUS.get(outcome, 'done'), finished_at=item['done'],
                           result=ledger.brief({'status': outcome, 'summary': item.get('note', '')}))
            else:
                row['state'] = 'running'
            self.jobs[ident] = row

    def queued(self):
        for item in read(self.queue / 'agent-queue.json', []):
            ident = item['id']
            if ident in self.jobs:
                self.problem(f'{ident}: in agent-queue.json and already {self.jobs[ident]["state"]}')
                continue
            row = {k: v for k, v in item.items() if k != 'queued'}
            row.update(state='queued', queued_at=item.get('queued'), executor=item.get('executor') or 'codex-cli')
            if row['executor'] not in ledger.EXECUTORS:
                row['executor'] = 'codex-cli'
            self.jobs[ident] = row

    def build(self):
        self.cli_jobs()
        self.agents()
        self.queued()
        owner = read(self.queue / 'queue-owner.json', {'owner': 'dispatcher'}).get('owner', 'dispatcher')
        order = sorted(self.jobs.values(), key=lambda r: (r.get('queued_at') or r.get('started_at') or '', r['id']))
        for seq, row in enumerate(order, 1):
            row['seq'] = seq
            row.setdefault('priority', 0)
            row.setdefault('packages', [])
            try:
                ledger.check_job(row)
            except ValueError as error:
                self.problem(str(error))
        return {'jobs': order, 'meta': {'owner': owner, 'seq': len(order)}}


def report(migration, built):
    jobs = Counter(r['state'] for r in built['jobs'])
    executors = Counter(r['executor'] for r in built['jobs'])
    print('jobs:  ', len(built['jobs']), dict(sorted(jobs.items())), dict(executors))
    print('owner: ', built['meta']['owner'])
    size = len(json.dumps(built, ensure_ascii=False))
    print(f'ledger: {size / 1024:.0f} KiB as JSON')
    print(f'discrepancies: {len(migration.problems)}')
    for text in migration.problems:
        print('  -', text)


def write(built, directory, name):
    store = board_ledger_store.open_store(directory, name)
    with store.transaction() as tx:
        for row in built['jobs']:
            tx.put_job(row)
        for key, value in built['meta'].items():
            tx.set_meta(key, value)
    return store.path


@contextmanager
def dispatcher_stopped(queue):
    service = queue / 'evidence/dispatcher-service'
    service.mkdir(parents=True, exist_ok=True)
    with (service / 'service.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit('stop the dispatcher first: systemctl --user stop packboat-dispatcher') from None
        yield


def switch(queue, migration, built):
    store = board_ledger_store.open_store(queue)
    if store.path.exists():
        raise SystemExit(f'{store.path} exists: the queue is already on the ledger')
    if migration.problems:
        raise SystemExit('discrepancies above: resolve them before the switch')
    with dispatcher_stopped(queue):
        before = {}
        for name in ('agents.json', 'agent-queue.json'):
            path = queue / name
            rows = read(path, [])
            before[name] = rows
            if path.exists():
                shutil.copy2(path, path.with_name(name + '.before-ledger'))
        with store.transaction() as tx:
            for row in built['jobs']:
                tx.put_job(row)
            tx.set_meta('seq', built['meta']['seq'])
            moved = ledger.archive(tx, queue)
        ledger.publish(queue, store)
    running = sorted(r['id'] for r in before['agents.json'] if not r.get('done'))
    waiting = [r['id'] for r in before['agent-queue.json']]
    with store.snapshot() as view:
        now_running = sorted(r['id'] for r in ledger.running(view))
        now_waiting = [r['id'] for r in ledger.queued(view)]
    print(f'switched: {store.path}; {moved} finished jobs archived')
    print('running:', running, '->', now_running)
    print('queued: ', waiting, '->', now_waiting)
    if running != now_running or waiting != now_waiting:
        raise SystemExit('MISMATCH after the switch: compare *.before-ledger with the published files')


UNHANDLED = 'No authorized deterministic handler'
KEEP_IDS = 20  # job IDs and answers kept per event: the receipts stay as the archive


def event_row(record, jobs, decisions, diagnostics):
    """A ledger event (board_event_execution states) from an old execution receipt."""
    sha, event, status = record['sha256'], record.get('event', {}), record['status']
    triage = record.get('triage') or {}
    contract = record.get('contract') or {}
    current = record.get('job_id')
    known = [a['job_id'] for a in record.get('prior_attempts', []) if a.get('job_id') in jobs]
    ids = list(dict.fromkeys(diagnostics + known + ([current] if current in jobs else [])))[-KEEP_IDS:]
    step = 'resume' if str(current).startswith(('event-resume-', 'resume-')) else 'exec'
    reason = str(record.get('reason') or '')
    fields = {}
    if status in ('done', 'linked'):
        state = status
    elif status in LIVE_RECEIPT:
        state = 'running' if current in jobs else 'open'
    elif triage.get('status') == 'question' and triage.get('decision_id'):
        state = 'waiting-human'
        ident = triage['decision_id']
        kind = ('scope' if triage.get('kind') == 'scope' or ident.startswith('rework-scope-')
                else 'branch-plan' if ident.startswith('branch-plan-')
                else 'blocker' if triage.get('managed') or ident.startswith('blocker-') else 'worker')
        fields.update(decision_id=triage['decision_id'], asked_kind=kind)
    elif triage.get('status') == 'deferred':
        state = 'deferred'
    elif UNHANDLED in reason and not contract:
        state = 'session'
    else:  # stopped inside the old repair machinery: the main session decides
        state = 'repair'
        reason = str((triage.get('diagnosis') or {}).get('reason') or reason or 'stopped by the old executor')
    if state == 'running' and ids and ids[-1] != current:
        ids.append(current)
    if state == 'running' and not ids:
        state = 'open'
    answers = sorted({i for item in [triage, *record.get('diagnostic_history', [])] if isinstance(item, dict)
                      for i in (item.get('decision_id'), (item.get('answer') or {}).get('id')) if i})
    answers = [a for a in answers if a != fields.get('decision_id')][-KEEP_IDS:]
    choice = (record.get('source_override') or {}).get('package') or (
        decisions.get(record.get('scope_decision') or '', {}).get('answer'))
    diagnosis = triage.get('diagnosis') or {}
    row = ledger.new_event(sha, line=record.get('line'), event=event, kind=event.get('kind'),
                           package=event.get('package'), task=event.get('task'), state=state, jobs=ids,
                           budget={'diagnostics': min(len(diagnostics), ledger.MAX_DIAGNOSTICS),
                                   'resumes': min(record.get('automatic_resumes', 1 if record.get('auto_resumed') else 0),
                                                  ledger.MAX_AUTOMATIC_RESUMES)},
                           answers=answers, reason=reason[:600], step=step, packages=contract.get('packages', []),
                           prerequisite_task=contract.get('prerequisite_task'), **fields)
    if record.get('links'):
        row['links'] = record['links']
    if choice:
        row['package_choice'] = choice
    if diagnosis.get('reason'):
        row['diagnosis'] = {'safe_to_resume': bool(diagnosis.get('safe_to_resume')),
                            'owner': diagnosis.get('intervention_owner', 'internal'),
                            'reason': str(diagnosis['reason'])[:600],
                            'intervention': str(diagnosis.get('intervention') or '')[:600]}
    row['log'] = [{'migrated': 'receipt', 'receipt_status': status, 'triage_status': triage.get('status'),
                   'history_entries': len(record.get('diagnostic_history', [])),
                   'attempts': len(record.get('prior_attempts', [])), 'at': ledger.now()}]
    return ledger.check_event(row)


def gate_state(health):
    """queue-health.json as the ledger gate (board_queue_health keeps the same fields)."""
    gate = dict(health) if isinstance(health, dict) else {}
    gate['paused'] = bool(gate.get('paused'))
    gate['jobs'] = {k: {f: v for f, v in job.items() if f != 'input_snapshots'}
                    for k, job in gate.get('jobs', {}).items()}
    gate['resumed_jobs'] = dict(list(gate.get('resumed_jobs', {}).items())[-200:])
    return gate


def move_events(queue, apply=False):
    receipts = sorted((queue / 'evidence/event-execution/receipts').glob('*.json'))
    decisions = {d.get('id'): d for d in read(queue / 'review-board.json', {}).get('decisions', [])}
    health = read(queue / 'queue-health.json', {})
    store = board_ledger_store.open_store(queue)
    with dispatcher_stopped(queue) if apply else nullcontext():
        with (ledger.ledger(queue, store) if apply else ledger.snapshot(queue, store)) as tx:
            if tx.meta('events_migrated'):
                raise SystemExit('events are already on the ledger')
            known = {r['id'] for r in tx.jobs()} | {r['id'] for r in ledger.archived(queue)}
            known |= {p.name for p in (queue / 'evidence/cli-jobs').iterdir()} if (queue / 'evidence/cli-jobs').is_dir() else set()
            rows = []
            for path in receipts:
                record = read(path)
                diagnostics = sorted(p.name for p in (queue / 'evidence/cli-jobs').glob(f'event-diagnose-{record["sha256"][:24]}-*'))
                rows.append(event_row(record, known, decisions, diagnostics))
            gate = gate_state(health)
            print('events:', len(rows), dict(sorted(Counter(r['state'] for r in rows).items())))
            for row in rows:
                if row['state'] not in ('done', 'linked'):
                    print(f"  {row['line']:>5} {row['kind']:<18} {row['state']:<14} {row.get('decision_id') or ''} "
                          f"{(row['jobs'] or [''])[-1]} {row['reason'][:90]!r}")
            print('gate:', 'paused' if gate['paused'] else 'open', f'({len(gate["jobs"])} held)')
            if not apply:
                return rows
            for row in rows:
                tx.put_event(row)
                for ident in row['jobs']:
                    job = tx.job(ident)
                    if job and not job.get('event'):
                        tx.put_job(dict(job, event=row['sha']))
            tx.set_meta('gate', gate)
            tx.set_meta('events_migrated', ledger.now())
        if (queue / 'queue-health.json').exists():
            (queue / 'queue-health.json').rename(queue / 'queue-health.json.before-ledger')
    print('moved: events and the queue gate are on the ledger')
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--queue', type=Path)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--to', type=Path)
    parser.add_argument('--store', choices=sorted(board_ledger_store.BACKENDS), default='json')
    parser.add_argument('--switch', action='store_true')
    parser.add_argument('--events', action='store_true')
    args = parser.parse_args()
    queue = (args.queue or settings.require_queue()).resolve()
    if args.events:
        move_events(queue, args.apply)
        return 0
    migration = Migration(queue)
    built = migration.build()
    report(migration, built)
    if args.switch:
        switch(queue, migration, built)
        return 0
    if args.apply:
        if not args.to or args.to.resolve() == queue:
            parser.error('--apply needs --to, a directory other than the queue')
        print('written:', write(built, args.to.resolve(), args.store))
    return 1 if migration.problems else 0


if __name__ == '__main__':
    sys.exit(main())
