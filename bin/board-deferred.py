#!/usr/bin/python3
"""Deferred jobs of the board: do something at a given time (page «Отложенные», POST /api/deferred).

Usage:
  board-deferred.py add --due WHEN --question --title T --text TEXT [--option O ...]
  board-deferred.py add --due WHEN --order PACKAGE [--check] --text TEXT
  board-deferred.py add --due WHEN --event --title T --text TEXT
  board-deferred.py list [--all] [--json]
  board-deferred.py cancel ID

WHEN: YYYY-MM-DD (09:00 local), YYYY-MM-DD HH:MM (local), ISO with a zone, or +N(m|h|d|w).
At that time the running board does it once (checked every minute; a stopped board does it when it starts):
  --question  a question on «Требуется решение» (id deferred-N) with the options;
  --order     a build order for PACKAGE (--check: a check order, TEXT is the question), as on the Заказы page;
  --event     the event deferred-due {id, title, text} for the main session.
State: STATE_DIR/manifests/deferred.json (bin/board_deferred.py).
"""

import argparse
import getpass
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import board_deferred  # noqa: E402


def show(job):
    due = board_deferred.parse_due(job['due']).astimezone()
    what = (f"заказ {job.get('kind')} {job.get('package')}" if job['action'] == 'order' else
            'вопрос' if job['action'] == 'question' else 'событие сессии')
    tail = job.get('error') or json.dumps(job.get('result'), ensure_ascii=False) if job.get('error') or job.get('result') else ''
    return f"#{job['id']} {due:%Y-%m-%d %H:%M} {job['status']:9} {what}: {job['title']}" + (f'  [{tail}]' if tail else '')


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='command', required=True)
    add = sub.add_parser('add')
    add.add_argument('--due', required=True)
    action = add.add_mutually_exclusive_group(required=True)
    action.add_argument('--question', action='store_true')
    action.add_argument('--order', metavar='PACKAGE')
    action.add_argument('--event', action='store_true')
    add.add_argument('--check', action='store_true', help='with --order: a check order')
    add.add_argument('--title', default='')
    add.add_argument('--text', default='')
    add.add_argument('--option', action='append', default=[])
    show_ = sub.add_parser('list')
    show_.add_argument('--all', action='store_true', help='finished ones of the last 30 days too')
    show_.add_argument('--json', action='store_true')
    cancel = sub.add_parser('cancel')
    cancel.add_argument('id', type=int)
    args = parser.parse_args()

    if args.command == 'add':
        kind = 'order' if args.order else 'question' if args.question else 'event'
        try:
            job = board_deferred.add(args.due, kind, args.title, args.text, user=getpass.getuser(), source='cli',
                                     package=args.order or '', kind='check-order' if args.check else '',
                                     options=args.option)
        except ValueError as error:
            sys.exit(f'board-deferred: {error}')
        print(show(job))
    elif args.command == 'list':
        rows = board_deferred.overview() if args.all else [j for j in board_deferred.jobs()
                                                           if j['status'] in board_deferred.OPEN]
        if args.json:
            print(json.dumps(rows, ensure_ascii=False, indent=2))
        else:
            for job in rows:
                print(show(job))
    else:
        job = board_deferred.cancel(args.id, getpass.getuser())
        if not job:
            sys.exit(f'board-deferred: no waiting job #{args.id}')
        print(show(job))
    return 0


if __name__ == '__main__':
    sys.exit(main())
