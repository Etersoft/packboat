#!/usr/bin/python3
"""Bugs to file later: the component does not exist in ALT Bugzilla yet (a package just landed in Sisyphus;
Bugzilla adds components from the repository once a day), so bug_create fails with «There is no component».

  pending-bugs.py add PKG --summary S --description-file F [--product Sisyphus] [--severity minor] [--after HOURS]
  pending-bugs.py list [--json]
  pending-bugs.py due [--json]          the ones to try now (the board runs it hourly -> event pending-bug-due)
  pending-bugs.py retry ID [--hours 24] still no component: try again later
  pending-bugs.py done ID --bug N       filed (history/PKG.md gets the link)
  pending-bugs.py drop ID               not needed any more

The text is kept as written (the user saw it in the lavtomate dialog); the main session files it with
lavtomate bug_create when the event comes and records the result here. STATE_DIR/manifests/pending-bugs.json.
"""

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import settings  # noqa: E402
from jsonstore import locked  # noqa: E402

STORE = settings.state_dir() / 'manifests/pending-bugs.json'


def now():
    return datetime.now(timezone.utc)


def stamp(moment):
    return moment.isoformat(timespec='seconds')


def history(package, line):
    path = settings.history_dir() / f'{package}.md'
    if path.parent.is_dir():
        with open(path, 'a') as stream:
            stream.write(line.rstrip() + '\n')


def due_items(items):
    moment = now()
    return [x for x in items if x.get('status') == 'waiting' and datetime.fromisoformat(x['next_try']) <= moment]


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='command', required=True)
    add = sub.add_parser('add')
    add.add_argument('package')
    add.add_argument('--summary', required=True)
    add.add_argument('--description-file', type=Path, required=True)
    add.add_argument('--product', default='Sisyphus')
    add.add_argument('--severity', default='normal')
    add.add_argument('--after', type=float, default=12, help='hours before the first try (default 12)')
    for name in ('list', 'due'):
        sub.add_parser(name).add_argument('--json', action='store_true')
    retry = sub.add_parser('retry')
    retry.add_argument('id', type=int)
    retry.add_argument('--hours', type=float, default=24)
    done = sub.add_parser('done')
    done.add_argument('id', type=int)
    done.add_argument('--bug', type=int, required=True)
    drop = sub.add_parser('drop')
    drop.add_argument('id', type=int)
    args = parser.parse_args()

    if args.command in ('list', 'due'):
        try:
            items = json.loads(STORE.read_text())
        except (OSError, ValueError):
            items = []
        items = due_items(items) if args.command == 'due' else items
        if args.json:
            print(json.dumps(items, ensure_ascii=False, indent=2))
        for x in [] if args.json else items:
            print(f"#{x['id']} {x['status']} {x['product']}/{x['package']}: {x['summary']} (next try {x.get('next_try')}"
                  + (f", bug {x['bug']}" if x.get('bug') else '') + f", tries {x.get('tries', 0)})")
        return 0
    with locked(STORE, []) as items:
        if args.command == 'add':
            item = {'id': max((x['id'] for x in items), default=0) + 1, 'package': args.package, 'product': args.product,
                    'summary': args.summary, 'description': args.description_file.read_text(), 'severity': args.severity,
                    'status': 'waiting', 'added': stamp(now()), 'next_try': stamp(now() + timedelta(hours=args.after)),
                    'tries': 0}
            items.append(item)
            line = f"- Баг отложен до появления компонента в Bugzilla (pending-bugs #{item['id']}): «{args.summary}»"
        else:
            item = next((x for x in items if x['id'] == args.id), None)
            if not item:
                sys.exit(f'no pending bug #{args.id}')
            if args.command == 'retry':
                item.update(next_try=stamp(now() + timedelta(hours=args.hours)), tries=item.get('tries', 0) + 1)
                line = ''
            elif args.command == 'done':
                item.update(status='filed', bug=args.bug, filed=stamp(now()))
                line = f"- Отложенный баг подан: https://bugzilla.altlinux.org/{args.bug} «{item['summary']}»"
            else:
                item['status'] = 'dropped'
                line = f"- Отложенный баг отменён (pending-bugs #{item['id']}): «{item['summary']}»"
    if line:
        history(item['package'], line)
    print(f"#{item['id']} {item['status']} next try {item.get('next_try')}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
