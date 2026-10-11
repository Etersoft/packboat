#!/usr/bin/python3
"""Record girar tasks of the review board in the update queue.

Usage: queue-sync-tasks.py [UPDATE_QUEUE] [--dry-run]

Every package on a review-board card (review-board.json "tasks", plus "done"
cards) gets status "tested" with its task in manual-overrides.json, or "done"
once Sisyphus has the target version (checked through RDB). The inventory is
then re-rendered offline. Without this the queue keeps showing published
packages as "built"/"in progress" (rpmbs -B -u does not record anything).
The review board runs it on every queue refresh.
"""

import argparse
import json
import re
import subprocess
import sys
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def sisyphus_version(name):
    url = 'https://rdb.altlinux.org/api/site/source_package_versions?' + urllib.parse.urlencode({'name': name})
    try:
        with urllib.request.urlopen(url, timeout=60) as f:
            versions = json.load(f).get('versions', [])
    except Exception:
        return None
    return next((v['version'] for v in versions if v.get('branch') == 'sisyphus'), None)


def cards(board):
    """(package, version, task) for every package line "NAME OLD -> NEW" of a card."""
    for card in board.get('tasks', []):
        for line in card.get('packages', []):
            m = re.match(r'(\S+) .*?->\s*(\S+)', line) or re.match(r'(\S+) (\S+) \(new package\)', line)
            if m:
                yield m[1], m[2], int(card['task'])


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
        status = 'done' if sisyphus_version(name) == version else 'tested'
        if row.get('status') == status and str(row.get('existing_task')) == str(task):
            continue
        row.update(status=status, existing_task=str(task), target_version=version,
                   reason=f'girar task {task} ({status})')
        row.setdefault('execution', {})['task'] = task
        row.pop('user_hold', None)
        changed.append(f'{name} {version} -> {status} #{task}')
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
