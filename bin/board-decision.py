#!/usr/bin/python3
"""Questions for the user on the review board ("Требуется решение").

Usage:
  board-decision.py add --title T --text TEXT [--option O ...] [--package P ...] [--task N] [--id ID] [UPDATE_QUEUE]
  board-decision.py list [--all] [UPDATE_QUEUE]
  board-decision.py close ID [UPDATE_QUEUE]
  board-decision.py rework-done TASK --note TEXT [UPDATE_QUEUE]

Every question that needs the user's decision goes here instead of (or in addition
to) the chat: the first --option is the recommendation. The answer (option and/or
comment) comes back as event "decision" in review-events.jsonl, is stored in the
item and appended to history/PKG.md of every --package. `close` removes an item
that became moot. `rework-done` marks a "Переделать" request of a review card as done
(the Commit button stays blocked while a rework is requested/working): run it after
every resend that answers a rework. UPDATE_QUEUE defaults to the newest manifests/updates-*.
"""

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'scripts'))
import settings  # noqa: E402


def board_path(directory):
    directory = directory or settings.require_queue()
    return Path(directory) / 'review-board.json'


_LOCK = None


def load(path):
    """Read the board holding its lock (jsonstore protocol) until the process exits."""
    global _LOCK
    import fcntl
    _LOCK = open(path.with_name(path.name + '.lock'), 'w')
    fcntl.flock(_LOCK, fcntl.LOCK_EX)
    return json.loads(path.read_text())


def save(path, board):
    tmp = path.with_suffix('.decision.tmp')
    tmp.write_text(json.dumps(board, indent=2, ensure_ascii=False) + '\n')
    tmp.replace(path)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='command', required=True)
    add = sub.add_parser('add')
    add.add_argument('--title', required=True)
    add.add_argument('--text', required=True)
    add.add_argument('--option', action='append', default=[])
    add.add_argument('--package', action='append', default=[])
    add.add_argument('--task', type=int)
    add.add_argument('--branch', default='sisyphus', help='the repository the question is about (p11, c11f1...; default sisyphus)')
    add.add_argument('--id')
    add.add_argument('directory', nargs='?')
    show = sub.add_parser('list')
    show.add_argument('--all', action='store_true', help='answered ones too')
    show.add_argument('directory', nargs='?')
    branch = sub.add_parser('branch', help='set the repository an existing question is for')
    branch.add_argument('id')
    branch.add_argument('branch')
    branch.add_argument('directory', nargs='?')
    close = sub.add_parser('close')
    close.add_argument('id')
    close.add_argument('directory', nargs='?')
    done = sub.add_parser('rework-done')
    done.add_argument('task', type=int)
    done.add_argument('--note', required=True)
    done.add_argument('directory', nargs='?')
    args = parser.parse_args()
    path = board_path(args.directory)
    board = load(path)
    decisions = board.setdefault('decisions', [])
    if args.command == 'add':
        ident = args.id or re.sub(r'[^a-z0-9]+', '-', ('-'.join(args.package) or args.title).lower()).strip('-')[:40]
        if any(d['id'] == ident and not d.get('answer') for d in decisions):
            sys.exit(f'open question {ident} already exists')
        decisions[:] = [d for d in decisions if d['id'] != ident]
        decisions.append({'id': ident, 'title': args.title, 'text': args.text, 'options': args.option,
                          'packages': args.package, 'task': args.task, 'branch': args.branch,
                          'at': datetime.now(timezone.utc).isoformat(timespec='seconds')})
        save(path, board)
        print(ident)
    elif args.command == 'list':
        for d in decisions:
            if args.all or not d.get('answer'):
                state = f"answered: {d['answer']}" + (f" ({d.get('answer_text')})" if d.get('answer_text') else '') \
                    if d.get('answer') else 'open'
                print(f"{d['id']}: {d['title']} [{state}]")
    elif args.command == 'rework-done':
        card = next((t for t in board.get('tasks', []) if int(t['task']) == args.task), None)
        if not card:
            sys.exit(f'no review card for task {args.task}')
        events = path.parent / 'review-events.jsonl'
        text = ''
        for line in events.read_text().splitlines() if events.exists() else []:
            event = json.loads(line)
            if event.get('kind') == 'rework' and event.get('task') == args.task:
                text = event.get('text', '')
        card['rework'] = {'status': 'done', 'at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
                          'text': text, 'note': args.note}
        save(path, board)
    elif args.command == 'branch':
        question = next((d for d in decisions if d['id'] == args.id), None)
        if not question:
            sys.exit(f'no question {args.id}')
        question['branch'] = args.branch
        save(path, board)
    else:
        before = len(decisions)
        decisions[:] = [d for d in decisions if d['id'] != args.id]
        if len(decisions) == before:
            sys.exit(f'no question {args.id}')
        save(path, board)
    return 0


if __name__ == '__main__':
    sys.exit(main())
