#!/usr/bin/python3
"""Put a girar task on the review board ("Задачи на проверку").

Usage:
  board-card.py TASK --package "NAME OLD -> NEW" [--package ...] --dir PKGDIR [--dir ...]
                --level new|version|spec|rework --comment TEXT [--history NAME ...] [UPDATE_QUEUE]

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


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('task', type=int)
    parser.add_argument('--package', action='append', required=True)
    parser.add_argument('--dir', action='append', default=[])
    parser.add_argument('--level', required=True, choices=('new', 'version', 'spec', 'rework'))
    parser.add_argument('--comment', required=True)
    parser.add_argument('--history', action='append')
    parser.add_argument('--hide', action='store_true', help='user hold: remove the card, never show the task')
    parser.add_argument('directory', nargs='?')
    args = parser.parse_args()
    directory = Path(args.directory) if args.directory else sorted((ROOT / 'manifests').glob('updates-*'))[-1]
    path = directory / 'review-board.json'
    board = json.loads(path.read_text())
    card = {'task': args.task, 'packages': args.package, 'dirs': args.dir, 'level': args.level,
            'comment': args.comment, 'history': args.history or [p.split()[0] for p in args.package]}
    tasks = board.setdefault('tasks', [])
    old = next((t for t in tasks if int(t['task']) == args.task), None)
    if old and old.get('rework'):
        card['rework'] = old['rework']
    tasks[:] = [t for t in tasks if int(t['task']) != args.task] + ([] if args.hide else [card])
    if args.hide:
        board['hidden'] = sorted(set(board.get('hidden', [])) | {args.task})
    tmp = path.with_suffix('.card.tmp')
    tmp.write_text(json.dumps(board, indent=2, ensure_ascii=False) + '\n')
    tmp.replace(path)
    return 0


if __name__ == '__main__':
    sys.exit(main())
