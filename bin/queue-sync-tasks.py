#!/usr/bin/python3
"""Record girar tasks of the review board in the update queue.

Usage: queue-sync-tasks.py [UPDATE_QUEUE] [--dry-run]

Every package on a review-board card gets status "tested" with its task in
manual-overrides.json, or "done" once its girar task is DONE (tasks API; RDB
publishes the new version with a delay) or Sisyphus has the target version. Any
other package that is not done yet (blocked, built, in progress, ready, held...)
also becomes "done" when Sisyphus already has its target version or newer
(RDB), so stale statuses of packages published long ago disappear. The inventory is
then re-rendered offline. Without this the queue keeps showing published
packages as "built"/"in progress" (rpmbs -B -u does not record anything).
The review board runs it on every queue refresh.
"""

import argparse
import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import netlog  # noqa: E402
import cache  # noqa: E402
from altrepo_sync import taskoteka, versions  # noqa: E402
from girar_tasks import task_rows  # noqa: E402
netlog.enable()  # log external requests (urllib, eget, ssh) with the caller

ROOT = Path(__file__).resolve().parent.parent
import settings  # noqa: E402
FINAL = {'done', 'up-to-date', 'ignored'}


def queue_module():
    spec = importlib.util.spec_from_file_location('package_update_queue', ROOT / 'scripts/package-update-queue.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def sisyphus_version(name, release=False):
    """Sisyphus version (VERSION-RELEASE with release) of NAME in RDB (None: unknown, 404 or RDB unavailable),
    cached 10 min (scripts/cache.py)."""
    return _sisyphus(versions([name]).get(name), release)


def _sisyphus(data, release=False):
    if not data or isinstance(data, BaseException):
        return None
    return next((f"{v['version']}-{v['release']}" if release else v['version']
                 for v in data.get('versions', []) if v.get('branch') == 'sisyphus'), None)


_open = None


def task_state(task):
    """girar task state (DONE before RDB shows the version): our open tasks come from one task list request;
    a task missing there is asked alone, and DONE/DELETED - final - is remembered for good."""
    global _open
    if _open is None:
        try:
            _open = {int(row['task']): row['state'] for row in task_rows()}
        except Exception:
            _open = {}
    if int(task) in _open:
        return _open[int(task)]
    try:
        return cache.cached('taskoteka-final', task, lambda: _final_state(task), ttl=None)
    except cache.Unavailable:
        return None


def _final_state(task):
    state = (taskoteka('tasks', task_id=int(task)) or {}).get('state') or 'DELETED'
    if state not in ('DONE', 'DELETED'):
        raise RuntimeError(f'#{task} is {state}: not final, not cached')  # backoff, asked again later
    return state


def cards(board):
    """(package, version, task, evr) for every package line "NAME OLD -> NEW" of a card;
    evr is NEW as written (with -altN when the card gives the release)."""
    latest = {}  # a package on several cards (resent, alt2): the newest task wins
    for card in board.get('tasks', []):
        for line in card.get('packages', []):
            m = re.match(r'(\S+) .*?->\s*(\S+)', line) or re.match(r'(\S+) (\S+) \(new package\)', line)
            if m and int(card['task']) > latest.get(m[1], (None, 0))[1]:
                latest[m[1]] = (re.sub(r'-alt[\d.]+$', '', m[2]), int(card['task']), m[2])
    for name, (version, task, evr) in latest.items():
        yield name, version, task, evr


def sync(directory, dry_run=False):
    # a new queue has neither cards nor overrides yet
    board_path, overrides_path = directory / 'review-board.json', directory / 'manual-overrides.json'
    from board_store import read as read_board
    board = read_board(board_path) if board_path.exists() else {'tasks': []}
    overrides = json.loads(overrides_path.read_text()) if overrides_path.exists() else {}
    inventory = {p['name']: p for p in json.loads((directory / 'inventory.json').read_text())['packages']}
    changed = []
    for name, version, task, evr in cards(board):
        if name not in inventory:
            continue
        row = overrides.setdefault(name, {})
        if row.get('status') == 'done' and str(row.get('existing_task')) == str(task):
            continue  # already recorded as done: nothing to ask
        if any(str(old.get('existing_task')) == str(task) for old in inventory[name].get('history') or []):
            continue  # its work was archived when a newer upstream release opened a new cycle
        state = task_state(task)
        # a release-only build (bug fix, NMU: 6.0.2-alt1 -> 6.0.2-alt2) is in Sisyphus only with its release
        in_sisyphus = (sisyphus_version(name, release=True) == evr if '-alt' in evr
                       else sisyphus_version(name) == version)
        if state == 'DELETED' and not in_sisyphus:
            continue  # a removed task proves nothing; the rows loop below frees the package
        status = 'done' if state == 'DONE' or in_sisyphus else 'failed' if state == 'FAILED' else 'tested'
        if row.get('status') == status and str(row.get('existing_task')) == str(task):
            continue
        row.update(status=status, existing_task=str(task), target_version=version,
                   reason=f'girar task {task} ({status})')
        row.setdefault('execution', {})['task'] = task
        row.pop('user_hold', None)
        changed.append(f'{name} {version} -> {status} #{task}')
    # tested rows without a card (earlier rounds): done once their task is DONE
    # a card names its own task: a row recording another (newer) task of the package is followed here too
    # (taskflow: card #436453, row #440594 DONE stayed «tested»)
    carded_names = {name for name, _version, task, _evr in cards(board)
                    if str(task) == str(overrides.get(name, {}).get('existing_task') or '').split(',')[0]}
    for name, row in overrides.items():
        task = str(row.get('existing_task') or '').split(',')[0]
        if row.get('status') not in ('tested', 'failed') or not task.isdigit():
            continue
        state = task_state(task)
        if state == 'DONE' and name not in carded_names:
            row.update(status='done', reason=f'girar task {task} (done)')
            changed.append(f'{name} tested -> done #{task}')
        elif state == 'DELETED':
            # lav 2026-11-26 («может таких пометок много?»): quazip-qt6, perl-podlators kept «tested» for a
            # removed task; the package returns to the generated status (ready/up-to-date) of the next refresh
            for key in ('status', 'existing_task', 'execution', 'build', 'review'):
                row.pop(key, None)
            row['reason'] = f'girar task {task} was removed'
            changed.append(f'{name} -> free (task #{task} removed)')
        elif state == 'FAILED' and row.get('status') != 'failed':
            # xarray, tdlib: a FAILED task is not «tested»: show it as failed so the work is picked up again
            row.update(status='failed', reason=f'girar task {task} FAILED: fix and resend into it')
            changed.append(f'{name} tested -> failed #{task}')
    # packages published some other way (earlier rounds, by hand): Sisyphus already has the target
    queue = queue_module()
    carded = {name for name, *_ in cards(board)}
    candidates = [p for p in inventory.values() if p.get('status') not in FINAL and p.get('target_version')
                  and p['name'] not in carded]
    # hundreds of names every board refresh: an hour-old answer is enough to notice a publication
    current_versions = {name: _sisyphus(data) for name, data in
                        versions([p['name'] for p in candidates], ttl=cache.HOUR).items()}
    for package in candidates:
        current = current_versions.get(package['name'])
        if current and queue.compare_target(package['target_version'], current, package.get('ecosystem')) in (0, -1):
            row = overrides.setdefault(package['name'], {})
            for key in ('execution', 'build', 'review', 'user_hold'):
                row.pop(key, None)
            row.update(status='done', target_version=package['target_version'],
                       reason=f'Sisyphus already has {current} (target {package["target_version"]})')
            changed.append(f'{package["name"]} {package["status"]} -> done (Sisyphus {current})')
    if changed and not dry_run:
        tmp = overrides_path.with_suffix('.tmp')
        tmp.write_text(json.dumps(overrides, indent=2, ensure_ascii=False) + '\n')
        tmp.replace(overrides_path)
        subprocess.run([sys.executable, str(ROOT / 'scripts/package-update-queue.py'), str(directory)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    return changed


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('directory', nargs='?', type=Path)
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args()
    directory = args.directory or settings.require_queue()
    for line in sync(directory, args.dry_run):
        print(line)
    return 0


if __name__ == '__main__':
    sys.exit(main())
