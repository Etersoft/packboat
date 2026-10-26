#!/usr/bin/python3
"""Build the job ledger (board_ledger.py) from the old dispatcher files and report what does not agree.

  board-ledger-migrate.py [--queue DIR]                       dry run: counts and discrepancies
  board-ledger-migrate.py --apply --to DIR [--store json|sqlite]   also write the ledger into DIR
  board-ledger-migrate.py --switch [--queue DIR]              move the live queue to the ledger (stage 2)

Sources: agent-queue.json, agents.json, evidence/cli-jobs/*/{job,state,receipt}.json,
evidence/event-execution/receipts/*.json, queue-health.json, queue-owner.json. Nothing in the
queue directory is changed; --to must be another directory. Exit code 1 when there are discrepancies.

--switch (stage 2 of docs/design/2026-10-26-job-ledger.md): with the dispatcher stopped and no
ledger yet, it refuses on any discrepancy, keeps agents.json and agent-queue.json as
*.before-ledger, writes the jobs into the configured store (events and the queue pause stay in
their files until stage 3), archives jobs finished more than a day ago, publishes the old files
and checks that the running and queued jobs are the same as before.
"""

import argparse
import fcntl
import json
import shutil
import sys
from collections import Counter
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

    def receipts(self):
        directory = self.queue / 'evidence/event-execution/receipts'
        diagnostics = Counter(p.name.split('-')[2] for p in (self.queue / 'evidence/cli-jobs').glob('event-diagnose-*'))
        for path in sorted(directory.glob('*.json')):
            record = read(path)
            sha, event = record['sha256'], record.get('event', {})
            triage = record.get('triage') or {}
            attempts = [a.get('job_id') for a in record.get('prior_attempts', []) if a.get('job_id')]
            for ident in attempts:
                if ident not in self.jobs:
                    self.problem(f'event {record["line"]}: earlier attempt {ident} unknown to the job files')
            # A receipt names its job ID before any launch; an ID that never started is no attempt.
            current = record.get('job_id')
            if current and (current in self.jobs or record['status'] in LIVE_RECEIPT):
                attempts.append(current)
            linked = sorted(p.name for p in (self.queue / 'evidence/cli-jobs').glob(f'event-diagnose-{sha[:24]}-*'))
            status = record['status']
            if status in LIVE_RECEIPT:
                job = self.jobs.get(record['job_id'])
                state = 'running' if job and job['state'] in ('queued',) + tuple(ledger.ACTIVE) else 'open'
                if not job and status != 'intent':
                    self.problem(f'event {record["line"]}: receipt {status} for {record["job_id"]}, no such job')
            elif status in ('done', 'linked'):
                state = status
            elif triage.get('status') == 'question':
                state = 'waiting-human'
            elif triage.get('status') == 'deferred':
                state = 'deferred'
            elif 'No authorized deterministic handler' in str(record.get('reason', '')):
                state = 'blocked'
            else:
                state = 'open'
            answers = sorted({ident for item in [triage, *record.get('diagnostic_history', [])]
                              for ident in (item.get('decision_id'), (item.get('answer') or {}).get('id')) if ident})
            spent = diagnostics.get(sha[:24], 0)
            resumes = record.get('automatic_resumes', 1 if record.get('auto_resumed') else 0)
            row = {'sha': sha, 'line': record.get('line'), 'kind': event.get('kind'), 'package': event.get('package'),
                   'event': event, 'state': state, 'jobs': attempts + linked, 'answers': answers,
                   'budget': {'diagnostics': spent, 'resumes': resumes,
                              'granted': max(0, record.get('diagnostic_budget', 0) - ledger.MAX_DIAGNOSTICS)},
                   'reason': str(record.get('reason', ''))[:600], 'decision_id': triage.get('decision_id'),
                   'log': [{'migrated': path.name, 'receipt_status': status, 'triage_status': triage.get('status'),
                            'history_entries': len(record.get('diagnostic_history', []))}]}
            if status in LIVE_RECEIPT:
                row['contract'] = record.get('contract')
            for ident in attempts + linked:
                if ident in self.jobs:
                    self.jobs[ident].setdefault('event', sha)
            self.events[sha] = row

    def gate(self):
        health = read(self.queue / 'queue-health.json', {})
        state = {k: health[k] for k in ('paused', 'reason', 'decision_id', 'categories', 'manual', 'resumed',
                                        'resumed_jobs', 'coordinator_intervention', 'automatic_resume') if k in health}
        state['paused'] = bool(health.get('paused'))
        state['held'] = list(health.get('jobs', {}))
        if state['paused']:
            for ident in state['held']:
                if ident not in self.jobs:
                    self.problem(f'queue pause holds {ident}, unknown to the job files')
        return state

    def build(self):
        self.cli_jobs()
        self.agents()
        self.queued()
        self.receipts()
        gate = self.gate()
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
        for row in self.events.values():
            ledger.check_event(row)
        return {'jobs': order, 'events': list(self.events.values()),
                'meta': {'gate': gate, 'owner': owner, 'seq': len(order)}}


def report(migration, built):
    jobs = Counter(r['state'] for r in built['jobs'])
    events = Counter(r['state'] for r in built['events'])
    executors = Counter(r['executor'] for r in built['jobs'])
    print('jobs:  ', len(built['jobs']), dict(sorted(jobs.items())), dict(executors))
    print('events:', len(built['events']), dict(sorted(events.items())))
    gate = built['meta']['gate']
    print('gate:   paused' if gate['paused'] else 'gate:   open', '| owner:', built['meta']['owner'])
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
        for row in built['events']:
            tx.put_event(row)
        for key, value in built['meta'].items():
            tx.set_meta(key, value)
    return store.path


def switch(queue, migration, built):
    store = board_ledger_store.open_store(queue)
    if store.path.exists():
        raise SystemExit(f'{store.path} exists: the queue is already on the ledger')
    if migration.problems:
        raise SystemExit('discrepancies above: resolve them before the switch')
    service = queue / 'evidence/dispatcher-service'
    service.mkdir(parents=True, exist_ok=True)
    with (service / 'service.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit('stop the dispatcher first: systemctl --user stop packboat-dispatcher') from None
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


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--queue', type=Path)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--to', type=Path)
    parser.add_argument('--store', choices=sorted(board_ledger_store.BACKENDS), default='json')
    parser.add_argument('--switch', action='store_true')
    args = parser.parse_args()
    queue = (args.queue or settings.require_queue()).resolve()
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
