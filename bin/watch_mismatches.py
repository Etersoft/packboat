#!/usr/bin/env python3
"""False upstream versions offered by the ALT watch service (watch-mismatches).

The update queue takes target versions from ALTRepo `site/watch_by_maintainer`, i.e. from
watch.altlinux.org (watch-total.txt): SRPMs of openSUSE/Fedora/Mageia matched by package name,
GitHub releases/tags of the spec's Url:, .watch files packed into the src.rpm, Repology.
Sometimes a candidate is not a version of our package at all (another project in the same repo,
a distribution's own numbering). Such a candidate is recorded here once, and
scripts/package-update-queue.py drops it when choosing a target (all dropped -> held).

Storage: STATE_DIR/manifests/watch-mismatches.json, {package: [record, ...]}, a record is
{version, url, source, reason, at, user, reported}; VERSION and URL may be globs (1.23*,
https://tarballs.openstack.org/NAME/*), an empty URL matches any URL. Written only under scripts/jsonstore.py locked().

CLI (scripts/watch-mismatch.py is the same):
  watch-mismatch.py add PKG VERSION [--url URL] --reason TEXT [--source S] [--reported LINK] [--user U]
  watch-mismatch.py list [PKG...] [--json]
  watch-mismatch.py remove PKG [VERSION] [--url URL]
"""

import argparse
from datetime import datetime, timezone
from fnmatch import fnmatchcase
import getpass
import json
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from jsonstore import locked  # noqa: E402
import settings  # noqa: E402

NAME_RE = re.compile(r'[A-Za-z0-9_+.-]+')


def path():
    return settings.queues_dir() / 'watch-mismatches.json'


def load():
    try:
        data = json.loads(path().read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def guess_source(url):
    """Which watch source the candidate came from, by its URL."""
    url = url or ''
    for pattern, source in ((r'/mageia/', 'mageia'), (r'/fedora/', 'fedora'), (r'opensuse|/packman/', 'opensuse'),
                            (r'repology\.org', 'repology'), (r'github\.com', 'github (spec Url:)'),
                            (r'gitlab', 'gitlab (spec Url:)'), (r'qa\.debian\.org/watch|sf\.net|sourceforge', 'watch file')):
        if re.search(pattern, url):
            return source
    return 'watcher' if url else ''


def matches(record, candidate):
    """CANDIDATE {version, url} is the false version RECORD describes."""
    version = str(candidate.get('version') or '')
    if not version or not (version == record.get('version') or fnmatchcase(version, record.get('version') or '')):
        return False
    url = candidate.get('url') or ''
    return not record.get('url') or record['url'] == url or fnmatchcase(url, record['url'])


def split(name, candidates, data=None):
    """(kept candidates, [(dropped candidate, record)]) for package NAME."""
    records = (load() if data is None else data).get(name) or []
    kept, dropped = [], []
    for candidate in candidates:
        record = next((r for r in records if matches(r, candidate)), None)
        if record:
            dropped.append((candidate, record))
        else:
            kept.append(candidate)
    return kept, dropped


def add(name, version, reason, url='', source='', reported='', user=''):
    if not NAME_RE.fullmatch(name or '') or not version or not reason:
        raise ValueError('нужны пакет, версия и причина')
    record = {'version': version, 'url': url or '', 'source': source or guess_source(url), 'reason': reason,
              'at': datetime.now(timezone.utc).isoformat(timespec='seconds'), 'user': user or getpass.getuser(),
              'reported': reported or ''}
    with locked(path(), {}) as data:
        records = [r for r in data.get(name, []) if (r.get('version'), r.get('url') or '') != (version, url or '')]
        data[name] = records + [record]
    return record


def remove(name, version=None, url=None):
    """Drop the records of NAME (only VERSION / VERSION+URL when given); the number removed."""
    with locked(path(), {}) as data:
        records = data.get(name, [])
        keep = [r for r in records if (version and r.get('version') != version) or
                (url is not None and (r.get('url') or '') != url)]
        if keep:
            data[name] = keep
        else:
            data.pop(name, None)
    return len(records) - len(keep)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='command', required=True)
    p = sub.add_parser('add', help='record a false watch candidate')
    p.add_argument('package')
    p.add_argument('version', help='the false version (a glob like 1.23* is allowed)')
    p.add_argument('--url', default='', help='candidate URL (a glob is allowed); empty = any URL with this version')
    p.add_argument('--reason', required=True)
    p.add_argument('--source', default='', help='watch source (default: guessed from the URL)')
    p.add_argument('--reported', default='', help='bug/commit link where the mismatch is reported or fixed')
    p.add_argument('--user', default='')
    p = sub.add_parser('list', help='show records')
    p.add_argument('packages', nargs='*')
    p.add_argument('--json', action='store_true')
    p = sub.add_parser('remove', help='drop records of a package')
    p.add_argument('package')
    p.add_argument('version', nargs='?')
    p.add_argument('--url')
    args = parser.parse_args(argv)
    if args.command == 'add':
        try:
            record = add(args.package, args.version, args.reason, args.url, args.source, args.reported, args.user)
        except ValueError as error:
            parser.error(str(error))
        print(f'{args.package}: {json.dumps(record, ensure_ascii=False)}')
    elif args.command == 'list':
        data = load()
        if args.packages:
            data = {name: data[name] for name in args.packages if name in data}
        if args.json:
            print(json.dumps(data, indent=2, ensure_ascii=False))
        for name, records in sorted(data.items()) if not args.json else ():
            for r in records:
                print(f"{name}\t{r.get('version')}\t{r.get('url') or '*'}\t{r.get('source', '')}\t{r.get('reason', '')}"
                      + (f"\t{r['reported']}" if r.get('reported') else ''))
    else:
        count = remove(args.package, args.version, args.url)
        print(f'{args.package}: removed {count}')
        return 0 if count else 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
