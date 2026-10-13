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
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import netlog  # noqa: E402
netlog.enable()  # log external requests (urllib, eget, ssh) with the caller

ROOT = Path(__file__).resolve().parent.parent
FINAL = {'done', 'up-to-date', 'ignored'}


def queue_module():
    spec = importlib.util.spec_from_file_location('package_update_queue', ROOT / 'scripts/package-update-queue.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def sisyphus_version(name):
    url = 'https://rdb.altlinux.org/api/site/source_package_versions?' + urllib.parse.urlencode({'name': name})
    for attempt in range(3):  # RDB drops part of a burst of parallel requests
        try:
            with urllib.request.urlopen(url, timeout=60) as f:
                versions = json.load(f).get('versions', [])
            return next((v['version'] for v in versions if v.get('branch') == 'sisyphus'), None)
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return None
        except Exception:
            pass
        time.sleep(2 * (attempt + 1))
    return None


def task_state(task):
    """girar task state from the tasks API (DONE before RDB shows the version)."""
    try:
        with urllib.request.urlopen(f'https://git.altlinux.org/tasks/api/tasks/{task}', timeout=30) as f:
            return json.load(f).get('state')
    except Exception:
        return None


def cards(board):
    """(package, version, task) for every package line "NAME OLD -> NEW" of a card."""
    latest = {}  # a package on several cards (resent, alt2): the newest task wins
    for card in board.get('tasks', []):
        for line in card.get('packages', []):
            m = re.match(r'(\S+) .*?->\s*(\S+)', line) or re.match(r'(\S+) (\S+) \(new package\)', line)
            if m and int(card['task']) > latest.get(m[1], (None, 0))[1]:
                latest[m[1]] = (re.sub(r'-alt[\d.]+$', '', m[2]), int(card['task']))
    for name, (version, task) in latest.items():
        yield name, version, task


def sync(directory, dry_run=False):
    board = json.loads((directory / 'review-board.json').read_text())
    overrides_path = directory / 'manual-overrides.json'
    overrides = json.loads(overrides_path.read_text())
    inventory = {p['name']: p for p in json.loads((directory / 'inventory.json').read_text())['packages']}
    changed = []
    for name, version, task in cards(board):
        if name not in inventory:
            continue
        row = overrides.setdefault(name, {})
        state = task_state(task)
        status = 'done' if state == 'DONE' or sisyphus_version(name) == version else 'tested'
        if row.get('status') == status and str(row.get('existing_task')) == str(task):
            continue
        row.update(status=status, existing_task=str(task), target_version=version,
                   reason=f'girar task {task} ({status})')
        row.setdefault('execution', {})['task'] = task
        row.pop('user_hold', None)
        changed.append(f'{name} {version} -> {status} #{task}')
    # packages published some other way (earlier rounds, by hand): Sisyphus already has the target
    queue = queue_module()
    carded = {name for name, _, _ in cards(board)}
    candidates = [p for p in inventory.values() if p.get('status') not in FINAL and p.get('target_version')
                  and p['name'] not in carded]
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=4) as pool:
        versions = dict(zip([p['name'] for p in candidates], pool.map(lambda p: sisyphus_version(p['name']), candidates)))
    for package in candidates:
        current = versions.get(package['name'])
        if current and queue.compare_versions(current, package['target_version']) in (0, 1):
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
    directory = args.directory or sorted((ROOT / 'manifests').glob('updates-*'))[-1]
    for line in sync(directory, args.dry_run):
        print(line)
    return 0


if __name__ == '__main__':
    sys.exit(main())
