#!/usr/bin/python3
"""girar tasks from taskoteka (git.altlinux.org/tasks/api, python3-module-altrepo) instead of `gita ls`.

    from girar_tasks import task_rows, task_info
    rows = task_rows()            # own tasks as `gita ls` lists them (not DONE)
    rows = task_rows(user='ximper', state='ALL', repo='p11')
    tasks = full_tasks('ximper')  # full records of all tasks of a user (concurrent requests)
    info = task_info(436864)      # one task in full (subtasks with approvals and build status)

A row keeps the fields the scripts parsed out of `gita ls` and the same text in 'subtasks'
('[test-only] [approved:cas] [need approve: @maint+@tester] name.git=TAG (delete x) ...'):
  task, state, try ('1' or '1.2' for iterations), branch, subtasks
and adds what `gita ls` loses: owner, created, build_time, message, test_only, depends,
items = [{id, type, pkgname, tag, dir, srpm, copy_repo, approved_by, disapproved_by, need, build}].
Approvals come from the full task records (requested concurrently for TESTED/EPERM tasks, as
gita does), unmet approvals from the acl check of the last run (logs/events.TRY.ITER.log).

Command line: girar_tasks.py [--user U] [--state S] [--repo R] [--json] — prints like `gita ls`.
"""

import argparse
import asyncio
import json
import re
import time
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cache  # noqa: E402
import netlog  # noqa: E402
import settings  # noqa: E402
from altrepo_sync import dump, run, taskoteka  # noqa: E402

TASKS_URL = 'https://git.altlinux.org/tasks'
USER = settings.gitery_user()  # girar login: GITERY_USER, else the MAINTAINER nick
FULL_TTL = 600  # s: a full record is reused while state/try/iter are the same (approvals may lag that long)
FRESH_TTL = 30  # s: the same with fresh=True (after an action on the board): newer records are not asked again
MOVING = ('NEW', 'AWAITING', 'POSTPONED', 'PENDING', 'BUILDING', 'COMMITTING', 'FAILING')  # records change in a run
FINAL = ('DONE', 'DELETED')
# Caches are files (bin/cache.py), shared by the board and every script:
#   taskoteka-tasks/LISTING           20 s (our task list; its state/try/iter say whether a full record is current)
#   taskoteka-full/ID-STATE-TRY-ITER  FULL_TTL     girar-events/ID.TRY.ITER  for good (a run's log never changes)
#   taskoteka-final/full-ID           for good (DONE/DELETED)
#   taskoteka-task/ID                 60 s (task_full of a task not in our list, full_tasks)


def fetch(url):
    with urllib.request.urlopen(url, timeout=10) as reply:
        return reply.read().decode(errors='replace')


def denials(task):
    """{subtask: ('any', [builders]) or ('all', [groups])} from the acl check of the last run ({} when the
    log can't be read now: the failure is not remembered as an answer)."""
    try:
        return cache.cached('girar-events', f"{task['id']}.{task['try']}.{task['iter']}",
                            lambda: _read_denials(task), ttl=None)
    except cache.Unavailable:
        return {}


def _read_denials(task):
    log = fetch(f"{TASKS_URL}/{task['id']}/logs/events.{task['try']}.{task['iter']}.log")
    builders, result = {}, {}
    for line in log.splitlines():
        match = re.search(r'access to (\S+) DENIED for \S+: does not belong to approved builders list: (.+)$', line)
        if match:
            builders[match[1]] = match[2].split()
            continue
        match = re.search(r'check-subtask-perms: #(\d+): (\S+): (.+)$', line)
        if not match:
            continue
        number, package, reason = match.groups()
        groups = re.match(r'needs approvals from members of (.+?) groups?$', reason)
        if groups:
            result[number] = ('all', re.split(r'\s+and\s+|,\s*', groups[1]))
        elif reason == 'Operation not permitted':
            result[number] = ('any', builders.get(package, ['?']))
    return result


def _details(tasks, fresh=False):
    """Full records (approvals; depends of POSTPONED ones) and unmet approvals of TESTED/EPERM/POSTPONED
    tasks, concurrently (cached, see FULL_TTL)."""
    wanted = [t for t in tasks if t['state'] in ('TESTED', 'EPERM', 'POSTPONED')]

    ttl = FRESH_TTL if fresh else FULL_TTL

    async def gather(repo):
        async def one(task):
            key = f"{task['id']}-{task['state']}-{task['try']}-{task['iter']}"
            has, full, current, _ = cache.status('taskoteka-full', key, ttl=ttl)
            if not current:
                full = dump(await repo.taskoteka.tasks(task_id=task['id']))
                cache.cached('taskoteka-full', key, lambda: full, ttl=FULL_TTL, refresh=True)
            unmet = await asyncio.to_thread(denials, task) if task['state'] == 'EPERM' else {}
            return task['id'], full, unmet
        return await asyncio.gather(*(one(t) for t in wanted), return_exceptions=True)
    result = {}
    for item in run(gather) if wanted else []:
        if not isinstance(item, BaseException):
            result[item[0]] = item[1:]
    return result


def _package_membership(task):
    """Comparable complete membership, or None for an ambiguous API record.

    Removed subtask slots contain only userid (the full API expands null fields).
    An active but unnamed/unknown subtask must never authorize removing packages.
    """
    subtasks = task.get('subtasks')
    if not isinstance(subtasks, dict) or not subtasks:
        return None
    members = {}
    for number, sub in subtasks.items():
        kind = sub.get('type')
        if not any(sub.get(k) for k in ('type', 'pkgname', 'dir', 'tag_name', 'srpm', 'copy_repo')):
            continue  # deleted slot, not an active repo subtask
        package = sub.get('pkgname') or (sub.get('dir') or '').rstrip('/').rsplit('/', 1)[-1].removesuffix('.git')
        if kind not in ('repo', 'srpm', 'copy', 'delete') or not package:
            return None
        members[str(number)] = (kind, package, sub.get('tag_name') or '',
                                sub.get('srpm') or '', sub.get('copy_repo') or '')
    return members or None


def _row(task, full=None, unmet=None):
    subtasks = (full or task).get('subtasks') or {}
    attempt = str(task['try']) if task.get('iter', 0) <= 1 else f"{task['try']}.{task['iter']}"
    words = ['[test-only]'] if task.get('test_only') else []
    items = []
    for number in sorted(subtasks, key=int):
        sub = subtasks[number]
        package = sub.get('pkgname') or (sub.get('dir') or '').rstrip('/').rsplit('/', 1)[-1].removesuffix('.git')
        tag, kind = sub.get('tag_name') or '', sub.get('type') or 'repo'
        approved = sub.get('approved_by') or []
        need = None
        if unmet and number in unmet:
            approved_any = unmet[number][0] == 'any' and set(approved) & set(unmet[number][1])
            if not approved_any:
                need = ('|' if unmet[number][0] == 'any' else '+').join(unmet[number][1])
        if approved and task['state'] in ('TESTED', 'EPERM'):  # as gita ls shows them
            words.append(f"[approved:{','.join(approved)}]")
        if need:
            words.append(f'[need approve: {need}]')
        if kind == 'delete':
            words.append(f'(delete {package})')
        elif package and tag:
            words.append(f'{package}.git={tag}')
        elif kind == 'srpm':
            srpm = (sub.get('srpm') or '').removesuffix('.src.rpm')
            if package and srpm.startswith(package + '-'):
                words.append(f'{package}={srpm[len(package) + 1:]}')
            elif srpm or package:
                words.append(srpm or package)
        elif package:
            words.append(package)
        version = f"{sub['version']}-{sub['release']}" if sub.get('version') and sub.get('release') else None
        items.append({'id': int(number), 'type': kind, 'pkgname': package, 'tag': tag, 'version': version, 'dir': sub.get('dir'),
                      'srpm': sub.get('srpm'), 'copy_repo': sub.get('copy_repo'), 'approved_by': approved,
                      'disapproved_by': sub.get('disapproved_by') or [], 'need': need, 'build': sub.get('build') or {}})
    membership = _package_membership(task)
    complete = bool(full and membership and membership == _package_membership(full)
                    and set(task['subtasks']) == set(full['subtasks']))
    return {'task': task['id'], 'state': task['state'], 'try': attempt, 'branch': task['repo'],
            'subtasks': ' '.join(words), 'owner': task.get('owner'), 'created': task.get('created'),
            'build_time': task.get('build_time'), 'message': task.get('message'),
            'test_only': bool(task.get('test_only')), 'depends': (full or {}).get('depends') or task.get('depends') or [],
            'items': items, 'packages_complete': complete}


def task_rows(user=USER, state=None, repo=None, fresh=False):
    """Tasks like `gita ls` (state None: girar's default, i.e. not DONE; 'ALL' for all);
    fresh: re-read the full records (approvals) instead of reusing them for FULL_TTL."""
    params = {'user': user}
    if state:
        params['state'] = state
    if repo:
        params['repo'] = repo
    tasks = _listing(params, fresh)
    if tasks is None:
        return []
    details = _details(tasks, fresh)
    return [_row(task, *details.get(task['id'], ())) for task in tasks]


def _listing(params, fresh=False):
    """taskoteka /tasks for PARAMS, shared for 20 s by the board and the scripts ('taskoteka-tasks')."""
    try:
        return cache.cached('taskoteka-tasks', json.dumps(params, sort_keys=True),
                            lambda: taskoteka('get', '/tasks', params), refresh=fresh)
    except cache.Unavailable:
        return None


def _listed(task):
    """Our own task TASK from the last cached list (no request), or None."""
    has, tasks, _, _ = cache.status('taskoteka-tasks', json.dumps({'user': USER}, sort_keys=True), ttl=None)
    return next((t for t in tasks or [] if t.get('id') == task), None) if has else None


def full_tasks(user=USER, state=None, repo=None):
    """Full records (as `task ls --json`: taskid, updated, subtasks with approved_by...) of the tasks
    of USER, requested concurrently."""
    params = {k: v for k, v in (('user', user), ('state', state), ('repo', repo)) if v}
    params['brief'] = 'true'
    ids = cache.cached('taskoteka-tasks', json.dumps(params, sort_keys=True),
                       lambda: taskoteka('get', '/tasks', params), stale=False) or []
    found = {i: cache.status('taskoteka-task', i) for i in ids}
    missing = [i for i, (has, value, fresh, failing) in found.items() if not fresh]

    async def gather(repo_):
        return await asyncio.gather(*(repo_.taskoteka.tasks(task_id=i) for i in missing), return_exceptions=True)
    for i, task in zip(missing, run(gather) if missing else []):
        if not isinstance(task, BaseException):
            found[i] = (True, cache.cached('taskoteka-task', i, lambda task=task: dump(task), refresh=True), True, False)
    return [value for has, value, *_ in found.values() if has and value]


def task_full(task):
    """The raw taskoteka record of TASK (subtasks as a dict); {} if unknown or unavailable.
    DONE/DELETED records are kept for good; one of our listed tasks is asked again only when its state/try/iter
    in the list changed (or after FULL_TTL: approvals), any other task after a minute."""
    task = int(task)
    has, final, _, _ = cache.status('taskoteka-final', f'full-{task}', ttl=None)
    if has and final:
        return dict(final)
    listed = _listed(task)
    key = listed and listed['state'] not in MOVING and f"{task}-{listed['state']}-{listed['try']}-{listed['iter']}"
    if key:
        has, full, current, _ = cache.status('taskoteka-full', key, ttl=FULL_TTL)
        if current and full:
            return dict(full)
    try:
        full = dict(cache.cached('taskoteka-task', task, lambda: dump(taskoteka('tasks', task_id=task))) or {})
    except cache.Unavailable:
        return {}
    if full.get('state') in FINAL:
        cache.cached('taskoteka-final', f'full-{task}', lambda: full, ttl=None, refresh=True)
    elif key and all(listed[k] == full.get(k) for k in ('state', 'try', 'iter')):
        cache.cached('taskoteka-full', key, lambda: full, ttl=FULL_TTL, refresh=True)
    return full


def task_info(task):
    """One task in full ({} if girar doesn't know it); approvals and unmet approvals in the row."""
    full = task_full(task)
    if not full:
        return {}
    full['id'] = full['taskid']
    return {**full, **_row(full, full, denials(full) if full['state'] == 'EPERM' else None)}


def main():
    netlog.enable()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--user', default=USER)
    parser.add_argument('--state')
    parser.add_argument('--repo')
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args()
    rows = task_rows(args.user, args.state, args.repo)
    if args.json:
        print(json.dumps(rows, indent=2, ensure_ascii=False))
        return 0
    width = max([len(r['state']) for r in rows] + [0])
    repo_width = max([len(r['branch']) for r in rows] + [0])
    for r in rows:
        print(f"{r['task']} {r['state'].ljust(width)} {('#' + r['try']).ljust(4)} {r['branch'].ljust(repo_width)} {r['subtasks']}")
    return 0


if __name__ == '__main__':
    sys.exit(main())


def listing(url, pattern):
    """Sorted unique matches of PATTERN in the girar directory listing URL (cached 5 min, 'girar-listing';
    [] while it fails and nothing is cached)."""
    try:
        page = cache.cached('girar-listing', url, lambda: fetch(url), text=True)
    except cache.Unavailable:
        return []
    return sorted(set(re.findall(pattern, page)))


def build_subtasks(task):
    """Subtask numbers of the girar build directory of TASK."""
    return sorted(listing(f'{TASKS_URL}/{task}/build/', r'href="(\d+)/"'), key=int)


RUNNING = ('AWAITING', 'PENDING', 'BUILDING', 'FAILING', 'POSTPONED', 'COMMITTING')


def live_state(task):
    """(state, locked) of TASK straight from girar (`task show`, not cached: taskoteka lags); (None, False) if gone."""
    import subprocess
    out = subprocess.run(['ssh', '-n', settings.girar_host(), 'task', 'show', str(task)],
                         capture_output=True, text=True, timeout=60).stdout
    head = out.splitlines()[0] if out.strip() else ''
    state = re.search(r'\bstate=(\S+)', head)
    return (state[1] if state else None), 'locked=yes' in head


def remove(task, timeout=900, log=print):
    """Remove a girar task: cancel it when it is still running, wait until girar unlocks it (abort takes a
    while), `gita rm`, then check it is gone. True when removed (or already gone). Never for DONE/COMMITTING."""
    import subprocess
    state, locked = live_state(task)
    if state is None:
        log(f'#{task}: already gone')
        return True
    if state in ('DONE', 'COMMITTING'):
        log(f'#{task}: {state}, not removed')
        return False
    if state in RUNNING:
        out = subprocess.run(['gita', 'cancel', str(task)], capture_output=True, text=True, timeout=120)
        log(f'#{task}: {state} -> cancel: {(out.stdout + out.stderr).strip().splitlines()[-1:]}')
    deadline = time.time() + timeout
    while True:
        state, locked = live_state(task)
        if state is None:
            break
        if state not in RUNNING and not locked:
            out = subprocess.run(['gita', 'rm', str(task)], capture_output=True, text=True, timeout=300)
            log(f'#{task}: {state} -> rm: {(out.stdout + out.stderr).strip().splitlines()[-1:]}')
            if out.returncode == 0:
                break
        if time.time() > deadline:
            log(f'#{task}: still {state}{" (locked)" if locked else ""} after {timeout} s, not removed')
            return False
        time.sleep(10)
    time.sleep(3)  # girar task ls lags a moment after rm
    gone = live_state(task)[0] is None
    log(f'#{task}: ' + ('removed' if gone else 'rm ran, but girar still shows it'))
    return gone
