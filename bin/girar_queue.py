#!/usr/bin/python3
"""The girar build queue of all users, per branch, and how long builds take there.

  girar_queue.py [--json]        the queue now (BUILDING/COMMITTING, AWAITING/PENDING; POSTPONED counted) with
                                 the expected wait per branch
  girar_queue.py poll            one observation: remember the queue, record the builds that finished since the
                                 last poll (the review board does it every minute)
  girar_queue.py stats [--json]  build time per branch from the recorded builds
  girar_queue.py bootstrap       record the finished tasks taskoteka still lists (first statistics)

The queue comes from taskoteka (all users, one request per state, cached a minute). A build that left
BUILDING/COMMITTING since the previous poll is measured from its girar events log (events.TRY.ITER.log: the
first line is the start, the last one the result) and appended to STATE_DIR/manifests/girar-build-stats.jsonl
{task, repo, try, iter, subtasks, start, end, seconds, result, waited}; `waited` is the time from the first poll
that saw the task queued to its start. Estimates per branch use the median time per task and per subtask of the
last builds there.
"""

import argparse
import json
import re
import statistics
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cache  # noqa: E402
import settings  # noqa: E402
from altrepo_sync import taskoteka  # noqa: E402
from jsonstore import locked  # noqa: E402

ACTIVE = ('BUILDING', 'COMMITTING')
QUEUED = ('PENDING', 'AWAITING')
EVENTS = 'https://git.altlinux.org/tasks/{task}/logs/events.{attempt}.{iteration}.log'
STAMP = re.compile(r'^(\d{4}-\w{3}-\d{2} \d{2}:\d{2}:\d{2}) :: (.*)$')
KEEP = 400  # recorded builds per branch used for the estimates


def stats_file():
    return settings.state_dir() / 'manifests/girar-build-stats.jsonl'


def state_file():
    return settings.state_dir() / 'manifests/girar-queue-state.json'


def packages(task):
    """Package names of TASK's subtasks in their order (built, copied, removed: '-name')."""
    subs = task.get('subtasks') or {}
    items = sorted(subs.items(), key=lambda x: int(x[0])) if isinstance(subs, dict) else enumerate(subs)
    names = []
    for _, sub in items:
        name = sub.get('pkgname') or Path(sub.get('dir') or sub.get('srpm') or '').name.removesuffix('.git')
        if sub.get('type') == 'delete' and name:
            name = '-' + name
        if name and name not in names:
            names.append(name)
    return names


def row(task):
    return {'task': task['id'], 'repo': task['repo'], 'state': task['state'], 'owner': task.get('owner'),
            'try': task.get('try'), 'iter': task.get('iter'), 'since': task.get('build_time') or task.get('created'),
            'subtasks': len(task.get('subtasks') or {}), 'test_only': bool(task.get('test_only')),
            'message': task.get('message') or '', 'packages': packages(task),
            'depends': [int(t) for t in task.get('depends') or []]}


def snapshot():
    """{'tasks': [rows of BUILDING/COMMITTING/PENDING/AWAITING], 'postponed': {repo: n}} of all users."""
    def fetch():
        tasks, postponed, waiting = [], {}, []
        for state in ACTIVE + QUEUED + ('POSTPONED',):
            for task in taskoteka('get', '/tasks', {'state': state}) or []:
                if state == 'POSTPONED':
                    postponed[task['repo']] = postponed.get(task['repo'], 0) + 1
                    waiting.append(row(task))
                else:
                    tasks.append(row(task))
        return {'tasks': tasks, 'postponed': postponed, 'postponed_tasks': waiting}
    return cache.cached('girar-queue', 'all', fetch, ttl=50)


def parse_time(text):
    """girar events and taskoteka times are UTC."""
    return datetime.strptime(text, '%Y-%b-%d %H:%M:%S').replace(tzinfo=timezone.utc).timestamp()


def utc(iso):
    return datetime.fromisoformat(iso).replace(tzinfo=timezone.utc).timestamp() if iso else None


def measure(task):
    """{start, end, seconds, result} of a finished try from its events log, or None."""
    url = EVENTS.format(task=task['task'], attempt=task['try'], iteration=task['iter'])
    try:
        text = cache.cached('girar-events', url, lambda: cache.eget(url), text=True)
    except cache.Unavailable:
        return None
    stamps = [STAMP.match(line) for line in text.splitlines()]
    stamps = [m for m in stamps if m]
    if len(stamps) < 2:
        return None
    last = stamps[-1][2]
    result = next((s for s in ('DONE', 'TESTED', 'FAILED', 'EPERM', 'POSTPONED') if s in last.split()), 'unknown')
    start, end = parse_time(stamps[0][1]), parse_time(stamps[-1][1])
    if result == 'unknown' and 'started' not in stamps[0][2]:
        return None
    return {'start': start, 'end': end, 'seconds': int(end - start), 'result': result}


def poll():
    """Compare the queue with the previous poll; record the builds that finished. Returns the new records."""
    now = snapshot()
    current = {t['task']: t for t in now['tasks']}
    records = []
    with locked(state_file(), {}) as state:
        previous = state.get('tasks', {})
        queued_at = state.get('queued_at', {})
        for key, task in list(previous.items()):
            if int(key) in current and current[int(key)]['state'] in ACTIVE and \
                    (current[int(key)]['try'], current[int(key)]['iter']) == (task['try'], task['iter']):
                continue
            if task['state'] in ACTIVE:  # it was building, now it is not (or a new try started): measured
                measured = measure(task)
                if measured:
                    waited = queued_at.get(key)
                    records.append({**{k: task[k] for k in ('task', 'repo', 'try', 'iter', 'subtasks', 'owner')},
                                    **measured, 'waited': int(measured['start'] - waited) if waited else None})
        for task in now['tasks']:
            key = str(task['task'])
            if task['state'] in QUEUED:
                queued_at.setdefault(key, time.time())
        queued_at = {k: v for k, v in queued_at.items() if int(k) in current}
        slots = state.get('slots', {})
        for repo in {t['repo'] for t in now['tasks']}:
            busy = sum(1 for t in now['tasks'] if t['repo'] == repo and t['state'] in ACTIVE)
            slots[repo] = max(slots.get(repo, 1), busy)
        state.clear()
        state.update(tasks={str(t['task']): t for t in now['tasks']}, queued_at=queued_at, at=time.time(), slots=slots)
    if records:
        path = stats_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, 'a') as stream:
            for record in records:
                stream.write(json.dumps(record, ensure_ascii=False) + '\n')
    return records


def bootstrap(limit=40):
    """Measure the finished tasks taskoteka still lists (DONE/TESTED/FAILED/EPERM of all users) that are not
    recorded yet: a first set of statistics before the polls have seen enough builds."""
    known = {(r['task'], r['try'], r['iter']) for r in history()}
    candidates = []
    for state in ('DONE', 'TESTED', 'FAILED', 'EPERM'):
        candidates += [row(task) for task in taskoteka('get', '/tasks', {'state': state}) or []]
    # the latest builds only, a limited number per branch: one events log request each (cached for good)
    candidates.sort(key=lambda t: t['since'] or '', reverse=True)
    taken, records = {}, []
    path = stats_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    for entry in candidates:
        if (entry['task'], entry['try'], entry['iter']) in known or taken.get(entry['repo'], 0) >= limit:
            continue
        taken[entry['repo']] = taken.get(entry['repo'], 0) + 1
        measured = measure(entry)
        if measured and measured['result'] != 'unknown':
            record = {**{k: entry[k] for k in ('task', 'repo', 'try', 'iter', 'subtasks', 'owner')}, **measured, 'waited': None}
            records.append(record)
            with open(path, 'a') as stream:
                stream.write(json.dumps(record, ensure_ascii=False) + '\n')
    return records


def history():
    try:
        return [json.loads(line) for line in stats_file().read_text().splitlines() if line.strip()]
    except (OSError, ValueError):
        return []


def stats():
    """{repo: {'builds', 'median', 'per_subtask', 'p90', 'median_wait'}} from the recorded builds."""
    by_repo = {}
    for record in history():
        by_repo.setdefault(record['repo'], []).append(record)
    result = {}
    for repo, records in by_repo.items():
        records = records[-KEEP:]
        seconds = [r['seconds'] for r in records]
        per = [r['seconds'] / max(1, r.get('subtasks') or 1) for r in records]
        waits = [r['waited'] for r in records if r.get('waited') is not None]
        result[repo] = {'builds': len(records), 'median': int(statistics.median(seconds)),
                        'per_subtask': int(statistics.median(per)),
                        'p90': int(sorted(seconds)[int(len(seconds) * 0.9) - 1 if len(seconds) > 1 else 0]),
                        'median_wait': int(statistics.median(waits)) if waits else None}
    return result


def expected(task, stat):
    """Expected build time of TASK on its branch (seconds), or None without statistics."""
    if not stat:
        return None
    return max(stat['median'] // 2, min(stat['p90'] * 2, stat['per_subtask'] * max(1, task['subtasks'])))


def concurrency():
    """{repo: most builds seen running at once} over the polls (girar-queue-state.json 'slots')."""
    try:
        return json.loads(state_file().read_text()).get('slots', {})
    except (OSError, ValueError):
        return {}


def queue():
    """The queue grouped by branch with estimates: {'repos': [{repo, active, queued, postponed, stat, free_in}], 'at'}."""
    now = snapshot()
    stat = stats()
    repos = {}
    for task in now['tasks']:
        repos.setdefault(task['repo'], {'repo': task['repo'], 'active': [], 'queued': []})
    for repo in now['postponed']:
        repos.setdefault(repo, {'repo': repo, 'active': [], 'queued': []})
    moment = time.time()
    for task in sorted(now['tasks'], key=lambda t: t['since'] or ''):
        entry = repos[task['repo']]
        est = expected(task, stat.get(task['repo']))
        since = utc(task['since'])
        if task['state'] in ACTIVE:
            elapsed = int(moment - since) if since else None
            entry['active'].append({**task, 'elapsed': elapsed, 'expected': est,
                                    'left': max(0, est - elapsed) if est is not None and elapsed is not None else None})
        else:
            entry['queued'].append({**task, 'waiting': int(moment - since) if since else None, 'expected': est})
    for repo, entry in repos.items():
        entry['postponed'] = now['postponed'].get(repo, 0)
        # POSTPONED: not in the build queue at all, waits for the tasks it depends on (gita deps) to be done
        entry['postponed_tasks'] = [t for t in now.get('postponed_tasks', []) if t['repo'] == repo]
        entry['stat'] = stat.get(repo)
        # girar runs several builds of a branch at once: as many slots as were seen busy together lately;
        # every queued task takes the slot that frees first
        entry['slots'] = slots = max(1, len(entry['active']), concurrency().get(repo, 1))
        lefts = [t['left'] for t in entry['active']]
        estimates = [t['expected'] for t in entry['queued']]
        if all(x is not None for x in lefts + estimates):
            free = sorted(lefts + [0] * (slots - len(lefts)))
            for task in entry['queued']:
                task['starts_in'] = free[0]
                free[0] += task['expected']
                free.sort()
            entry['free_in'] = max(free) if entry['queued'] or entry['active'] else 0
            entry['slot_free_in'] = free[0]
        else:
            entry['free_in'] = entry['slot_free_in'] = None
            for task in entry['queued']:
                task['starts_in'] = None
    order = ['sisyphus', 'p11', 'c11f1', 'p10', 'c10f1', 'c10f2', 'c9f2']
    listed = sorted(repos.values(), key=lambda e: (order.index(e['repo']) if e['repo'] in order else 99, e['repo']))
    return {'repos': listed, 'at': datetime.now().strftime('%H:%M:%S')}


def human(seconds):
    if seconds is None:
        return '?'
    seconds = int(seconds)
    if seconds < 90:
        return f'{seconds} с'
    if seconds < 5400:
        return f'{round(seconds / 60)} мин'
    return f'{seconds // 3600} ч {seconds % 3600 // 60:02d} мин'


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('command', nargs='?', default='show', choices=('show', 'poll', 'stats', 'bootstrap'))
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args()
    if args.command == 'poll':
        for record in poll():
            print(f"#{record['task']} {record['repo']} try {record['try']}.{record['iter']}: "
                  f"{human(record['seconds'])} ({record['result']})")
        return 0
    if args.command == 'bootstrap':
        print(f'{len(bootstrap())} builds recorded')
        return 0
    if args.command == 'stats':
        data = stats()
        if args.json:
            print(json.dumps(data, indent=1))
        for repo, s in sorted(data.items()):
            print(f"{repo}: {s['builds']} builds, median {human(s['median'])}, per subtask {human(s['per_subtask'])}, "
                  f"p90 {human(s['p90'])}, wait {human(s['median_wait'])}")
        return 0
    data = queue()
    if args.json:
        print(json.dumps(data, indent=1, ensure_ascii=False))
        return 0
    for entry in data['repos']:
        print(f"{entry['repo']}: building {len(entry['active'])}, queued {len(entry['queued'])}, postponed "
              f"{entry['postponed']}, free in ~{human(entry['free_in'])}")
        for task in entry['active']:
            print(f"   * #{task['task']} {task['owner']} {task['state']} {human(task['elapsed'])} of ~{human(task['expected'])}")
        for task in entry['queued']:
            print(f"     #{task['task']} {task['owner']} {task['state']} starts in ~{human(task['starts_in'])}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
