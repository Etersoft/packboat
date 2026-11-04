#!/usr/bin/python3
"""Reverse dependencies of source packages in an ALT branch, from RDB.

Usage: package-rdeps.py [--queue UPDATE_QUEUE] [--branch BRANCH] [--max-age HOURS] [--json] [--acl] PKG...

For each source package asks RDB dependencies/what_depends_src twice:
dp_type=binary (packages whose binaries require ours at runtime) and
dp_type=source (packages that need ours to build). Results are cached in
UPDATE_QUEUE/evidence/rdeps/PKG.json (other branches: rdeps/BRANCH/PKG.json)
and reused while younger than --max-age (12 hours by default). The review board
shares this cache between cards and the on-demand FTBFS dependency button.
RDB resolves all binary subpackages of the requested source and returns source
packages of their consumers; duplicate consumer names are collapsed.

--acl marks runtime users whose Sisyphus ACL has @norebuild ("NAME[@norebuild]"):
their maintainers do not accept rebuilds by others, so a soname change must not
rely on rebuilding them - keep a legacy library package instead.
"""

import argparse
import subprocess
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cache  # noqa: E402
import netlog  # noqa: E402
import settings  # noqa: E402
from altrepo_sync import rdb  # noqa: E402
netlog.enable()  # log external requests (urllib, eget, ssh) with the caller

API = '/dependencies/what_depends_src'
MAX_AGE_HOURS = 12


def query(name, dp_type, branch='sisyphus'):
    data = rdb('get', API, {'name': name, 'branch': branch, 'dp_type': dp_type}, timeout=300)
    if data is None:  # RDB answers 404 when nothing depends on the package (or it is new)
        return []
    if 'dependencies' not in data:
        raise ValueError(f'{name}: {data.get("message", "unexpected RDB answer")}')
    return sorted({d['name'] for d in data['dependencies']} - {name})


def fetch(name, branch='sisyphus'):
    return {'name': name, 'branch': branch, 'checked_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
            'runtime': query(name, 'binary', branch), 'build': query(name, 'source', branch)}


def cache_location(directory, name, branch='sisyphus'):
    """Keep existing Sisyphus evidence; isolate other branches and reject path components."""
    branch = branch.lower()
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9+_.-]*', name):
        raise ValueError('invalid package name')
    if not re.fullmatch(r'[a-z0-9][a-z0-9_-]*', branch):
        raise ValueError('invalid branch')
    base = Path(directory) / 'evidence/rdeps'
    return (name, base / f'{name}.json') if branch == 'sisyphus' else (
        f'{branch}:{name}', base / branch / f'{name}.json')


def cached(directory, name, max_age=MAX_AGE_HOURS, refresh=True, branch='sisyphus'):
    """Read the shared 12-hour cache; keep the last good record when RDB fails."""
    branch = branch.lower()
    key, path = cache_location(directory, name, branch)
    if not refresh:
        has, value, _, _ = cache.status('rdb-rdeps', key, path=path)
        return value if has else None
    return cache.cached('rdb-rdeps', key, lambda: fetch(name, branch), path=path,
                        ttl=max_age * 3600, refresh=not max_age)


def acl(name):
    """Members of the Sisyphus ACL of NAME (cached a day); None when girar does not answer."""
    def fetch():
        result = subprocess.run(['ssh', '-n', settings.girar_host(), 'acl', 'sisyphus', name, 'show'],
                                capture_output=True, text=True, timeout=60)
        if result.returncode:
            raise RuntimeError(result.stderr.strip()[-200:] or f'ssh exit {result.returncode}')
        return result.stdout.split()
    try:
        return cache.cached('girar-acl-members', f'sisyphus-{name}', fetch)
    except cache.Unavailable as error:
        print(f'acl {name}: {error}', file=sys.stderr)
        return None


def norebuild(name):
    """Is @norebuild in the Sisyphus ACL of NAME?"""
    return '@norebuild' in (acl(name) or ())


def can_rebuild(name):
    """May we rebuild NAME: we or @everybody are in its ACL and it has no @norebuild (unknown: no)."""
    members = acl(name)
    return bool(members) and '@norebuild' not in members and (
        settings.nick() in members or '@everybody' in members)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('packages', nargs='+')
    parser.add_argument('--queue', type=Path, help='UPDATE_QUEUE: cache in evidence/rdeps')
    parser.add_argument('--branch', default='sisyphus')
    parser.add_argument('--max-age', type=float, default=MAX_AGE_HOURS)
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--acl', action='store_true', help='mark runtime users with @norebuild or without our rebuild rights; say whether a legacy package is needed')
    args = parser.parse_args()
    for name in args.packages:
        record = cached(args.queue, name, args.max_age, branch=args.branch) if args.queue else fetch(name, args.branch)
        if args.acl:
            record['norebuild'] = [user for user in record['runtime'] if norebuild(user)]
            record['no_rights'] = [user for user in record['runtime'] if not can_rebuild(user)]
            # docs/shared-libs-policy.md: more than 3 runtime users or one we may not rebuild -> legacy package
            record['legacy_needed'] = len(record['runtime']) > 3 or bool(record['no_rights'])
        if args.json:
            print(json.dumps(record, ensure_ascii=False))
            continue
        print(f'{name}: runtime {len(record["runtime"])}, build {len(record["build"])}')
        for kind in ('runtime', 'build'):
            if record[kind]:
                print(f'  {kind}: ' + ' '.join(user + ('[@norebuild]' if user in record.get('norebuild', ()) else
                                                       '[no rights]' if user in record.get('no_rights', ()) else '')
                                               for user in record[kind]))
        if args.acl:
            print('  on a soname change: ' + ('keep the old soname in a legacy package, do not rebuild the users'
                                              if record['legacy_needed'] else 'the users may be rebuilt in the task'))
    return 0


if __name__ == '__main__':
    sys.exit(main())
