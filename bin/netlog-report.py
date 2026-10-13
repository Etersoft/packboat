#!/usr/bin/python3
"""Report on the external request log (scripts/netlog.py, ~/.cache/alt-packaging-agents/netlog.jsonl).

Usage: netlog-report.py [--hours N] [--top N] [--who NAME] [--raw]

Groups requests by host / endpoint (URL path without query values, or ssh host + command) and by
caller: count, total and average time, failures. Shows where we ask too often or too slowly.
"""

import argparse
import json
import re
import sys
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from netlog import LOG  # noqa: E402


def endpoint(entry):
    target = entry['target'].strip()
    if entry['tool'] == 'ssh':
        words = target.split()
        return 'ssh ' + ' '.join(words[:3]), (words[0] if words else '?')
    match = re.match(r'(\w+)://([^/?#]+)([^?#]*)', target)
    if not match:
        return target[:80], '?'
    host, path = match[2], match[3]
    path = re.sub(r'/\d{3,}(?=/|$)', '/N', path)  # task numbers etc.
    if 'beehive/logs' in path or '/tasks/N/' in path:
        path = re.sub(r'(error|build)/.*', r'\1/…', path)
    return f'{host}{path}', host


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--hours', type=float, default=24)
    parser.add_argument('--top', type=int, default=25)
    parser.add_argument('--who')
    parser.add_argument('--raw', action='store_true', help='print the matching entries')
    args = parser.parse_args()
    since = datetime.now() - timedelta(hours=args.hours)
    entries = []
    try:
        lines = LOG.read_text(errors='replace').splitlines()
    except OSError:
        sys.exit(f'no log {LOG}')
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if datetime.fromisoformat(entry['at']) < since or (args.who and args.who not in entry['who']):
            continue
        entries.append(entry)
    if args.raw:
        for entry in entries:
            print(json.dumps(entry, ensure_ascii=False))
        return 0
    print(f'{len(entries)} requests in the last {args.hours:g} h ({LOG})')
    for title, key in (('hosts', lambda e: endpoint(e)[1]), ('endpoints', lambda e: endpoint(e)[0]),
                       ('callers', lambda e: e['who'])):
        stats = defaultdict(lambda: [0, 0, 0])
        for entry in entries:
            item = stats[key(entry)]
            item[0] += 1
            item[1] += entry['ms']
            item[2] += entry['rc'] not in (0, 200)
        print(f'\n== {title}: count, total s, avg ms, failed')
        for name, (count, total, failed) in sorted(stats.items(), key=lambda kv: -kv[1][0])[:args.top]:
            print(f'{count:6} {total / 1000:9.1f} {total // count:8} {failed:5}  {name}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
