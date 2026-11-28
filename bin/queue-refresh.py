#!/usr/bin/python3
"""Daily refresh of the update queue after the nightly Sisyphus publication.

Usage: queue-refresh.py [UPDATE_QUEUE] [--force] [--status]

Runs `package-update-queue.py UPDATE_QUEUE --fetch-current --refresh` (fresh RDB
watch list, ACL, Sisyphus versions and girar tasks; watch.tsv rewritten,
watch-extra.tsv, manual-overrides.json, execution/build/review and histories kept)
and then queue-sync-tasks.py. Without --force it runs only once a day, after
REFRESH_HOUR (local time, default 7: Sisyphus is published at night and RDB picks
it up by the morning); a failed attempt is retried after an hour. The state is
kept in UPDATE_QUEUE/evidence/refresh.json; the review board calls this
periodically and has a button for --force.
"""

import argparse
import json
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import netlog  # noqa: E402
netlog.enable()  # log external requests (urllib, eget, ssh) with the caller

ROOT = Path(__file__).resolve().parent.parent
import settings  # noqa: E402
REFRESH_HOUR = 7
RETRY_SECONDS = 3600


def state_path(directory):
    return directory / 'evidence/refresh.json'


def load_state(directory):
    try:
        return json.loads(state_path(directory).read_text())
    except (OSError, ValueError):
        return {}


def save_state(directory, state):
    path = state_path(directory)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False) + '\n')
    tmp.replace(path)


def due(state, now=None):
    now = now or datetime.now()
    if now.hour < REFRESH_HOUR:
        return False
    if state.get('last_success', '')[:10] == now.strftime('%Y-%m-%d'):
        return False
    last_attempt = state.get('last_attempt_ts', 0)
    return time.time() - last_attempt > RETRY_SECONDS


def refresh(directory):
    state = load_state(directory)
    state.update(last_attempt=datetime.now().isoformat(timespec='seconds'), last_attempt_ts=time.time(),
                 running=True, error=None)
    save_state(directory, state)
    queue = subprocess.run([sys.executable, str(ROOT / 'bin/package-update-queue.py'), str(directory),
                            '--fetch-current', '--refresh'], capture_output=True, text=True, timeout=3 * 3600)
    if queue.returncode == 0:
        sync = subprocess.run([sys.executable, str(ROOT / 'bin/queue-sync-tasks.py'), str(directory)],
                              capture_output=True, text=True, timeout=3600)
        state.update(last_success=datetime.now().isoformat(timespec='seconds'),
                     synced=[line for line in sync.stdout.splitlines() if line][:50])
    else:
        state['error'] = (queue.stderr or queue.stdout).strip()[-1000:]
    # packages the refresh went past (e.g. RDB has nothing for them yet): the board shows them, the rest of
    # the queue is refreshed anyway (lav 2026-11-28: «идти мимо и только подсвечивать проблему»)
    state['skipped'] = [line for line in (queue.stderr or '').splitlines() if line.endswith(', skipped')][:50]
    state['running'] = False
    save_state(directory, state)
    return queue.returncode


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('directory', nargs='?', type=Path)
    parser.add_argument('--force', action='store_true', help='refresh now')
    parser.add_argument('--status', action='store_true', help='print the refresh state')
    args = parser.parse_args()
    directory = args.directory or settings.require_queue()
    state = load_state(directory)
    if args.status:
        print(json.dumps(state, indent=2, ensure_ascii=False))
        return 0
    if not args.force and not due(state):
        return 0
    return refresh(directory)


if __name__ == '__main__':
    sys.exit(main())
