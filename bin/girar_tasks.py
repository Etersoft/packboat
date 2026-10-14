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
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import netlog  # noqa: E402
import settings  # noqa: E402
from altrepo_sync import dump, run, taskoteka  # noqa: E402

TASKS_URL = 'https://git.altlinux.org/tasks'
USER = settings.gitery_user()  # girar login: GITERY_USER, else the MAINTAINER nick
FULL_TTL = 120  # s: a full record is reused while state/try/iter are the same (approvals may lag that long)
_full = {}      # id -> (state, try, iter, time, record)
_denials = {}   # (id, try, iter) -> unmet approvals of that run (the log does not change)


def fetch(url):
    try:
        with urllib.request.urlopen(url, timeout=10) as reply:
            return reply.read().decode(errors='replace')
    except OSError:
        return ''


def denials(task):
    """{subtask: ('any', [builders]) or ('all', [groups])} from the acl check of the last run."""
    key = (task['id'], task['try'], task['iter'])
    if key not in _denials:
        _denials[key] = _read_denials(task)
    return _denials[key]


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
    """Full records and unmet approvals of TESTED/EPERM tasks, concurrently (cached, see FULL_TTL)."""
    wanted = [t for t in tasks if t['state'] in ('TESTED', 'EPERM')]
    now = time.time()

    async def gather(repo):
        async def one(task):
            cached = _full.get(task['id'])
            if (not fresh and cached and cached[:3] == (task['state'], task['try'], task['iter'])
                    and now - cached[3] < FULL_TTL):
                full = cached[4]
            else:
                full = dump(await repo.taskoteka.tasks(task_id=task['id']))
                _full[task['id']] = (task['state'], task['try'], task['iter'], now, full)
            unmet = await asyncio.to_thread(denials, task) if task['state'] == 'EPERM' else {}
            return task['id'], full, unmet
        return await asyncio.gather(*(one(t) for t in wanted), return_exceptions=True)
    result = {}
    for item in run(gather) if wanted else []:
        if not isinstance(item, BaseException):
            result[item[0]] = item[1:]
    return result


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
        items.append({'id': int(number), 'type': kind, 'pkgname': package, 'tag': tag, 'dir': sub.get('dir'),
                      'srpm': sub.get('srpm'), 'copy_repo': sub.get('copy_repo'), 'approved_by': approved,
                      'disapproved_by': sub.get('disapproved_by') or [], 'need': need, 'build': sub.get('build') or {}})
    return {'task': task['id'], 'state': task['state'], 'try': attempt, 'branch': task['repo'],
            'subtasks': ' '.join(words), 'owner': task.get('owner'), 'created': task.get('created'),
            'build_time': task.get('build_time'), 'message': task.get('message'),
            'test_only': bool(task.get('test_only')), 'depends': (full or {}).get('depends', []), 'items': items}


def task_rows(user=USER, state=None, repo=None, fresh=False):
    """Tasks like `gita ls` (state None: girar's default, i.e. not DONE; 'ALL' for all);
    fresh: re-read the full records (approvals) instead of reusing them for FULL_TTL."""
    params = {'user': user}
    if state:
        params['state'] = state
    if repo:
        params['repo'] = repo
    tasks = taskoteka('get', '/tasks', params)
    if tasks is None:
        return []
    details = _details(tasks, fresh)
    return [_row(task, *details.get(task['id'], ())) for task in tasks]


def full_tasks(user=USER, state=None, repo=None):
    """Full records (as `task ls --json`: taskid, updated, subtasks with approved_by...) of the tasks
    of USER, requested concurrently."""
    params = {k: v for k, v in (('user', user), ('state', state), ('repo', repo)) if v}
    ids = taskoteka('get', '/tasks', {**params, 'brief': 'true'}) or []

    async def gather(repo_):
        return await asyncio.gather(*(repo_.taskoteka.tasks(task_id=i) for i in ids), return_exceptions=True)
    return [dump(task) for task in (run(gather) if ids else []) if not isinstance(task, BaseException)]


def task_info(task):
    """One task in full ({} if girar doesn't know it); approvals and unmet approvals in the row."""
    full = taskoteka('tasks', task_id=int(task))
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
