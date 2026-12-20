#!/usr/bin/python3
"""Package groups built together: one girar task, subtasks in group order.

The groups are the maintainer's data: STATE_DIR/manifests/package-groups.json (settings PACKAGE_GROUPS;
PACKAGE_GROUPS_FILE in the environment overrides it, for tests). No file - no groups.

  package_groups.py list            all groups: mode and task order
  package_groups.py show NAME...    groups of packages NAME (or group names), with tests and notes
  package_groups.py ... --json

Modes: together - when any member is updated, the task carries every member (its new version, or a
rebuild/release bump without one); ordered - members updated at the same time share one task in
this order, the others are only checked. Optional members join only when the new versions need them.
A package may be in several groups (libsearpc: seadrive, seafile).
"""

import argparse
import json
import os
import sys
from functools import lru_cache
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import settings  # noqa: E402


def path():
    return Path(os.environ.get('PACKAGE_GROUPS_FILE') or settings.SETTINGS.package_groups_file())


@lru_cache(maxsize=1)
def groups():
    """{group: {mode, order, optional, test, notes, script, update}}."""
    try:
        data = json.loads(path().read_text())['groups']
    except FileNotFoundError:
        return {}
    for name, group in data.items():
        group.setdefault('mode', 'ordered')
        group.setdefault('optional', [])
        group['name'] = name
    return data


def of(package):
    """Groups containing PACKAGE (list, usually of one)."""
    return [group for group in groups().values() if package in group['order']]


def partners(package, required=True):
    """Other members of PACKAGE's groups; required=True leaves out optional members."""
    found = set()
    for group in of(package):
        found.update(m for m in group['order'] if not (required and m in group['optional'] and m != package))
    found.discard(package)
    return found


def required_partners(package):
    """Members that must be in the same task as PACKAGE: other non-optional members of its 'together' groups."""
    found = set()
    for group in of(package):
        if group['mode'] == 'together':
            found.update(m for m in group['order'] if m not in group['optional'])
    found.discard(package)
    return found


def order_key(names):
    """Sort key placing NAMES in group order (dependency first); names outside groups keep name order."""
    position = {}
    for group in groups().values():
        for index, name in enumerate(group['order']):
            if name in names:
                position.setdefault(name, index)
    return lambda name: (position.get(name, 0), name)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('list').add_argument('--json', action='store_true')
    p = sub.add_parser('show')
    p.add_argument('names', nargs='+')
    p.add_argument('--json', action='store_true')
    args = parser.parse_args()
    if args.command == 'list':
        selected = list(groups().values())
    else:
        selected, missing = [], []
        for name in args.names:
            found = [groups()[name]] if name in groups() else of(name)
            selected += [g for g in found if g not in selected]
            if not found:
                missing.append(name)
        for name in missing:
            print(f'{name}: not in any group', file=sys.stderr)
    if args.json:
        print(json.dumps(selected, ensure_ascii=False, indent=2))
        return 0
    for group in selected:
        print(f"{group['name']} [{group['mode']}]: "
              + ' -> '.join(m + (' (optional)' if m in group['optional'] else '') for m in group['order']))
        if args.command == 'show':
            for key in ('update', 'script', 'test', 'notes'):
                if group.get(key):
                    print(f'  {key}: {group[key]}')
    return 0 if selected else 1


if __name__ == '__main__':
    sys.exit(main())
