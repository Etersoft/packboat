#!/usr/bin/env python3
"""Open ALT Bugzilla bugs of source packages with full comment text.

  package-bugs.py PACKAGE...                 print bugs as markdown
  package-bugs.py --task TASK                packages of a girar task (altrepo/taskoteka)
  package-bugs.py --queue UPDATE_QUEUE [--status ready,in-progress,built,tested]
                                             all manifest packages in these statuses

The bug list comes from RDB (bug/bugzilla_by_package, open, all products: Sisyphus and branches), the text
from Bugzilla through lavtomate (scripts/lavtomate_api.py). With --queue (or --write UPDATE_QUEUE) the result is
saved to UPDATE_QUEUE/evidence/bugs/PACKAGE.md, and a pointer is appended once to
history/PACKAGE.md of this repository (one history per package) so update/review agents see it.
"""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cache  # noqa: E402
import netlog  # noqa: E402
import settings  # noqa: E402
from altrepo_sync import rdb, taskoteka  # noqa: E402
from lavtomate_api import bug_comments  # noqa: E402

netlog.enable()  # log external requests (altrepo, eget, ssh) with the caller
RDB = 'https://rdb.altlinux.org/api/'
BUGZILLA = 'https://bugzilla.altlinux.org/'


def open_bugs(name):
    try:  # None: RDB answers 404 when a package has no bugs
        data = rdb('get', '/bug/bugzilla_by_package',  # all products: Sisyphus and branches
                   {'package_name': name, 'package_type': 'source', 'status': 'open'})
    except Exception as error:
        raise RuntimeError(f'{RDB}bug/bugzilla_by_package {name}: {error!r}')
    return (data or {}).get('bugs') or []


def comments(bug_id):
    """Comments through lavtomate (bugzilla.altlinux.org shows scripts a JS security check), cached an hour."""
    return cache.cached('bugzilla-comments', bug_id, lambda: [dict(comment, creator=comment.get('author', ''))
                                                               for comment in bug_comments(bug_id)])


def markdown(name, bugs):
    lines = [f'# Open bugs: {name}', '']
    if not bugs:
        return '\n'.join(lines + ['No open bugs.', ''])
    for bug in bugs:
        product = '' if bug.get('product') in (None, 'Sisyphus') else f' ({bug["product"]})'
        lines += [f'## #{bug["id"]} [{bug["status"]}]{product} {bug["summary"]}',
                  f'{BUGZILLA}{bug["id"]} · assignee {bug["assignee"]} · reporter {bug["reporter"]}'
                  f' · changed {bug["last_changed"][:10]}', '']
        try:
            found = comments(bug['id'])
        except Exception as error:  # no lavtomate client or login: the list stays, the texts are missing
            lines += [f'(текст бага недоступен: {error})', '']
            continue
        for comment in found:
            lines += [f'--- #{comment["count"]} {comment["creator"]} {comment["creation_time"][:10]}',
                      comment['text'].rstrip(), '']
    lines += ['Decide for each bug: fixed by this update (verify, then `(closes: #N)` in changelog),',
              'fixable by a spec change in this update, or not related (say why in the build history).', '']
    return '\n'.join(lines)


def task_packages(task):
    data = cache.cached('taskoteka-task', task, lambda: taskoteka('tasks', task_id=int(task)), stale=False)
    if not data:
        raise RuntimeError(f'Task {task} not found in taskoteka')
    names = [sub.get('pkgname') or (sub.get('dir') or '').rstrip('/').rsplit('/', 1)[-1].removesuffix('.git')
             for sub in (data.get('subtasks') or {}).values()]
    return list(dict.fromkeys(name for name in names if name))


def queue_packages(queue, statuses):
    inventory = json.loads((queue / 'inventory.json').read_text())
    return [row['name'] for row in inventory['packages'] if row.get('status') in statuses]


def save(queue, name, text, bugs):
    path = queue / 'evidence/bugs' / f'{name}.md'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    history = settings.history_dir() / f'{name}.md'
    marker = str(path)
    if bugs and (not history.exists() or marker not in history.read_text()):
        history.parent.mkdir(parents=True, exist_ok=True)
        ids = ', '.join(f'#{bug["id"]}' for bug in bugs)
        with open(history, 'a') as stream:
            if not history.stat().st_size:
                stream.write(f'# {name}\n\n')
            stream.write(f'- Открытые баги {ids}: текст в {marker} — разобрать в этом обновлении.\n')
    return path


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('packages', nargs='*')
    parser.add_argument('--task', type=int)
    parser.add_argument('--queue', type=Path, help='take packages from the manifest and write evidence')
    parser.add_argument('--write', type=Path, help='UPDATE_QUEUE to write evidence for given packages')
    parser.add_argument('--status', default='ready,in-progress,built,tested')
    args = parser.parse_args()
    names = list(args.packages)
    if args.task:
        names += task_packages(args.task)
    if args.queue:
        names += queue_packages(args.queue, set(args.status.split(',')))
    if not names:
        parser.error('no packages')
    queue = args.queue or args.write
    found = 0
    for name in dict.fromkeys(names):
        try:  # the same evidence/bugs/NAME.json the board shows, at most an hour old here
            record = cache.cached('rdb-bugs', name, lambda name=name: {
                'checked_at': datetime.now(timezone.utc).isoformat(timespec='seconds'), 'bugs': open_bugs(name)},
                path=queue / 'evidence/bugs' / f'{name}.json' if queue else None, ttl=cache.HOUR)
            bugs = record['bugs']
            text = markdown(name, bugs)
        except (cache.Unavailable, RuntimeError, ValueError, KeyError) as error:
            print(f'{name}: {error}', file=sys.stderr)
            continue
        found += len(bugs)
        if queue:
            path = save(queue, name, text, bugs)
            print(f'{name}: {len(bugs)} open' + (f' -> {path}' if bugs else ''))
        elif bugs:
            print(text)
        else:
            print(f'{name}: no open bugs')
    return 0


if __name__ == '__main__':
    sys.exit(main())
