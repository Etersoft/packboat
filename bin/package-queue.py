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
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cache  # noqa: E402
import netlog  # noqa: E402
import package_busy  # noqa: E402
import settings  # noqa: E402
from altrepo_sync import taskoteka  # noqa: E402

FINAL = ('DONE', 'DELETED')
BUILD = ('repo', 'srpm', 'build')  # plain builds; delete/copy/rebuild are shown
STALE = timedelta(days=14)  # a FAILED task older than this is history, not work


def subtask_name(sub):
    return sub.get('pkgname') or Path(sub.get('dir') or sub.get('srpm') or '').name.removesuffix('.git')


def girar_tasks(name, every=False, repo=None):
    """Tasks of all users with NAME among their subtasks, newest first."""
    params = {'state': 'ALL', 'q': name}
    if repo:
        params['repo'] = repo
    tasks = cache.cached('taskoteka-tasks', json.dumps(params, sort_keys=True),
                         lambda: taskoteka('get', '/tasks', params), stale=False) or []
    found, old = [], str(datetime.now() - STALE)
    for task in tasks:
        subs = task.get('subtasks') or []
        subs = subs.values() if isinstance(subs, dict) else subs
        kinds = sorted({sub.get('type') or 'build' for sub in subs if subtask_name(sub) == name})
        when = task.get('build_time') or task.get('created') or ''
        if kinds and (every or task['state'] not in FINAL and not (task['state'] == 'FAILED' and when < old)):
            found.append({'task': task['id'], 'state': task['state'], 'repo': task['repo'],
                          'owner': task.get('owner'), 'try': task.get('try'), 'test_only': bool(task.get('test_only')),
                          'subtasks': len(subs), 'kinds': kinds, 'message': task.get('message') or '', 'time': when})
    return sorted(found, key=lambda t: -t['task'])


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
    return {name: {'girar': girar_tasks(name, every, repo), 'board': ours.get(name, []),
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
            other = [k for k in t['kinds'] if k not in BUILD]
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
