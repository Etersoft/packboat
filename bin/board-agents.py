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
  board-agents.py next [--json]              take queued jobs for the free places (FIFO; research/review
                                             kinds always), register them as started and print them:
                                             the session launches each (Agent tool) with the printed
                                             model/type/prompt - nothing to decide, nothing to wait for
  board-agents.py queue                      the jobs still waiting
  (every command takes [--queue UPDATE_QUEUE])

start refuses (exit code 4) when AGENT_CONCURRENCY agents already run, unless --kind review|research
(no hasher builds) or --force. Agents are not processes the board can see, so the session registers them
here and marks them done when the report arrives (done --next hands out the next queued jobs).
State: UPDATE_QUEUE/agents.json (running, today's finished) and UPDATE_QUEUE/agent-queue.json (waiting),
both written under jsonstore locks.
"""

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'scripts'))
import settings  # noqa: E402
from jsonstore import locked  # noqa: E402

FREE_KINDS = ('review', 'research')  # no hasher builds: not counted against AGENT_CONCURRENCY


def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def limit():
    return int(settings.get('AGENT_CONCURRENCY') or 4)


def running(agents):
    return [a for a in agents if not a.get('done') and a.get('kind') not in FREE_KINDS]


def prune(agents):
    today = now()[:10]
    return [a for a in agents if not a.get('done') or a['done'] >= today]  # keep today's finished ones


def take(directory):
    """Move queued jobs that fit into the free places into agents.json; return them."""
    taken = []
    with locked(directory / 'agents.json', []) as agents, locked(directory / 'agent-queue.json', []) as queue:
        free = limit() - len(running(agents))
        rest = []
        for job in queue:
            if job.get('kind') in FREE_KINDS or free > 0:
                if job.get('kind') not in FREE_KINDS:
                    free -= 1
                agents[:] = [a for a in agents if a['id'] != job['id']]
                agents.append({k: job.get(k) for k in ('id', 'description', 'packages', 'kind')} | {'started': now()})
                taken.append(job)
            else:
                rest.append(job)
        queue[:] = rest
        agents[:] = prune(agents)
    return taken


def show(jobs, as_json):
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
    note = sub.add_parser('note')
    note.add_argument('id')
    note.add_argument('text')
    done = sub.add_parser('done')
    done.add_argument('id')
    done.add_argument('--next', action='store_true')
    done.add_argument('--json', action='store_true')
    sub.add_parser('list')
    sub.add_parser('slots')
    enqueue = sub.add_parser('enqueue')
    enqueue.add_argument('id')
    enqueue.add_argument('--description', required=True)
    enqueue.add_argument('--prompt-file', type=Path, required=True)
    enqueue.add_argument('--package', action='append', default=[])
    enqueue.add_argument('--kind', default='')
    enqueue.add_argument('--model', default='')
    enqueue.add_argument('--type', default='')
    enqueue.add_argument('--first', action='store_true', help='to the head of the queue (a direct request of the user)')
    nxt = sub.add_parser('next')
    nxt.add_argument('--json', action='store_true')
    sub.add_parser('queue')
    # the old form "COMMAND ... UPDATE_QUEUE" (trailing directory) still works
    if len(sys.argv) > 2 and Path(sys.argv[-1]).is_dir() and '--queue' not in sys.argv:
        sys.argv[1:1] = ['--queue', sys.argv.pop()]
    args = parser.parse_args()
    directory = args.directory or settings.require_queue()

    if args.command == 'enqueue':
        with locked(directory / 'agent-queue.json', []) as queue:
            queue[:] = [job for job in queue if job['id'] != args.id]
            queue.insert(0 if args.first else len(queue), {'id': args.id, 'description': args.description, 'packages': args.package,
                          'kind': args.kind, 'model': args.model, 'type': args.type,
                          'prompt': args.prompt_file.read_text(), 'queued': now()})
            print(f'{args.id} queued ({len(queue)} waiting)')
        return 0
    if args.command == 'next':
        show(take(directory), args.json)
        return 0
    if args.command == 'queue':
        try:
            queue = json.loads((directory / 'agent-queue.json').read_text())
        except (OSError, ValueError):
            queue = []
        for job in queue:
            print(f"{job['id']}: {job['description']} (queued {job['queued']}, {job.get('model') or '-'})")
        return 0

    with locked(directory / 'agents.json', []) as agents:
        if args.command == 'list':
            for agent in agents:
                if not agent.get('done'):
                    print(f"{agent['id']}: {agent['description']} ({agent['started']})")
            return 0
        if args.command == 'slots':
            print(max(0, limit() - len(running(agents))))
            return 0
        if args.command == 'start':
            if (args.kind not in FREE_KINDS and not args.force and args.id not in {a['id'] for a in running(agents)}
                    and len(running(agents)) >= limit()):
                print(f'limit AGENT_CONCURRENCY={limit()} reached ({len(running(agents))} running): '
                      f'enqueue {args.id} (board-agents.py enqueue) instead', file=sys.stderr)
                return 4
            agents[:] = [a for a in agents if a['id'] != args.id]
            agents.append({'id': args.id, 'description': args.description, 'packages': args.package,
                           'kind': args.kind, 'started': now()})
        else:
            agent = next((a for a in agents if a['id'] == args.id), None)
            if not agent:
                sys.exit(f'no agent {args.id}')
            if args.command == 'note':
                agent['note'] = args.text
            else:
                agent['done'] = now()
        agents[:] = prune(agents)
    if args.command == 'done' and args.next:
        show(take(directory), args.json)
    return 0


if __name__ == '__main__':
    sys.exit(main())
