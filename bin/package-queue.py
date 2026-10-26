#!/usr/bin/python3
"""Everything queued for a package: girar tasks of all users and our own work on the board.

  package-queue.py NAME... [--all] [--repo BRANCH] [--json]

girar: tasks of any user with a subtask building, copying or removing NAME (taskoteka search, exact name);
DONE/DELETED and FAILED older than two weeks (cleaner/reminder tasks repeat weekly) are left out unless --all;
taskoteka finds only the recent DONE tasks. Ours: queued agent jobs and what package_busy.py sees
(running agents, the update queue, open orders, a busy member of the package group).
"""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import netlog  # noqa: E402
import package_busy  # noqa: E402
import settings  # noqa: E402


def queued_jobs(names, directory=None):
    """{name: [queued agent job ids]} from the job ledger."""
    import board_ledger
    directory = Path(directory) if directory else settings.latest_queue()
    result = {}
    with board_ledger.snapshot(directory) as view:
        for job in board_ledger.queued(view):
            for name in set(job.get('packages') or []) & set(names):
                result.setdefault(name, []).append(f"{job['id']}: {(job.get('description') or '')[:80]}")
    return result


def lookup(names, every=False, repo=None, directory=None):
    """{name: {'girar': [tasks], 'board': [package_busy reasons], 'queued_jobs': [...]}} for NAMES."""
    ours = package_busy.busy(names, directory, skip=('tasks',))
    jobs = queued_jobs(names, directory)
    return {name: {'girar': package_busy.girar_tasks(name, every, repo), 'board': ours.get(name, []),
                   'queued_jobs': jobs.get(name, [])} for name in names}


def main():
    netlog.enable()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('names', nargs='+')
    parser.add_argument('--all', action='store_true', help='include DONE and DELETED tasks')
    parser.add_argument('--repo', help='only this branch')
    parser.add_argument('--queue', type=Path)
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args()
    result = lookup(args.names, args.all, args.repo, args.queue)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=1))
        return 0
    for name, found in result.items():
        print(f'== {name}')
        if not any(found.values()):
            print('  ничего нет')
        for t in found['girar']:
            other = [k for k in t['kinds'] if k not in ('repo', 'srpm', 'build')]  # plain builds: no mark
            what = f" [{','.join(other)}]" if other else ''
            test = ' test-only' if t['test_only'] else ''
            print(f"  #{t['task']} {t['state']}{test} {t['repo']} {t['owner']} try {t['try']}, "
                  f"подзадач {t['subtasks']}{what}, {t['time'][:16].replace('T', ' ')}"
                  + (f" — {t['message'][:70]}" if t['message'] else ''))
        for reason in found['board']:
            print(f'  доска: {reason}')
        for job in found['queued_jobs']:
            print(f'  в очереди агентов: {job}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
