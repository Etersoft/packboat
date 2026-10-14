#!/usr/bin/python3
"""Background agents on the review board (block "В работе").

Usage:
  board-agents.py start ID --description TEXT [--package P ...] [--kind update|review|pr|...] [UPDATE_QUEUE]
  board-agents.py note ID TEXT [UPDATE_QUEUE]
  board-agents.py done ID [UPDATE_QUEUE]
  board-agents.py list [UPDATE_QUEUE]

Agents are not processes the board can see, so the session that launches an agent
registers it here right away and marks it done when its report arrives.
State: UPDATE_QUEUE/agents.json.
"""

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'scripts'))
import settings  # noqa: E402


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='command', required=True)
    start = sub.add_parser('start')
    start.add_argument('id')
    start.add_argument('--description', required=True)
    start.add_argument('--package', action='append', default=[])
    start.add_argument('--kind', default='')
    note = sub.add_parser('note')
    note.add_argument('id')
    note.add_argument('text')
    done = sub.add_parser('done')
    done.add_argument('id')
    show = sub.add_parser('list')
    for command in (start, note, done, show):
        command.add_argument('directory', nargs='?')
    args = parser.parse_args()
    directory = Path(args.directory) if args.directory else settings.require_queue()
    path = directory / 'agents.json'
    try:
        agents = json.loads(path.read_text())
    except (OSError, ValueError):
        agents = []
    now = datetime.now(timezone.utc).isoformat(timespec='seconds')
    if args.command == 'list':
        for agent in agents:
            if not agent.get('done'):
                print(f"{agent['id']}: {agent['description']} ({agent['started']})")
        return 0
    if args.command == 'start':
        agents = [a for a in agents if a['id'] != args.id]
        agents.append({'id': args.id, 'description': args.description, 'packages': args.package,
                       'kind': args.kind, 'started': now})
    else:
        agent = next((a for a in agents if a['id'] == args.id), None)
        if not agent:
            sys.exit(f'no agent {args.id}')
        if args.command == 'note':
            agent['note'] = args.text
        else:
            agent['done'] = now
    agents = [a for a in agents if not a.get('done') or a['done'] > now[:10]]  # keep today's finished ones
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(agents, indent=2, ensure_ascii=False) + '\n')
    tmp.replace(path)
    return 0


if __name__ == '__main__':
    sys.exit(main())
