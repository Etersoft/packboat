#!/usr/bin/python3
"""Personal gitery repositories that can go: their latest release tag is already published.

  gitery-cleanup.py [--older-than DAYS] [--include-srpm] [--sizes] [--only NAME...] [--json]   report (nothing removed)
  gitery-cleanup.py --delete [--limit N] [...]                                                   remove the «published» ones

A repository /people/USER/packages/NAME.git is «published» when its latest release tag (NAME-less EVR tag, the
newest by rpm order) is in /gears/X/NAME.git as the same tag object, i.e. girar built it into Sisyphus.
With --include-srpm a repository without that gear tag counts too when Sisyphus (RDB) has that release or a newer
one (packages built from src.rpm). It is kept when:
  - an open girar task of ours (any branch) builds from it;
  - a branch head is not the tagged commit (work after the release lives only there);
  - it changed less than --older-than days ago (default 7);
  - it has no release tag.
The personal repo is only staging: the published release stays in /gears, the local checkout keeps everything, and
`rpmbs`/`gpush` recreate the repo on the next send. --delete runs `ssh gitery rm-db packages/NAME.git` per repo and
appends to STATE_DIR/manifests/gitery-cleanup.jsonl. Quota: scripts/girar_quota.py.
"""

import argparse
import concurrent.futures
import importlib.util
import json
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import settings  # noqa: E402
from altrepo_sync import versions  # noqa: E402
from girar_tasks import task_rows  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
GEARS = 'https://git.altlinux.org/gears'
TAG = re.compile(r'^(?:\d+:)?[0-9][^-]*-alt[^-]*$')  # EVR release tags: 1.2.3-alt1, 1:2.0-alt0.1


def queue_module():
    spec = importlib.util.spec_from_file_location('package_update_queue', ROOT / 'scripts/package-update-queue.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def evr_cmp(cmp, left, right):
    le, _, lv = left.rpartition(':') if ':' in left else ('0', '', left)
    re_, _, rv = right.rpartition(':') if ':' in right else ('0', '', right)
    if int(le or 0) != int(re_ or 0):
        return 1 if int(le or 0) > int(re_ or 0) else -1
    a, _, ar = lv.rpartition('-')
    b, _, br = rv.rpartition('-')
    return cmp(a, b) or cmp(ar, br)


def run(args, timeout=60, tries=3):
    for attempt in range(tries):
        try:
            result = subprocess.run(args, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            result = None
        if result is not None and not result.returncode:
            return result.stdout
        time.sleep(2 * (attempt + 1))  # gitery refuses many ssh connections in a row now and then
    return None


def list_repos():
    """[(name, mtime)] of the personal packages; mtime from `ls` (date of the last change of the repo dir)."""
    out = run(['ssh', '-n', settings.gitery_host(), 'ls', 'packages']) or ''
    repos = []
    for line in out.splitlines():
        words = line.split()
        if not words or not words[-1].endswith('.git'):
            continue
        stamp = ' '.join(words[-4:-1])  # "Feb 27  2026" or "Oct 18 22:41"
        try:
            moment = datetime.strptime(stamp, '%b %d %Y') if ':' not in stamp else \
                datetime.strptime(f'{stamp} {datetime.now().year}', '%b %d %H:%M %Y')
        except ValueError:
            moment = None
        repos.append((words[-1].removesuffix('.git'), moment))
    return repos


def refs(url):
    """{ref: object} of a remote (tags as tag objects, peeled ones under ref^{})."""
    out = run(['git', 'ls-remote', url])
    if out is None:
        return None
    return {ref: sha for sha, ref in (line.split('\t', 1) for line in out.splitlines() if '\t' in line)}


def check(name, mtime, busy, cmp, older_than):
    gitery = refs(f'{settings.gitery_host()}:/people/{settings.gitery_user()}/packages/{name}.git')
    row = {'name': name, 'changed': mtime.strftime('%Y-%m-%d') if mtime else None}
    if gitery is None:
        return {**row, 'state': 'error', 'why': 'git ls-remote gitery failed'}
    tags = [r.removeprefix('refs/tags/') for r in gitery if r.startswith('refs/tags/') and not r.endswith('^{}')]
    tags = [t for t in tags if TAG.match(t)]
    if not tags:
        return {**row, 'state': 'keep', 'why': 'no release tag'}
    latest = tags[0]
    for tag in tags[1:]:
        if evr_cmp(cmp, tag, latest) > 0:
            latest = tag
    row['tag'] = latest
    tag_commit = gitery.get(f'refs/tags/{latest}^{{}}') or gitery.get(f'refs/tags/{latest}')
    ahead = [r.removeprefix('refs/heads/') for r, sha in gitery.items() if r.startswith('refs/heads/') and sha != tag_commit]
    if name in busy:
        return {**row, 'state': 'keep', 'why': f'open task #{busy[name]}'}
    if ahead:
        return {**row, 'state': 'keep', 'why': f"branch past the tag: {', '.join(ahead[:3])}"}
    if mtime and (datetime.now() - mtime).days < older_than:
        return {**row, 'state': 'keep', 'why': f'changed less than {older_than} days ago'}
    gear = refs(f'{GEARS}/{name[0]}/{name}.git')
    if gear and gear.get(f'refs/tags/{latest}') == gitery.get(f'refs/tags/{latest}'):
        return {**row, 'state': 'published', 'why': f'tag {latest} is in /gears'}
    return {**row, 'state': 'unpublished', 'why': 'tag not in /gears' if gear is not None else 'no /gears repo'}


def pack_mb(name):
    out = run(['ssh', '-n', settings.gitery_host(), 'ls', f'packages/{name}.git/objects/pack']) or ''
    return round(sum(int(w[-5]) for w in (line.split() for line in out.splitlines())
                     if len(w) >= 5 and w[-1].endswith('.pack') and w[-5].isdigit()) / 2**20, 1)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--older-than', type=int, default=7, metavar='DAYS')
    parser.add_argument('--include-srpm', action='store_true',
                        help='also repos whose release is in Sisyphus without a /gears tag (src.rpm packages)')
    parser.add_argument('--sizes', action='store_true', help='measure pack sizes of the removable repos')
    parser.add_argument('--only', nargs='+', metavar='NAME')
    parser.add_argument('--delete', action='store_true')
    parser.add_argument('--limit', type=int, default=0, help='remove at most N repos')
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args()

    cmp = queue_module().rpmvercmp
    repos = list_repos()
    if args.only:
        repos = [r for r in repos if r[0] in set(args.only)]
    busy = {}
    for row in task_rows():  # our open tasks (not DONE), every branch
        for item in row.get('items') or []:
            directory = item.get('dir') or ''
            if f'/people/{settings.gitery_user()}/packages/' in directory:
                busy.setdefault(Path(directory).name.removesuffix('.git'), row['task'])
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        rows = list(pool.map(lambda r: check(r[0], r[1], busy, cmp, args.older_than), repos))
    if args.include_srpm:
        candidates = [r for r in rows if r['state'] == 'unpublished']
        answers = versions([r['name'] for r in candidates])
        for r in candidates:
            current = next((f"{v['version']}-{v['release']}" for v in (answers.get(r['name']) or {}).get('versions', [])
                            if v['branch'] == 'sisyphus'), None)
            if current and evr_cmp(cmp, current, r['tag'].rpartition(':')[2]) >= 0:
                r.update(state='published', why=f'Sisyphus has {current} (src.rpm)')
    removable = [r for r in rows if r['state'] == 'published']
    if args.sizes:
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            for r, size in zip(removable, pool.map(lambda r: pack_mb(r['name']), removable)):
                r['mb'] = size
    if args.delete:
        log = settings.queues_dir() / 'gitery-cleanup.jsonl'
        for r in removable[:args.limit or None]:
            ok = run(['ssh', '-n', settings.gitery_host(), 'rm-db', f"packages/{r['name']}.git"], tries=1) is not None
            r['removed'] = ok
            with open(log, 'a') as stream:
                stream.write(json.dumps({'at': datetime.now(timezone.utc).isoformat(timespec='seconds'), **r},
                                        ensure_ascii=False) + '\n')
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=1))
        return 0
    counts = {}
    for r in rows:
        counts[r['state']] = counts.get(r['state'], 0) + 1
    print(f"{len(rows)} repos: " + ', '.join(f'{k} {v}' for k, v in sorted(counts.items())))
    for r in sorted(removable, key=lambda r: -r.get('mb', 0)):
        mark = '' if not args.delete else (' REMOVED' if r.get('removed') else (' left' if 'removed' not in r else ' FAILED'))
        print(f"{r['name']} {r['tag']} — {r['why']}" + (f", {r['mb']} MB" if 'mb' in r else '') + mark)
    if args.sizes:
        print(f"removable: {len(removable)}, {sum(r.get('mb', 0) for r in removable):.0f} MB")
    return 0


if __name__ == '__main__':
    sys.exit(main())
