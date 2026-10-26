#!/usr/bin/python3
"""Is a package already being built? Checked before a new order, agent or girar task for it.

Reasons a package is busy:
  - our open girar task (not DONE) has it as a subtask (taskoteka, like `gita ls`);
  - an agent in «В работе» of the board (a running job of the job ledger) works on it;
  - the update queue follows a build of it (status in-progress/built/needs-review/tested/pending);
  - an open build order (STATE_DIR/manifests/orders.json: requested/working);
  - a member of its package group (STATE_DIR/manifests/package-groups.json) is busy for one of these reasons:
    the group is built in one task, so the work joins that task/agent.

  package_busy.py NAME... [--queue UPDATE_QUEUE] [--skip orders|agents|tasks|queue]
Prints the reasons per package; exit code 1 when any package is busy, 0 when all are free.
"""

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import package_groups  # noqa: E402
import netlog  # noqa: E402
import settings  # noqa: E402

QUEUE_BUSY = ('in-progress', 'built', 'needs-review', 'tested', 'pending')
ORDER_OPEN = ('requested', 'working', 'attached')


def _load(path, default):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def task_names(subtasks):
    """Package names of a `gita ls` subtasks string: NAME.git=TAG, NAME=EVR, NAME-V-R (src.rpm), del/copy."""
    names = set()
    for word in subtasks.split():
        word = word.strip('()[]')
        match = re.match(r'(.+?)(?:\.git)?=\S+$', word)
        if match:
            names.add(match[1])
            continue
        match = re.match(r'(.+?)-[^-]+-alt[^-]*$', word)  # src.rpm file name without .src.rpm
        if match:
            names.add(match[1])
    return names


def busy(names, directory=None, skip=(), rows=None):
    """{name: [reason, ...]} for the busy ones among NAMES (a busy group member makes the package busy)."""
    found = _busy(set(names) | {p for name in names for p in package_groups.partners(name, required=False)},
                  directory, skip, rows)
    result = {}
    for name in names:
        reasons = list(found.get(name, []))
        for group in package_groups.of(name) if not reasons else ():  # the package's own work says enough
            for partner in group['order']:
                if partner != name and partner in found:
                    reasons.append(f"группа {group['name']}: {partner} — {'; '.join(found[partner])}")
        if reasons:
            result[name] = reasons
    return result


def _busy(names, directory=None, skip=(), rows=None):
    directory = Path(directory) if directory else settings.latest_queue()
    reasons = {name: [] for name in names}
    if 'tasks' not in skip:
        if rows is None:
            from girar_tasks import task_rows
            rows = task_rows()
        for row in rows:
            if row.get('state') == 'DONE':
                continue
            for name in task_names(row.get('subtasks', '')) & set(names):
                reasons[name].append(f"задача #{row['task']} {row['state']} ({row.get('branch', '')})")
    if 'agents' not in skip and directory:
        import board_ledger
        for agent in board_ledger.agent_rows(directory):
            if agent.get('done'):
                continue
            for name in set(agent.get('packages') or []) & set(names):
                reasons[name].append(f"агент «{agent.get('id')}»: {agent.get('description', '')[:80]}")
    if 'queue' not in skip and directory:
        for row in _load(directory / 'inventory.json', {}).get('packages', []):
            if row['name'] in reasons and row.get('status') in QUEUE_BUSY:
                task = row.get('existing_task') or (row.get('build') or {}).get('task')
                reasons[row['name']].append(f"очередь: {row['status']}" + (f' #{task}' if task else ''))
    if 'orders' not in skip:
        for order in _load(settings.orders_file(), []):
            if order['package'] in reasons and order.get('status') in ORDER_OPEN:
                reasons[order['package']].append(f"заказ #{order['id']} {order['status']}")
    return {name: found for name, found in reasons.items() if found}


def main():
    netlog.enable()  # log external requests (urllib, eget, ssh) with the caller
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('names', nargs='+')
    parser.add_argument('--queue', type=Path)
    parser.add_argument('--skip', action='append', default=[], choices=('orders', 'agents', 'tasks', 'queue'))
    args = parser.parse_args()
    found = busy(args.names, args.queue, args.skip)
    for name in args.names:
        print(f"{name}: {'занят — ' + '; '.join(found[name]) if name in found else 'свободен'}")
    return 1 if found else 0


if __name__ == '__main__':
    sys.exit(main())
