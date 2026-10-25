#!/usr/bin/python3
"""Background agents on the review board (block "В работе") and the queue of agents waiting for a place.

Usage:
  board-agents.py start ID --description TEXT [--package P ...] [--kind update|review|pr|...] [--force]
  board-agents.py note ID TEXT
  board-agents.py done ID [--next]           mark finished; --next also prints the agents to start now
  board-agents.py list                       running agents
  board-agents.py slots                      free places: AGENT_CONCURRENCY minus running agents
  board-agents.py enqueue ID --description TEXT --prompt-file F [--package P ...] [--kind K]
                          [--model sonnet|opus|haiku] [--type update|build|general-purpose|...]
                          [--first]          put an agent job into the queue (the prompt is stored in it);
                                             --first: to the head (direct requests of the user)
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
State: UPDATE_QUEUE/agents.json (running, today's finished) and UPDATE_QUEUE/agent-queue.json (waiting),
both written under jsonstore locks.
"""

import argparse
import json
import re
import sys
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'scripts'))
import hostload  # noqa: E402
import settings  # noqa: E402
import board_queue  # noqa: E402
import board_queue_health  # noqa: E402
import board_store  # noqa: E402
from jsonstore import locked  # noqa: E402

FREE_KINDS = ('review', 'research')  # no hasher builds: not counted against AGENT_CONCURRENCY


def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def limit():
    return int(settings.get('AGENT_CONCURRENCY') or 4)


def busy_host():
    """Why the host can't take one more building agent now ('' when it can): scripts/hostload.py."""
    return hostload.busy()


def running(agents):
    return [a for a in agents if not a.get('done') and a.get('kind') not in FREE_KINDS]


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


def stale(directory, report=False):
    """Unconfirmed registrations, not proven dead executors; report: mark them, one event each."""
    found, events = [], []
    limit_s, clock = stale_minutes() * 60, datetime.now(timezone.utc).timestamp()
    if report:
        records = locked(directory / 'agents.json', [])
    else:
        try:
            records = nullcontext(json.loads((directory / 'agents.json').read_text()))
        except (OSError, ValueError):
            records = nullcontext([])
    with records as agents:
        for agent in agents:
            if agent.get('done'):
                continue
            last = last_confirmation(agent)
            if clock - last < limit_s:
                if report:
                    agent.pop('stale', None)
                continue
            since = datetime.fromtimestamp(last, timezone.utc).isoformat(timespec='seconds')
            work = datetime.fromtimestamp(last_activity(agent, directory), timezone.utc).isoformat(timespec='seconds')
            row = {'id': agent['id'], 'description': agent.get('description', ''), 'packages': agent_packages(agent),
                   'last_activity': since, 'minutes': int((clock - last) // 60),
                   'reason': 'executor-unconfirmed', 'work_last_activity': work}
            found.append(row)
            if report and (agent.get('stale') or {}).get('since') != since:
                agent['stale'] = {'since': since, 'reported': now()}
                events.append(row)
    for row in events:
        with open(directory / 'review-events.jsonl', 'a') as stream:
            stream.write(json.dumps({'at': now(), 'kind': 'agent-stale', 'task': None, **row}, ensure_ascii=False) + '\n')
    return found


def prune(agents):
    today = now()[:10]
    return [a for a in agents if not a.get('done') or a['done'] >= today]  # keep today's finished ones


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
    """Move queued jobs that fit into the free places into agents.json; return them."""
    taken = []
    with board_queue_health.guard(directory) as health, board_queue.ownership(directory, 'agent'), locked(directory / 'agents.json', []) as agents, locked(directory / 'agent-queue.json', []) as queue:
        free = limit() - len(running(agents))
        reason = busy_host()
        if reason and free > 0:  # building agents wait for the host to calm down; review/research still go
            print(f'host busy ({reason}): building jobs stay queued', file=sys.stderr)
            free = 0
        elif free > 1:
            free = 1  # one new building agent at a time: its builds raise the load before the next one is judged
        rest = []
        occupied = {p for row in agents if not row.get('done') for p in row.get('packages', [])}
        for job in queue:
            if not board_queue.ready(job):
                rest.append(job)
                continue
            if not board_queue_health.admit(health, job):
                rest.append(job)
                continue
            if any(a['id'] == job['id'] and not a.get('done') for a in agents) or occupied.intersection(job.get('packages', [])):
                rest.append(job)
                continue
            if (max_start is None or len(taken) < max_start) and (job.get('kind') in FREE_KINDS or free > 0):
                if job.get('kind') not in FREE_KINDS:
                    free -= 1
                agents[:] = [a for a in agents if a['id'] != job['id']]
                agents.append({k: job.get(k) for k in ('id', 'description', 'packages', 'kind', 'decision') if k in job}
                              | {'started': now()})
                if 'contract' in job:
                    import importlib.util
                    spec = importlib.util.spec_from_file_location('queue_dispatcher', ROOT / 'scripts/board-dispatcher.py')
                    dispatcher = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(dispatcher)
                    dispatcher.contract(job['contract'], queued=True)
                    if job['contract'].get('input_mode') == 'snapshot':
                        import hashlib
                        payload = dispatcher.snapshot_path(directory, job['id']).read_bytes()
                        if hashlib.sha256(payload).hexdigest() != job.get('snapshot_sha256'):
                            raise ValueError('snapshot evidence hash mismatch; refusing dispatch')
                        job = dict(job, input_snapshots=json.loads(payload))
                    job = dict(job, prompt=dispatcher.prompt_for(job), model=job['contract']['model'])
                taken.append(job)
                occupied.update(job.get('packages', []))
            else:
                rest.append(job)
        queue[:] = rest
        agents[:] = prune(agents)
    return taken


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
        job = {'id': args.id, 'description': args.description, 'packages': args.package,
               'kind': args.kind, 'model': args.model, 'type': args.type,
               'prompt': args.prompt_file.read_text(), 'queued': now()}
        # Validate ordinary requests at entry, not only after a daemon launch.
        import importlib.util
        spec = importlib.util.spec_from_file_location('queue_dispatcher', ROOT / 'scripts/board-dispatcher.py')
        dispatcher = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(dispatcher)
        contract = dispatcher.contract(board_queue.execution_contract(job))
        job.update(contract=contract, role_text=Path(contract['role_file']).read_text())
        with locked(directory / 'agents.json', []) as agents, locked(directory / 'agent-queue.json', []) as queue:
            if any(a['id'] == args.id and a.get('executor') == 'codex-cli' for a in agents + queue):
                sys.exit(f'{args.id}: CLI job is owned by board-dispatcher.py')
            queue[:] = [job for job in queue if job['id'] != args.id]
            queue.insert(0 if args.first else len(queue), job
                         | ({'decision': decision_ref(directory, args.decision)} if args.decision else {}))
            print(f'{args.id} queued ({len(queue)} waiting)')
        return 0
    if args.command == 'next':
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
    if args.command == 'bump':
        with locked(directory / 'agent-queue.json', []) as queue:
            job = next((j for j in queue if j['id'] == args.id), None)
            if job is None:
                sys.exit(f'{args.id}: not in the queue')
            queue.remove(job)
            job['bumped'] = now()
            queue.insert(0, job)
        print(f"{args.id}: first in the queue")
        return 0
    if args.command == 'drop':
        with locked(directory / 'agent-queue.json', []) as queue:
            job = next((j for j in queue if j['id'] == args.id), None)
            if job is None:
                sys.exit(f'{args.id}: not in the queue')
            queue.remove(job)
        print(f"{args.id}: removed from the queue")
        return 0
    if args.command == 'queue':
        try:
            queue = json.loads((directory / 'agent-queue.json').read_text())
        except (OSError, ValueError):
            queue = []
        for job in queue:
            print(f"{job['id']}: {job['description']} (queued {job['queued']}, {job.get('model') or '-'})")
        return 0

    # Serialize queued manual starts with ownership changes and dispatcher claims.
    with board_queue.ownership(directory) as ownership, locked(directory / 'agents.json', []) as agents:
        if args.command == 'list':
            for agent in agents:
                if not agent.get('done'):
                    print(f"{agent['id']}: {agent['description']} ({agent['started']})")
            return 0
        if args.command == 'slots':
            reason = busy_host()
            print(0 if reason else max(0, limit() - len(running(agents))))
            if reason:
                print(f'host busy: {reason}', file=sys.stderr)
            return 0
        if args.command in ('start', 'done'):
            # Match take()/enqueue()/dispatcher lock order and hold both locks until
            # the transition is complete: no launcher may take a stale queued copy.
            with locked(directory / 'agent-queue.json', []) as queue:
                if any(a['id'] == args.id and a.get('executor') == 'codex-cli' for a in agents + queue):
                    sys.exit(f'{args.id}: CLI job is owned by board-dispatcher.py; use recover to confirm completion')
                job = next((j for j in queue if j['id'] == args.id), {})
                if job and ownership['owner'] != 'agent':
                    sys.exit('Queue is managed by dispatcher; explicit handover required')
                if args.command == 'start':
                    kind = args.kind or job.get('kind', '')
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
                    agent = dict(job) | {
                        'id': args.id,
                        'description': args.description,
                        'packages': args.package or job.get('packages', []),
                        'kind': kind,
                        'started': now(),
                    }
                    if args.decision:
                        agent['decision'] = decision_ref(directory, args.decision)
                    agents[:] = [a for a in agents if a['id'] != args.id]
                    agents.append(agent)
                else:
                    agent = next((a for a in agents if a['id'] == args.id), None)
                    if not agent:
                        if not job:
                            sys.exit(f'no agent {args.id}')
                        # An external worker can complete without a start registration.
                        # Keep its queued evidence, without inventing a start time.
                        agent = dict(job)
                        agents.append(agent)
                    for key, value in job.items():
                        agent.setdefault(key, value)
                    if not agent.get('done'):
                        agent['done'] = now()
                queue[:] = [j for j in queue if j['id'] != args.id]
        else:
            agent = next((a for a in agents if a['id'] == args.id), None)
            if not agent:
                sys.exit(f'no agent {args.id}')
            agent['note'], agent['noted'] = args.text, now()
        agents[:] = prune(agents)
    if args.command == 'done' and args.next:
        show(take(directory, args.max_start), args.json, getattr(args, 'prompt_dir', None))
    return 0


if __name__ == '__main__':
    sys.exit(main())
