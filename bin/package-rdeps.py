#!/usr/bin/python3
"""Reverse dependencies of source packages in Sisyphus, from RDB.

Usage: package-rdeps.py [--queue UPDATE_QUEUE] [--max-age HOURS] [--json] [--acl] PKG...

For each source package asks RDB dependencies/what_depends_src twice:
dp_type=binary (packages whose binaries require ours at runtime) and
dp_type=source (packages that need ours to build). Results are cached in
UPDATE_QUEUE/evidence/rdeps/PKG.json and reused while younger than --max-age;
the review board shows them on every card.

--acl marks runtime users whose Sisyphus ACL has @norebuild ("NAME[@norebuild]"):
their maintainers do not accept rebuilds by others, so a soname change must not
rely on rebuilding them - keep a legacy library package instead.
"""

import argparse
import subprocess
import json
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


def fetch(name):
    return {'name': name, 'checked_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
            'runtime': query(name, 'binary'), 'build': query(name, 'source')}


def cached(directory, name, max_age=MAX_AGE_HOURS, refresh=True):
    """Record for NAME in evidence/rdeps (scripts/cache.py: fetched when missing or older than max_age hours,
    the old record while RDB fails); refresh=False only reads what is there (None when nothing)."""
    path = Path(directory) / 'evidence/rdeps' / f'{name}.json'
    if not refresh:
        has, value, _, _ = cache.status('rdb-rdeps', name, path=path)
        return value if has else None
    return cache.cached('rdb-rdeps', name, lambda: fetch(name), path=path, ttl=max_age * 3600, refresh=not max_age)


def norebuild(name):
    """Is @norebuild in the Sisyphus ACL of NAME (cached a day)?"""
    def fetch():
        result = subprocess.run(['ssh', '-n', settings.girar_host(), 'acl', 'sisyphus', name, 'show'],
                                capture_output=True, text=True, timeout=60)
        if result.returncode:
            raise RuntimeError(result.stderr.strip()[-200:] or f'ssh exit {result.returncode}')
        return '@norebuild' in result.stdout.split()
    try:
        return cache.cached('girar-acl', f'sisyphus-{name}', fetch)
    except cache.Unavailable as error:
        print(f'acl {name}: {error}', file=sys.stderr)
        return False


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('packages', nargs='+')
    parser.add_argument('--queue', type=Path, help='UPDATE_QUEUE: cache in evidence/rdeps')
    parser.add_argument('--max-age', type=float, default=MAX_AGE_HOURS)
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--acl', action='store_true', help='mark runtime users with @norebuild in ACL')
    args = parser.parse_args()
    for name in args.packages:
        record = cached(args.queue, name, args.max_age) if args.queue else fetch(name)
        if args.acl:
            record['norebuild'] = [user for user in record['runtime'] if norebuild(user)]
        if args.json:
            print(json.dumps(record, ensure_ascii=False))
            continue
        print(f'{name}: runtime {len(record["runtime"])}, build {len(record["build"])}')
        for kind in ('runtime', 'build'):
            if record[kind]:
                print(f'  {kind}: ' + ' '.join(user + ('[@norebuild]' if user in record.get('norebuild', ()) else '')
                                               for user in record[kind]))
    return 0


if __name__ == '__main__':
    sys.exit(main())
