#!/usr/bin/python3
"""Background agents on the review board (block "В работе") and the queue of agents waiting for a place.

Usage:
  board-agents.py start ID --description TEXT [--package P ...] [--kind update|review|upstream|...] [--force]
  board-agents.py note ID TEXT
  board-agents.py done ID [--outcome done|needs-input|blocked|failed] [--next-action TEXT] [--summary TEXT] [--next]
                                             mark finished; --outcome: the verified result of a queued
                                             contract job (an event waits for it); --next also prints the
                                             agents to start now
  board-agents.py list                       running agents
  board-agents.py slots                      free places: AGENT_CONCURRENCY minus running agents
  board-agents.py enqueue ID --description TEXT --prompt-file F [--package P ...] [--kind K] [--continue JOB]
                          (a --package job for the dispatcher needs --type update/build: general-purpose has no network)
                          [--model sonnet|opus|haiku] [--type update|build|general-purpose|...]
                          [--first]          put an agent job into the queue (the prompt is stored in it);
                                             --first: to the head (direct requests of the user);
                                             --kind research and review are refused while the dispatcher owns the
                                             queue: they go to a main-session agent (start + Agent)
  board-agents.py owner [dispatcher|agent]   inspect owner; change only after service/workers stop
  board-agents.py next [--json]              agent mode: take queued jobs for the free places (FIFO; research/review
                                             kinds always), register them as started and print them:
                                             the session launches each (Agent tool) with the printed
                                             model/type/prompt - nothing to decide, nothing to wait for
  board-agents.py queue                      the jobs still waiting
  board-agents.py stale [--report] [--json]  running agents with no sign of life for AGENT_STALE_MINUTES
                                             (default 90): start or explicit `note`; package file mtimes
                                             are only work evidence; --report marks them and writes an
                                             agent-stale event once (the board runs it every 10 min) —
                                             the session checks the agent and restarts a dead one
  (every command takes [--queue UPDATE_QUEUE])

start refuses (exit code 4) when AGENT_CONCURRENCY agents already run, unless --kind review|research
(no hasher builds) or --force. Agents are not processes the board can see, so the session registers them
here and marks them done when the report arrives (done --next hands out the next queued jobs).
State: the job ledger (bin/board_ledger.py); readers take board_ledger.agent_rows/queue_rows.
"""

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'bin'))
import board_ledger  # noqa: E402
import hostload  # noqa: E402
import settings  # noqa: E402
import board_queue  # noqa: E402
import board_queue_health  # noqa: E402
import board_store  # noqa: E402

FREE_KINDS = ('review', 'research')  # no hasher builds: not counted against AGENT_CONCURRENCY


def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def limit():
    return int(settings.get('AGENT_CONCURRENCY') or 4)


def busy_host():
    """Why the host can't take one more building agent now ('' when it can): bin/hostload.py."""
    return hostload.busy()


def running(agents):
    """Agents that take a place of AGENT_CONCURRENCY: not review/research, not a command job (light:
    board_external_actions.py, an automatic girar write without a model)."""
    return [a for a in agents if not a.get('done') and a.get('kind') not in FREE_KINDS and not a.get('light')]


def stale_minutes():
    return int(settings.get('AGENT_STALE_MINUTES') or 90)


def mtime(path):
    try:
        return path.stat().st_mtime
    except OSError:
        return 0


def agent_packages(agent):
    """The agent's packages; for old records without them — the words of the description that have a history."""
    if agent.get('packages'):
        return agent['packages']
    history = settings.history_dir()
    return [w for w in re.findall(r'[\w.+-]+', agent.get('description', '')) if (history / f'{w}.md').exists()]


def last_confirmation(agent):
    """Last explicit registration/note; filesystem activity cannot confirm an executor is alive."""
    times = [0]
    for key in ('started', 'noted'):
        try:
            stamp = datetime.fromisoformat(agent.get(key, ''))
            times.append(stamp.replace(tzinfo=stamp.tzinfo or timezone.utc).timestamp())
        except (TypeError, ValueError):
            pass
    return max(times)


def last_activity(agent, directory):
    """Latest work evidence, including shared files; not proof of executor liveness."""
    times = [last_confirmation(agent)]
    for name in agent_packages(agent):
        times.append(mtime(settings.history_dir() / f'{name}.md'))
        checkout = settings.package_dir(name)
        if checkout:
            git = checkout / '.git'
            times += [mtime(checkout), mtime(git / 'index'), mtime(git / 'logs/HEAD'), mtime(git / 'refs/tags')]
        tests = directory / 'evidence/docker-tests'
        times += [mtime(tests / f'{name}.json'), mtime(tests / f'{name}.log')]
    return max(times)


def cli_worker_alive(agent, directory):
    """A dispatcher-owned Codex job whose process still runs is confirmed by the process itself:
    `note` refuses such jobs, so the stale report would repeat with nothing to do."""
    if agent.get('executor') != 'codex-cli':
        return False
    job = directory / 'evidence/cli-jobs' / agent['id']
    try:
        pid = json.loads((job / 'worker.json').read_text()).get('pid')
        args = Path(f'/proc/{pid}/cmdline').read_bytes()
    except (OSError, ValueError, AttributeError):
        return False
    return str(job).encode() in args


def stale(directory, report=False):
    """Unconfirmed registrations, not proven dead executors; report: mark them, one event each."""
    found, events = [], []
    limit_s, clock = stale_minutes() * 60, datetime.now(timezone.utc).timestamp()
    with (board_ledger.ledger if report else board_ledger.snapshot)(directory) as tx:
        for agent in board_ledger.agents_view(tx):
            if agent.get('done'):
                continue
            last = last_confirmation(agent)
            if clock - last < limit_s or cli_worker_alive(agent, directory):
                if report and agent.get('stale'):
                    board_ledger.update_job(tx, agent['id'], stale=None)
                continue
            since = datetime.fromtimestamp(last, timezone.utc).isoformat(timespec='seconds')
            work = datetime.fromtimestamp(last_activity(agent, directory), timezone.utc).isoformat(timespec='seconds')
            row = {'id': agent['id'], 'description': agent.get('description', ''), 'packages': agent_packages(agent),
                   'last_activity': since, 'minutes': int((clock - last) // 60),
                   'reason': 'executor-unconfirmed', 'work_last_activity': work}
            found.append(row)
            if report and (agent.get('stale') or {}).get('since') != since:
                board_ledger.update_job(tx, agent['id'], stale={'since': since, 'reported': now()})
                events.append(row)
    for row in events:
        with open(directory / 'review-events.jsonl', 'a') as stream:
            stream.write(json.dumps({'at': now(), 'kind': 'agent-stale', 'task': None, **row}, ensure_ascii=False) + '\n')
    return found


def decision_ref(directory, ident):
    """{id, title, answer, text} of an answered board question (review-board.json), for the «В работе» row."""
    if not ident:
        return None
    try:
        decisions = board_store.read(directory / 'review-board.json').get('decisions', [])
    except (OSError, ValueError):
        decisions = []
    d = next((x for x in decisions if x.get('id') == ident), None)
    if not d:
        sys.exit(f'no board question {ident}')
    return {'id': ident, 'title': d.get('title', ''), 'answer': d.get('answer', ''), 'text': d.get('answer_text', ''),
            'answered_at': d.get('answered_at', '')}


def take(directory, max_start=None):
    """Start the queued jobs that fit into the free places (session executor); return them."""
    taken = []
    with board_queue.ownership(directory, 'agent'), board_ledger.ledger(directory) as tx, \
            board_queue_health.guard(directory, tx) as health:
        agents = board_ledger.agents_view(tx)
        free = limit() - len(running(agents))
        reason = busy_host()
        if reason and free > 0:  # building agents wait for the host to calm down; review/research still go
            print(f'host busy ({reason}): building jobs stay queued', file=sys.stderr)
            free = 0
        elif free > 1:
            free = 1  # one new building agent at a time: its builds raise the load before the next one is judged
        occupied = board_ledger.busy_packages(tx)
        for job in board_ledger.queue_view(tx):
            if not board_queue.ready(job) or not board_queue_health.admit(health, job):
                continue
            if occupied.intersection(job.get('packages', [])):
                continue
            if (max_start is None or len(taken) < max_start) and (job.get('kind') in FREE_KINDS or free > 0):
                if job.get('kind') not in FREE_KINDS:
                    free -= 1
                board_ledger.transition(tx, job['id'], 'queued', 'claimed', executor='claude-session')
                board_ledger.transition(tx, job['id'], 'claimed', 'running')
                if 'contract' in job:
                    import importlib.util
                    spec = importlib.util.spec_from_file_location('queue_dispatcher', ROOT / 'bin/board-dispatcher.py')
                    dispatcher = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(dispatcher)
                    dispatcher.contract(job['contract'], queued=True)
                    if job['contract'].get('input_mode') == 'snapshot':
                        import hashlib
                        payload = dispatcher.snapshot_path(directory, job['id']).read_bytes()
                        if hashlib.sha256(payload).hexdigest() != job.get('snapshot_sha256'):
                            raise ValueError('snapshot evidence hash mismatch; refusing dispatch')
                        job = dict(job, input_snapshots=json.loads(payload))
                    job = dict(job, prompt=dispatcher.prompt_for(job) + session_finish(job),
                               model=session_model(job['contract']), type='general-purpose')
                taken.append(job)
                occupied.update(job.get('packages', []))
    return taken


def session_model(spec):
    """A Claude model for a contract written for the dispatcher (docs/instructions/board-agents.md)."""
    return 'opus' if spec.get('reasoning_effort', 'low') in ('high', 'xhigh', 'max', 'ultra') else 'sonnet'


def session_finish(job):
    """How a session agent reports the result the dispatcher reads from result.json."""
    return (f'\n\nYou run in the main Claude session, not in codex: ignore the JSON result file. '
            f'Finish with exactly one command: python3 {ROOT}/bin/board-agents.py done {job["id"]} '
            '--outcome done|needs-input|blocked|failed --summary "WHAT WAS DONE (Russian)" '
            '--next-action "NEXT ACTION (Russian; the JSON object for a diagnostic)".')


def show(jobs, as_json, prompt_dir=None):
    if prompt_dir:  # the session launches each job from its file: nothing to parse, nothing lost
        prompt_dir.mkdir(parents=True, exist_ok=True)
        for job in jobs:
            path = prompt_dir / f"job-{job['id']}.md"
            path.write_text(job['prompt'])
            print(f"{job['id']} {job.get('model') or '-'} {job.get('type') or 'general-purpose'} {path}")
        if not jobs:
            print('nothing to start')
        return
    if as_json:
        print(json.dumps(jobs, ensure_ascii=False, indent=1))
        return
    for job in jobs:
        print(f"=== start {job['id']}: model={job.get('model') or '-'} type={job.get('type') or 'general-purpose'}"
              f" - {job['description']}")
        print(job['prompt'])
    if not jobs:
        print('nothing to start')


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--queue', type=Path, dest='directory')
    sub = parser.add_subparsers(dest='command', required=True)
    start = sub.add_parser('start')
    start.add_argument('id')
    start.add_argument('--description', required=True)
    start.add_argument('--package', action='append', default=[])
    start.add_argument('--kind', default='')
    start.add_argument('--force', action='store_true', help='start beyond AGENT_CONCURRENCY')
    start.add_argument('--decision', help='board question whose answer this agent carries out')
    note = sub.add_parser('note')
    note.add_argument('id')
    note.add_argument('text')
    done = sub.add_parser('done')
    done.add_argument('id')
    done.add_argument('--next', action='store_true')
    done.add_argument('--outcome', choices=('done', 'needs-input', 'blocked', 'failed'),
                      help='verified result of the job (a board event waits for it)')
    done.add_argument('--summary', help='what was done (default: the last note)')
    done.add_argument('--next-action', default='', help='what remains; a diagnostic writes its JSON here')
    done.add_argument('--json', action='store_true')
    done.add_argument('--max-start', type=int, help='maximum jobs to take with --next, including review/research')
    sub.add_parser('list')
    sub.add_parser('slots')
    owner = sub.add_parser('owner', help='show or explicitly hand over the single queue; stop dispatcher first')
    owner.add_argument('consumer', nargs='?', choices=('dispatcher', 'agent'))
    enqueue = sub.add_parser('enqueue')
    enqueue.add_argument('id')
    enqueue.add_argument('--description', required=True)
    enqueue.add_argument('--prompt-file', type=Path, required=True)
    enqueue.add_argument('--package', action='append', default=[])
    enqueue.add_argument('--kind', default='')
    enqueue.add_argument('--model', default='')
    enqueue.add_argument('--type', default='')
    enqueue.add_argument('--first', action='store_true', help='to the head of the queue (a direct request of the user)')
    enqueue.add_argument('--decision', help='board question (board-decision.py id) whose answer this job carries out: '
                         'the «В работе» row shows the question and the answer')
    enqueue.add_argument('--continue', dest='continue_job', metavar='JOB',
                         help='continue the Codex session of finished job JOB (a worker that stopped early): the prompt '
                              'file is sent into that session; it must still be self-contained, a fresh session gets it '
                              'when the old one cannot be resumed')
    nxt = sub.add_parser('next')
    nxt.add_argument('--json', action='store_true')
    nxt.add_argument('--max-start', type=int, help='available session worker slots, including review/research')
    nxt.add_argument('--prompt-dir', type=Path,
                     help='write each job\'s prompt to DIR/job-ID.md and print «ID model type file» lines (for the session)')
    sub.add_parser('queue')
    bump = sub.add_parser('bump', help='move a waiting job to the head of the queue (it is taken first)')
    bump.add_argument('id')
    drop = sub.add_parser('drop', help='remove a waiting job from the queue (not started)')
    drop.add_argument('id')
    check = sub.add_parser('stale')
    check.add_argument('--report', action='store_true')
    check.add_argument('--json', action='store_true')
    # the old form "COMMAND ... UPDATE_QUEUE" (trailing directory) still works
    if len(sys.argv) > 2 and Path(sys.argv[-1]).is_dir() and '--queue' not in sys.argv and sys.argv[-2] != '--prompt-dir':
        sys.argv[1:1] = ['--queue', sys.argv.pop()]
    args = parser.parse_args()
    if getattr(args, 'max_start', None) is not None and args.max_start < 0:
        parser.error('--max-start must be nonnegative')
    directory = args.directory or settings.require_queue()

    if args.command == 'owner':
        if args.consumer:
            board_queue.transfer(directory, args.consumer)
        with board_queue.ownership(directory) as state:
            print(state['owner'])
        return 0

    if args.command == 'enqueue':
        with board_queue.ownership(directory) as state:
            owner = state['owner']
        if args.model in ('sonnet', 'opus', 'haiku') and owner == 'dispatcher':
            # the dispatcher runs Codex: a Claude model name fails the worker at once (cef-new-package, 2026-10-27)
            print(f'{args.id}: --model {args.model} is for session agents; the dispatcher picks its own model',
                  file=sys.stderr)
            args.model = ''
        if 'review' in (args.kind, args.type) and owner == 'dispatcher':
            # a Codex review runs read-only without network: it can neither fetch the girar task nor write
            # board-record (mentee-review-441651-try2, mentee-review-442265-try2, 2026-12-02)
            print(f'{args.id}: review jobs go to a main-session agent, not the dispatcher queue: '
                  f'board-agents.py start {args.id} --kind review --description ... --package ..., '
                  'then the Agent tool (subagent review)', file=sys.stderr)
            return 2
        if args.kind == 'research' and owner == 'dispatcher':
            # dispatcher workers have no DNS to GitHub and write only their own dirs (msitools-review, 2026-11-08)
            print(f'{args.id}: research jobs go to a main-session agent, not the dispatcher queue: '
                  f'board-agents.py start {args.id} --kind research --description ... --package ..., '
                  'then the Agent tool', file=sys.stderr)
            return 2
        if args.package and not (args.type or args.kind) and owner == 'dispatcher':
            # without a type the job is general-purpose: no package-build contract, a Codex sandbox without
            # network and hasher; the worker failed on DNS and a silently dying hasher (litert, 2026-11-29)
            print(f'{args.id}: a job for {", ".join(args.package)} needs --type update (existing package) or '
                  '--type build (new package); --type general-purpose explicitly for work without a build '
                  '(no network in the worker)', file=sys.stderr)
            return 2
        job = {'id': args.id, 'description': args.description, 'packages': args.package,
               'kind': args.kind, 'model': args.model, 'type': args.type,
               'prompt': args.prompt_file.read_text(), 'queued': now()}
        # Validate ordinary requests at entry, not only after a daemon launch.
        import importlib.util
        spec = importlib.util.spec_from_file_location('queue_dispatcher', ROOT / 'bin/board-dispatcher.py')
        dispatcher = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(dispatcher)
        if dispatcher.job_dir(directory, args.id).exists():
            # the dispatcher creates the evidence directory with exist_ok=False: a reused id never
            # starts and stays queued silently (cef-new-package-2, 2026-10-28)
            sys.exit(f'{args.id}: evidence of an earlier run exists ({dispatcher.job_dir(directory, args.id)}); '
                     'use a new id')
        contract = dispatcher.contract(board_queue.execution_contract(job))
        job.update(contract=contract, role_text=Path(contract['role_file']).read_text())
        if args.continue_job:
            # NetworkManager-sstp (2026-11-26): a Codex worker ended its turn after five commands with
            # «blocked: continue»; a fresh session re-reads everything, the old one keeps its context
            session = dispatcher.session_from(directory, args.continue_job, job['prompt'])
            if session:
                job['session'] = session
            else:
                print(f'{args.id}: no session of {args.continue_job} to continue; a fresh session', file=sys.stderr)
        with board_ledger.ledger(directory) as tx:
            old = tx.job(args.id)
            if old and old.get('executor') == 'codex-cli' and old['state'] not in ('dropped',):
                sys.exit(f'{args.id}: CLI job is owned by board-dispatcher.py')
            if old and old['state'] == 'queued':
                board_ledger.transition(tx, args.id, 'queued', 'dropped')  # replaced by the new request
            elif old and old['state'] in board_ledger.ACTIVE:
                # A stale queue copy of a running session agent: its evidence joins the running record.
                old.update({k: v for k, v in job.items() if k not in old and k != 'queued'})
                tx.put_job(old)
                print(f'{args.id}: already running; queued request kept with it')
                return 0
            elif old and old['state'] != 'dropped':
                board_ledger.reuse(tx, directory, args.id)
            board_ledger.enqueue(tx, job | ({'decision': decision_ref(directory, args.decision)} if args.decision else {}),
                                 first=args.first)
            print(f'{args.id} queued ({len(board_ledger.queued(tx))} waiting)')
        return 0
    if args.command == 'next':
        import board_failover
        if board_failover.state(directory).get('answered'):
            # Codex is back: the queue returns to the dispatcher once the running agents finish
            print('Codex answers again: start nothing new, finish the running agents', file=sys.stderr)
            return 0
        show(take(directory, args.max_start), args.json, getattr(args, 'prompt_dir', None))
        return 0
    if args.command == 'stale':
        rows = stale(directory, args.report)
        if args.json:
            print(json.dumps(rows, ensure_ascii=False, indent=2))
        for row in [] if args.json else rows:
            print(f"{row['id']}: executor unconfirmed for {row['minutes']} min "
                  f"(since {row['last_activity']}): {row['description']}")
        return 0
    if args.command in ('bump', 'drop'):
        with board_ledger.ledger(directory) as tx:
            job = tx.job(args.id)
            if not job or job['state'] != 'queued':
                sys.exit(f'{args.id}: not in the queue')
            if args.command == 'bump':
                board_ledger.update_job(tx, args.id, priority=board_ledger.top_priority(tx) + 1, bumped=now())
            else:
                board_ledger.transition(tx, args.id, 'queued', 'dropped')
        print(f"{args.id}: first in the queue" if args.command == 'bump' else f"{args.id}: removed from the queue")
        return 0
    if args.command == 'queue':
        with board_ledger.snapshot(directory) as view:
            queue = board_ledger.queue_view(view)
        for job in queue:
            print(f"{job['id']}: {job['description']} (queued {job['queued']}, {job.get('model') or '-'})")
        return 0

    if args.command in ('list', 'slots'):
        with board_ledger.snapshot(directory) as view:
            agents = board_ledger.agents_view(view)
        if args.command == 'list':
            for agent in agents:
                if not agent.get('done'):
                    print(f"{agent['id']}: {agent['description']} ({agent['started']})")
            return 0
        reason = busy_host()
        print(0 if reason else max(0, limit() - len(running(agents))))
        if reason:
            print(f'host busy: {reason}', file=sys.stderr)
        return 0

    # Serialize queued manual starts with ownership changes and dispatcher claims.
    with board_queue.ownership(directory) as ownership, board_ledger.ledger(directory) as tx:
        row = tx.job(args.id)
        if row and row.get('executor') == 'codex-cli' and row['state'] != 'dropped':
            sys.exit(f'{args.id}: CLI job is owned by board-dispatcher.py; use recover to confirm completion')
        queued = row if row and row['state'] == 'queued' else None
        if queued and args.command in ('start', 'done') and ownership['owner'] != 'agent':
            sys.exit('Queue is managed by dispatcher; explicit handover required')
        if args.command == 'start':
            agents = board_ledger.agents_view(tx)
            kind = args.kind or (queued or {}).get('kind', '')
            if (
                kind not in FREE_KINDS
                and not args.force
                and args.id not in {a['id'] for a in running(agents)}
                and (len(running(agents)) >= limit() or busy_host())
            ):
                print(
                    f'limit AGENT_CONCURRENCY={limit()} reached ({len(running(agents))} running) or host busy '
                    f'({busy_host() or "no"}): enqueue {args.id} (board-agents.py enqueue) instead',
                    file=sys.stderr,
                )
                return 4
            fields = {'description': args.description, 'packages': args.package or (queued or {}).get('packages', []),
                      'kind': kind}
            if args.decision:
                fields['decision'] = decision_ref(directory, args.decision)
            if queued:
                board_ledger.transition(tx, args.id, 'queued', 'claimed', executor='claude-session')
                board_ledger.transition(tx, args.id, 'claimed', 'running', **fields)
            else:
                board_ledger.reuse(tx, directory, args.id)  # a finished or lost registration of the same ID
                board_ledger.register(tx, {'id': args.id, **fields})
        elif args.command == 'done':
            if not row or row['state'] == 'dropped':
                sys.exit(f'no agent {args.id}')
            if queued:
                # An external worker can complete without a start registration: no start time is invented.
                board_ledger.transition(tx, args.id, 'queued', 'claimed', executor='claude-session', claimed_at=None)
                row = board_ledger.transition(tx, args.id, 'claimed', 'running', started_at=None)
            if row['state'] == 'running':
                result = {'summary': args.summary or row.get('note', '')}
                if args.outcome:  # without it a session agent reports no verified outcome
                    result.update(status=args.outcome, next_action=args.next_action)
                board_ledger.transition(tx, args.id, 'running', args.outcome or 'done', result=result)
        else:
            if not row or row['state'] in ('queued', 'dropped'):
                sys.exit(f'no agent {args.id}')
            board_ledger.update_job(tx, args.id, note=args.text, noted=now())
    if args.command == 'done' and row:
        packages = set(row.get('packages') or [])
        try:
            stands = json.loads((settings.queues_dir() / 'test-stands.json').read_text())
        except (OSError, ValueError):
            stands = []
        for stand in stands:
            if stand.get('status') == 'active' and not stand.get('keep') and packages & set(stand.get('packages') or []):
                print(f"stand #{stand['id']} {stand.get('kind')} {stand.get('name')} is still active for "
                      f"{', '.join(stand.get('packages') or [])}: stop/delete it and `{settings.stapel_dir()}/bin/board-stand.py remove {stand['id']}` "
                      'unless the next job needs it', file=sys.stderr)
    if args.command == 'done' and args.next:
        show(take(directory, args.max_start), args.json, getattr(args, 'prompt_dir', None))
    return 0


if __name__ == '__main__':
    sys.exit(main())
