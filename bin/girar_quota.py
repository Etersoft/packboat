#!/usr/bin/python3
"""Disk quota of our girar accounts: gitery (personal git repos) and gyle (girar tasks).

    girar_quota.py [--json] [--fresh]     prints the quota; exit code 1 when one is over its soft quota
    from girar_quota import quotas        [{host, space_mb, quota_mb, limit_mb, grace, files, ..., level}]

level: 'ok' (below 90 % of the soft quota), 'near' (90 % and more), 'over' (above the soft quota: grace runs),
'full' (98 % of the hard limit and more: pushes and builds fail). Answers are cached for 30 minutes
('girar-quota', scripts/cache.py); the board polls them and shows a warning in its top bar.
Cleaning: docs/findings.md («квота gitery/gyle»), scripts/task-remove.py for tasks.
"""

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cache  # noqa: E402
import netlog  # noqa: E402

HOSTS = ('gitery', 'gyle')
WHAT = {'gitery': 'личные git-репозитории', 'gyle': 'задачи girar'}


def mb(text):
    """'43207M*' / '40960M' / '123k' -> number (M for space, plain count for files)."""
    match = re.match(r'(\d+(?:\.\d+)?)([kMG]?)', text or '')
    if not match:
        return None
    return float(match[1]) * {'': 1, 'k': 1000, 'M': 1, 'G': 1024}[match[2]]


def parse(host, text):
    """The quota(1) table row: Filesystem space quota limit grace files quota limit [grace]."""
    for line in text.splitlines():
        words = line.split()
        if len(words) >= 7 and words[0].startswith('/'):
            space, quota, limit = (mb(w) for w in words[1:4])
            grace = words[4] if len(words) >= 8 else ''  # the grace column is there only over the quota
            files = words[5 if grace else 4:]
            row = {'host': host, 'what': WHAT.get(host, ''), 'space_mb': space, 'quota_mb': quota, 'limit_mb': limit,
                   'grace': grace, 'files': mb(files[0]) if files else None,
                   'files_quota': mb(files[1]) if len(files) > 1 else None,
                   'files_limit': mb(files[2]) if len(files) > 2 else None}
            used = space / limit if limit else 0
            row['level'] = ('full' if limit and used >= 0.98 else 'over' if quota and space > quota
                            else 'near' if quota and space >= 0.9 * quota else 'ok')
            return row
    return {'host': host, 'what': WHAT.get(host, ''), 'error': text.strip()[-200:] or 'no quota line', 'level': 'unknown'}


def fetch(host):
    result = subprocess.run(['ssh', '-n', host, 'quota'], capture_output=True, text=True, timeout=60)
    if result.returncode and not result.stdout:
        raise cache.Unavailable(result.stderr.strip() or f'ssh {host} quota: rc {result.returncode}')
    return parse(host, result.stdout)


def quotas(fresh=False, cached_only=False):
    """Quota rows of HOSTS (cache 30 min); cached_only: no ssh, only what is cached."""
    rows = []
    for host in HOSTS:
        if cached_only:
            has, value, _, _ = cache.status('girar-quota', host, ttl=None)
            if has:
                rows.append(value)
            continue
        try:
            rows.append(cache.cached('girar-quota', host, lambda host=host: fetch(host), refresh=fresh))
        except cache.Unavailable as error:
            rows.append({'host': host, 'what': WHAT.get(host, ''), 'error': str(error), 'level': 'unknown'})
    return rows


def main():
    netlog.enable()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--fresh', action='store_true', help='ask the hosts now, not the 30-min cache')
    args = parser.parse_args()
    rows = quotas(args.fresh)
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=1))
    for row in [] if args.json else rows:
        if row.get('error'):
            print(f"{row['host']}: {row['error']}")
            continue
        print(f"{row['host']} ({row['what']}): {row['space_mb'] / 1024:.1f} GB of quota {row['quota_mb'] / 1024:.1f} GB, "
              f"limit {row['limit_mb'] / 1024:.1f} GB{', grace ' + row['grace'] if row['grace'] else ''} — {row['level']}")
    return 1 if any(row['level'] in ('over', 'full') for row in rows) else 0


if __name__ == '__main__':
    sys.exit(main())
