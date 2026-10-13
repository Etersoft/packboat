#!/usr/bin/python3
"""Put a girar task on the review board ("Задачи на проверку").

Usage:
  board-card.py TASK --package "NAME OLD -> NEW" [--package ...] --dir PKGDIR [--dir ...]
                --level new|version|spec|rework --comment TEXT [--history NAME ...]
                [--upstream 'TITLE|PROJECT|BUG,...' ...] [UPDATE_QUEUE]

Every task sent to girar for review needs a card: without it the task is only
in "Остальные задачи", the queue does not learn about it (queue-sync-tasks.py
reads the cards) and the package stays "built"/"in progress". The card is
replaced when the task is already on the board. --history defaults to the
package names. Then run scripts/queue-sync-tasks.py. A task the user put on hold
and that must not show up as "Карточка не заведена": --hide (drops the card).
"""

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


sys.path.insert(0, str(Path(__file__).resolve().parent))
from jsonstore import locked  # noqa: E402


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('task', type=int)
    parser.add_argument('--package', action='append', required=True)
    parser.add_argument('--dir', action='append', default=[])
    parser.add_argument('--level', required=True, choices=('new', 'version', 'spec', 'rework'))
    parser.add_argument('--upstream', action='append',
                        help='"TITLE|PROJECT|BUG,..." fix made in the package that should go upstream as a PR')
    parser.add_argument('--comment', required=True)
    parser.add_argument('--history', action='append')
    parser.add_argument('--hide', action='store_true', help='user hold: remove the card, never show the task')
    parser.add_argument('directory', nargs='?')
    args = parser.parse_args()
    directory = Path(args.directory) if args.directory else sorted((ROOT / 'manifests').glob('updates-*'))[-1]
    path = directory / 'review-board.json'
    with locked(path, {'tasks': []}) as board:
        update_card(board, args)
    return 0


def update_card(board, args):
    card = {'task': args.task, 'packages': args.package, 'dirs': args.dir, 'level': args.level,
            'comment': args.comment, 'history': args.history or [p.split()[0] for p in args.package]}
    tasks = board.setdefault('tasks', [])
    old = next((t for t in tasks if int(t['task']) == args.task), None)
    for key in ('rework', 'upstream'):  # user requests and upstream fixes survive a card update
        if old and old.get(key):
            card[key] = old[key]
    for fix in args.upstream or []:  # "TITLE|PROJECT|BUG,BUG" - a fix worth an upstream PR
        title, _, rest = fix.partition('|')
        project, _, bugs = rest.partition('|')
        entries = card.setdefault('upstream', [])
        if not any(entry['title'] == title for entry in entries):
            entries.append({'title': title, 'project': project, 'status': 'proposed',
                            'bugs': [int(b) for b in bugs.split(',') if b.strip().isdigit()]})
    tasks[:] = [t for t in tasks if int(t['task']) != args.task] + ([] if args.hide else [card])
    if args.hide:
        board['hidden'] = sorted(set(board.get('hidden', [])) | {args.task})



if __name__ == '__main__':
    sys.exit(main())
