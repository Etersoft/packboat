#!/usr/bin/python3
"""Is a package already being built? Checked before a new order, agent or girar task for it.

Reasons a package is busy:
  - our open girar task (not DONE) has it as a subtask (taskoteka, like `gita ls`);
  - an agent in «В работе» of the board (a running job of the job ledger) works on it
    (not the job of PACKBOAT_JOB: a dispatcher worker checking its own package);
  - the update queue follows a build of it (status in-progress/built/needs-review/tested/pending);
  - an open build order (STATE_DIR/manifests/orders.json: requested/working/attached, or waiting/needs-user:
    an order held for another task or a user answer still owns the package, a second order would repeat it);
  - a member of its package group (STATE_DIR/manifests/package-groups.json) is busy for one of these reasons:
    the group is built in one task, so the work joins that task/agent.

Separately, foreign tasks: open girar tasks of other users carrying the package in the branch
(NEW/AWAITING/POSTPONED/PENDING/BUILDING/COMMITTING/FAILING/TESTED/EPERM, built within 60 days; taskoteka search;
older ones are abandoned: printed as a note, they neither block nor change the exit code). They don't make
the package busy: the work stops and asks on the board (wait for it, join it, or build ours).
Every package of our task counts, a new dependency packaged on the way too: python3-module-playwright
came into the crawl4ai task #439981 as a dependency while kuzmaav had prepared it in #435628 for weeks,
and our commit made that work useless (lav 2026-11-12). The rpmbs hook
(scripts/hooks/rpmbs-foreign-task-guard.py) and the board's Commit check enforce it; building ours anyway
needs the user's decision, recorded with `allow` (STATE_DIR/manifests/foreign-allowed.json).

  package_busy.py NAME... [--queue UPDATE_QUEUE] [--branch BRANCH] [--skip orders|agents|tasks|queue|foreign]
  package_busy.py allow NAME --task FOREIGN_TASK --reason TEXT   (only after the user's answer on the board)
Prints the reasons per package; exit code 1 when any package is busy, 2 when only foreign tasks carry it,
0 when all are free.
"""

import argparse
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import package_groups  # noqa: E402
import netlog  # noqa: E402
import settings  # noqa: E402

FINAL = ('DONE', 'DELETED')
FOREIGN_OPEN = ('NEW', 'AWAITING', 'POSTPONED', 'PENDING', 'BUILDING', 'COMMITTING', 'FAILING', 'TESTED', 'EPERM')
STALE_FAILED = timedelta(days=14)  # an older FAILED task is history (cleaner/reminder tasks repeat weekly)
_OPEN_MEMO = {}  # branch -> (monotonic time, cache file mtimes, index): open_tasks()
ABANDONED = timedelta(days=60)  # a foreign task not built for this long is abandoned, not work in progress
QUEUE_BUSY = ('in-progress', 'built', 'needs-review', 'tested', 'pending')
ORDER_OPEN = ('requested', 'working', 'attached', 'waiting', 'needs-user')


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


def subtask_name(sub):
    return sub.get('pkgname') or Path(sub.get('dir') or sub.get('srpm') or '').name.removesuffix('.git')


def girar_tasks(name, every=False, repo=None):
    """girar tasks of all users with NAME among their subtasks (taskoteka search, exact name), newest first;
    DONE/DELETED and FAILED older than STALE_FAILED only with EVERY."""
    import cache
    from altrepo_sync import taskoteka
    params = {'state': 'ALL', 'q': name}
    if repo:
        params['repo'] = repo
    # its own namespace: 'taskoteka-tasks' (our own list) lives 20 s, a package's tasks don't need that
    tasks = cache.cached('taskoteka-search', json.dumps(params, sort_keys=True),
                         lambda: taskoteka('get', '/tasks', params), stale=False) or []
    found, old = [], str(datetime.now() - STALE_FAILED)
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


def allowed_path():
    return Path(settings.state_dir()) / 'manifests/foreign-allowed.json'


def allowed():
    """{name: {str(task): {reason, at}}}: foreign tasks the user decided we build over (`allow`)."""
    return _load(allowed_path(), {})


def allow(name, task, reason):
    data = allowed()
    data.setdefault(name, {})[str(task)] = {'reason': reason, 'at': datetime.now().isoformat(timespec='seconds')}
    allowed_path().write_text(json.dumps(data, ensure_ascii=False, indent=1) + '\n')


def open_tasks(branch='sisyphus'):
    """{package name: [task, ...]} of every open girar task of BRANCH (all users), from one taskoteka request
    per branch (~2400 tasks, 0.2 s) cached 10 min, longer while nothing changes (bin/cache.py adaptive).
    The board asked taskoteka once per package of every card instead: thousands of requests an hour (2026-11-12)."""
    import cache
    from altrepo_sync import taskoteka
    # the board asks once per package of every card (70+ times a build): the index is kept while the cached
    # answers stay the same files, for a minute (a stale answer is refetched after it)
    def stamps():
        result = []
        for state in FOREIGN_OPEN:
            try:
                result.append(cache.path_of('taskoteka-open', f'{branch}-{state}').stat().st_mtime)
            except OSError:
                result.append(None)
        return tuple(result)
    memo = _OPEN_MEMO.get(branch)
    if memo and memo[1] == stamps() and time.monotonic() - memo[0] < 60:
        return memo[2]

    def fetch(state):  # taskoteka takes one state per request (a repeated state= keeps the last only)
        return cache.cached('taskoteka-open', f'{branch}-{state}',
                            lambda: taskoteka('get', '/tasks', {'state': state, 'repo': branch}),
                            ttl=600, stale=True) or []
    with ThreadPoolExecutor(len(FOREIGN_OPEN)) as pool:  # a cold board fetched the states one by one: 14 s
        tasks = [task for answer in pool.map(fetch, FOREIGN_OPEN) for task in answer]
    index = {}
    for task in tasks:
        subs = task.get('subtasks') or []
        subs = subs.values() if isinstance(subs, dict) else subs
        kinds = {}
        for sub in subs:
            name = subtask_name(sub)
            if name:
                kinds.setdefault(name, set()).add(sub.get('type') or 'build')
        for name, types in kinds.items():
            index.setdefault(name, []).append({
                'task': task['id'], 'state': task['state'], 'repo': task['repo'], 'owner': task.get('owner'),
                'try': task.get('try'), 'test_only': bool(task.get('test_only')), 'subtasks': len(subs),
                'kinds': sorted(types), 'message': task.get('message') or '',
                'time': task.get('build_time') or task.get('created') or ''})
    _OPEN_MEMO[branch] = (time.monotonic(), stamps(), index)
    return index


def _foreign(names, branch, user, stale):
    """{name: [reason, ...]}: other users' open tasks carrying NAMES in BRANCH, built within ABANDONED
    (or, with STALE, the older ones); removals and tasks the user allowed us to build over are left out."""
    user = user or settings.gitery_user()
    result, old = {}, str(datetime.now() - ABANDONED)
    permitted = allowed()
    for name in names:
        try:
            tasks = open_tasks(branch).get(name, [])
        except Exception as error:  # no taskoteka: say so instead of claiming there is nothing
            if not stale:
                result[name] = [f'чужие задачи не проверены: {type(error).__name__}: {error}']
            continue
        reasons = [f"чужая задача #{t['task']} {t['owner']} {t['state']}{' test-only' if t['test_only'] else ''} "
                   f"({t['repo']}, {t['time'][:10]}{', ' + t['message'][:60] if t['message'] else ''})"
                   for t in tasks if t['owner'] != user and t['state'] in FOREIGN_OPEN and set(t['kinds']) - {'delete'}
                   and (t['time'] < old) == stale and str(t['task']) not in permitted.get(name, {})]
        if reasons:
            result[name] = reasons
    return result


def foreign(names, branch='sisyphus', user=None):
    """{name: [reason, ...]}: open tasks of other users carrying NAMES in BRANCH (removals by cleaner/reminder
    and other deletes are left out: they don't build the package; tasks the user allowed us to build over too)."""
    return _foreign(names, branch, user, stale=False)


def abandoned(names, branch='sisyphus', user=None):
    """{name: [reason, ...]}: other users' open tasks with NAMES not built for ABANDONED. They don't block,
    but are printed: a bare «свободен» beside such a task (span-lite in EPERM #365333) read as a broken check."""
    return _foreign(names, branch, user, stale=True)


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
        own = os.environ.get('PACKBOAT_JOB')  # a dispatcher worker does not wait for itself
        for agent in board_ledger.agent_rows(directory):
            if agent.get('done') or agent.get('id') == own:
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
    if sys.argv[1:2] == ['allow']:
        sub = argparse.ArgumentParser(prog='package_busy.py allow')
        sub.add_argument('name')
        sub.add_argument('--task', type=int, required=True)
        sub.add_argument('--reason', required=True)
        args = sub.parse_args(sys.argv[2:])
        allow(args.name, args.task, args.reason)
        print(f'{args.name}: foreign task #{args.task} allowed ({args.reason})')
        return 0
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('names', nargs='+')
    parser.add_argument('--queue', type=Path)
    parser.add_argument('--branch', default='sisyphus', help='branch of the foreign tasks (default sisyphus)')
    parser.add_argument('--skip', action='append', default=[], choices=('orders', 'agents', 'tasks', 'queue', 'foreign'))
    args = parser.parse_args()
    found = busy(args.names, args.queue, args.skip)
    others = {} if 'foreign' in args.skip else foreign(args.names, args.branch)
    stale = {} if 'foreign' in args.skip else abandoned(args.names, args.branch)
    for name in args.names:
        print(f"{name}: {'занят — ' + '; '.join(found[name]) if name in found else 'свободен'}")
        for reason in others.get(name, []):
            print(f'  {reason} — спросить на доске: ждать, присоединиться или собирать своё')
        for reason in stale.get(name, []):
            print(f'  заброшенная {reason}: не собиралась {ABANDONED.days}+ дней, не блокирует')
    return 1 if found else 2 if others else 0


if __name__ == '__main__':
    sys.exit(main())
