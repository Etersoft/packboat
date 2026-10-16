#!/usr/bin/python3
"""How a package is built in Sisyphus: from gear (send the tag) or from src.rpm (send with rpmbs -B -u -S).

Usage: package-source.py NAME... [--json]

Decided by the Sisyphus build history (RDB task/progress/find_tasks, DONE tasks), not by the
existence of /gears/L/NAME.git: a stale gear repo stays after a package moved to src.rpm builds
(perl-Gtk2, perl-DBD-InterBase: old gear, years of viy srpm builds and rebuilds of the .src.rpm).
The newest DONE subtask of the package counts, whoever built it: a srpm subtask or a rebuild of a
.src.rpm -> srpm; a gear subtask or a rebuild of /gears/... -> gear. Own builds count too: after a
gear build girar refuses a src.rpm upload ("package update by srpm upload is not possible",
perl-Mail-Box 2026-10-16), so a package once built from gear stays gear. Without such history: /gears exists -> gear,
only /srpms -> srpm, nothing -> none (new package).
Exit code: 0; prints "NAME srpm|gear|none  (evidence)".
"""

import argparse
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import netlog  # noqa: E402
import settings  # noqa: E402
import cache  # noqa: E402
from altrepo_sync import rdb  # noqa: E402

ME = settings.gitery_user()


def heads(kind, name):
    """Branch names of the /gears or /srpms repository of NAME (None when there is no such repository)."""
    url = f'http://git.altlinux.org/{kind}/{name[0].lower()}/{name}.git'
    try:
        result = subprocess.run(['git', 'ls-remote', '--heads', url], capture_output=True, text=True, timeout=60,
                                env={'GIT_TERMINAL_PROMPT': '0', 'PATH': '/usr/bin:/bin'})
    except subprocess.TimeoutExpired:
        raise RuntimeError(f'git ls-remote {url}: timeout')  # not cached as an answer
    if result.returncode:
        return None
    return {line.split('refs/heads/', 1)[1] for line in result.stdout.splitlines() if 'refs/heads/' in line}


def exists(kind, name):
    return heads(kind, name) is not None


def package_source(name, me=ME, fresh=False):
    """{'source': 'srpm'|'gear'|'none', 'evidence': text, 'history': [...]}, cached a day (scripts/cache.py)."""
    return cache.cached('package-source', f'{name}-{me}', lambda: _package_source(name, me), refresh=fresh)


def _package_source(name, me):
    data = rdb('get', '/task/progress/find_tasks', {'input': name, 'branch': 'sisyphus', 'state': ['DONE'],
                                                    'tasks_limit': 30}) or {}
    history = []
    for task in data.get('tasks', []):
        for sub in task.get('subtasks', []):
            source = sub.get('subtask_dir') or sub.get('subtask_srpm') or ''
            package = (sub.get('subtask_srpm_name') or sub.get('subtask_package')
                       or source.rstrip('/').rsplit('/', 1)[-1].removesuffix('.git'))
            if package != name or sub.get('subtask_type') in ('delete', 'copy'):
                continue
            kind = 'srpm' if source.endswith('.src.rpm') or sub.get('subtask_type') == 'srpm' else 'gear'
            history.append({'task': task['task_id'], 'owner': task.get('task_owner'),
                            'type': sub.get('subtask_type'), 'source': source, 'kind': kind})
    history.sort(key=lambda row: -row['task'])
    # the newest DONE build decides, whoever made it: girar refuses a src.rpm upload over a newer gear build
    # ("package update by srpm upload is not possible", perl-Mail-Box after our 3.012) and a gear send over
    # a newer srpm build fails the gears inheritance check
    if history:
        last = history[0]
        who = 'our last build' if last['owner'] == me else f"last build by {last['owner']}"
        return {'source': last['kind'], 'history': history[:6],
                'evidence': f"{who}: task {last['task']} {last['type']} {last['source']}"}
    gears, srpms = heads('gears', name), heads('srpms', name)
    if gears is not None and ('sisyphus' in gears or srpms is None):
        return {'source': 'gear', 'history': history[:6], 'evidence': '/gears repo with a sisyphus branch, no build history'}
    if srpms is not None and gears is not None:  # a stale /gears (old branches only, e.g. p6/t6): src.rpm
        return {'source': 'srpm', 'history': history[:6],
                'evidence': f"/gears has no sisyphus branch ({', '.join(sorted(gears)[:4])}), /srpms has it"}
    if exists('srpms', name):
        return {'source': 'srpm', 'history': history[:6], 'evidence': 'only /srpms history'}
    return {'source': 'none', 'history': history[:6], 'evidence': 'no gear and no srpms: new package'}


def main():
    netlog.enable()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('names', nargs='+')
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args()
    result = {name: package_source(name) for name in args.names}
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    for name, row in result.items():
        hint = '  -> send: rpmbs -B -u -S (src.rpm, no tag)' if row['source'] == 'srpm' else ''
        print(f"{name} {row['source']}  ({row['evidence']}){hint}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
