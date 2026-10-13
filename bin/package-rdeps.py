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
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import netlog  # noqa: E402
netlog.enable()  # log external requests (urllib, eget, ssh) with the caller

API = 'https://rdb.altlinux.org/api/dependencies/what_depends_src'
MAX_AGE_HOURS = 12


def query(name, dp_type, branch='sisyphus'):
    url = API + '?' + urllib.parse.urlencode({'name': name, 'branch': branch, 'dp_type': dp_type})
    try:
        with urllib.request.urlopen(url, timeout=300) as f:
            data = json.load(f)
    except urllib.error.HTTPError as error:
        if error.code == 404:  # RDB answers 404 when nothing depends on the package (or it is new)
            return []
        raise
    if 'dependencies' not in data:
        raise ValueError(f'{name}: {data.get("message", "unexpected RDB answer")}')
    return sorted({d['name'] for d in data['dependencies']} - {name})


def fetch(name):
    return {'name': name, 'checked_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
            'runtime': query(name, 'binary'), 'build': query(name, 'source')}


def cached(directory, name, max_age=MAX_AGE_HOURS, refresh=True):
    """Cached record for NAME; fetched (and stored) when missing or older than max_age hours."""
    path = Path(directory) / 'evidence/rdeps' / f'{name}.json'
    try:
        record = json.loads(path.read_text())
        if time.time() - path.stat().st_mtime < max_age * 3600 or not refresh:
            return record
    except (OSError, ValueError):
        if not refresh:
            return None
    record = fetch(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(record, ensure_ascii=False, indent=1) + '\n')
    tmp.replace(path)
    return record


def norebuild(name):
    acl = subprocess.run(['ssh', '-n', 'gyle', 'acl', 'sisyphus', name, 'show'],
                         capture_output=True, text=True, timeout=60).stdout
    return '@norebuild' in acl.split()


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
