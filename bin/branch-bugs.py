#!/usr/bin/python3
"""Bugs of a branch («Branch p10» in ALT Bugzilla) to answer and close after our release reaches that branch.

A branch bug (often «please update to a new version») is not closed by `closes:` of a Sisyphus release
(changelog-lint.py --branch forbids it), and a plain copy to the branch carries no new changelog entry.
So the bug is registered here and answered when the branch really has the fix:

  branch-bugs.py add BUG --branch p10 --package P [--task N] [--version V] [--text T]
  branch-bugs.py list [--all] [--json]
  branch-bugs.py due [--json]       the ones whose branch task is DONE (or, without a task, the branch has
                                    P >= V in RDB): the board checks every 10 min -> event branch-bug-due
  branch-bugs.py done ID [--note T] answered and closed (history/PKG.md)
  branch-bugs.py drop ID [--note T] not needed any more

On branch-bug-due the main session writes to the bug with lavtomate bug_add_comment (which version, task
and branch carry the fix; the stored --text if any), closes it (RESOLVED FIXED), then `done ID` and
`board-record.py bug BUG --replied --closed FIXED`. STATE_DIR/manifests/branch-bugs.json.
"""

import argparse
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import settings  # noqa: E402
from jsonstore import locked  # noqa: E402

STORE = settings.state_dir() / 'manifests/branch-bugs.json'


def stamp():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def history(package, line):
    path = settings.history_dir() / f'{package}.md'
    if path.parent.is_dir():
        with open(path, 'a') as stream:
            stream.write(line.rstrip() + '\n')


def newer_or_same(left, right):
    """LEFT >= RIGHT by rpmvercmp."""
    out = subprocess.run(['rpmvercmp', left, right], capture_output=True, text=True).stdout.strip()
    return out in ('0', '1')


def branch_version(package, branch):
    from altrepo_sync import versions
    answer = (versions([package]) or {}).get(package) or {}
    return next((v['version'] for v in answer.get('versions', []) if v['branch'].lower() == branch.lower()), None)


def task_state(task):
    from girar_tasks import task_info
    return (task_info(task) or {}).get('state')


def why_due(item):
    """Text why the bug can be closed now, or None."""
    if item.get('task'):
        state = task_state(item['task'])
        return f"task #{item['task']} is DONE in {item['branch']}" if state == 'DONE' else None
    if item.get('version'):
        have = branch_version(item['package'], item['branch'])
        if have and newer_or_same(have, item['version']):
            return f"{item['branch']} has {item['package']} {have}"
    return None


def load():
    try:
        return json.loads(STORE.read_text())
    except (OSError, ValueError):
        return []


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='command', required=True)
    add = sub.add_parser('add')
    add.add_argument('bug', type=int)
    add.add_argument('--branch', required=True)
    add.add_argument('--package', required=True)
    add.add_argument('--task', type=int)
    add.add_argument('--version', help='the version that fixes the bug (needed without --task)')
    add.add_argument('--text', default='', help='what to write to the bug besides the version/task')
    for name in ('list', 'due'):
        p = sub.add_parser(name)
        p.add_argument('--json', action='store_true')
        if name == 'list':
            p.add_argument('--all', action='store_true')
    for name in ('done', 'drop'):
        p = sub.add_parser(name)
        p.add_argument('id', type=int)
        p.add_argument('--note', default='')
    args = parser.parse_args()

    if args.command in ('list', 'due'):
        items = [x for x in load() if x['status'] == 'waiting' or getattr(args, 'all', False)]
        if args.command == 'due':
            items = [{**x, 'why': why} for x in items if x['status'] == 'waiting' and (why := why_due(x))]
        if args.json:
            print(json.dumps(items, ensure_ascii=False, indent=2))
            return 0
        for x in items:
            print(f"#{x['id']} {x['status']} bug {x['bug']} {x['branch']}/{x['package']}"
                  + (f" task #{x['task']}" if x.get('task') else '') + (f" >= {x['version']}" if x.get('version') else '')
                  + (f": {x['why']}" if x.get('why') else ''))
        return 0
    with locked(STORE, []) as items:
        if args.command == 'add':
            if not (args.task or args.version):
                sys.exit('give --task (the branch task) or --version (the fixing version)')
            item = next((x for x in items if x['bug'] == args.bug and x['status'] == 'waiting'), None)
            if item:  # the same bug again: the newer task/version wins
                item.update({k: v for k, v in (('task', args.task), ('version', args.version), ('text', args.text),
                                               ('branch', args.branch)) if v})
            else:
                item = {'id': max((x['id'] for x in items), default=0) + 1, 'bug': args.bug, 'branch': args.branch,
                        'package': args.package, 'task': args.task, 'version': args.version, 'text': args.text,
                        'status': 'waiting', 'added': stamp()}
                items.append(item)
            line = (f"- Баг ветки https://bugzilla.altlinux.org/{args.bug} ({args.branch}) ждёт выхода исправления"
                    + (f" в задаче #{args.task}" if args.task else f" {args.version}") + f" (branch-bugs #{item['id']})")
        else:
            item = next((x for x in items if x['id'] == args.id), None)
            if not item:
                sys.exit(f'no branch bug #{args.id}')
            item.update(status='closed' if args.command == 'done' else 'dropped', finished=stamp(), note=args.note)
            line = (f"- Баг ветки https://bugzilla.altlinux.org/{item['bug']} ({item['branch']}) "
                    + ('отвечен и закрыт' if args.command == 'done' else 'снят с ожидания')
                    + (f": {args.note}" if args.note else ''))
    history(item['package'], line)
    print(f"#{item['id']} {item['status']} bug {item['bug']} {item['branch']}/{item['package']}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
