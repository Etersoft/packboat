#!/usr/bin/python3
"""Cards waiting for an ALT Bugzilla bug: «Ждёт решения бага #N» (review-board.json card field bug_deps).

A task can wait for a bug that is not its own (node waits for the OpenSSL update of bug 61189): the card
shows the bug with its Bugzilla status, Commit asks for a confirmation while it is open, and the board
sends `bug-dep-resolved` once when the bug is resolved, so the work waiting for it goes on.

  set_dep(queue, task, bug, note='', by='', remove=False) -> the card's bug_deps [{bug, note, by, at}]
  poll(queue) -> newly resolved [{task, bug, status, resolution, summary}]; marks them `resolved`
  info(bug) -> cached {summary, status, resolution, component} or {} (never fetches: for the page)

Command line (the board runs `poll` in its loop: lavtomate needs the user's Kerberos ticket):
  bug_deps.py poll [--json] [--queue DIR]
Agents add and remove dependencies with `board-record.py bug-dep TASK BUG [--note T] [--remove]`.
"""

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cache  # noqa: E402
import settings  # noqa: E402
from jsonstore import locked  # noqa: E402

CLOSED = {'RESOLVED', 'CLOSED', 'VERIFIED'}
FIELDS = ('summary', 'status', 'resolution', 'component')


def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def bug_id(value):
    """61189, #61189 or a bugzilla.altlinux.org link -> 61189."""
    text = str(value).strip()
    match = (re.fullmatch(r'#?(\d+)', text)
             or re.fullmatch(r'https?://bugzilla\.altlinux\.org/(?:show_bug\.cgi\?id=)?(\d+)\S*', text))
    if not match or not int(match.group(1)):
        raise ValueError(f'not an ALT Bugzilla bug: {value!r}')
    return int(match.group(1))


def set_dep(queue, task, bug, note='', by='', remove=False):
    bug = bug_id(bug)
    with locked(Path(queue) / 'review-board.json', {'tasks': []}) as board:
        card = next((t for t in board.get('tasks', []) if int(t['task']) == int(task)), None)
        if card is None:
            raise ValueError(f'no card for task {task}')
        deps = [d for d in card.get('bug_deps', []) if d['bug'] != bug]
        if not remove:
            old = next((d for d in card.get('bug_deps', []) if d['bug'] == bug), {})
            deps.append({**old, 'bug': bug, 'note': note or old.get('note', ''), 'by': by or old.get('by', ''),
                         'at': old.get('at') or now()})
        if deps:
            card['bug_deps'] = deps
        else:
            card.pop('bug_deps', None)
        return deps


def info(bug):
    has, value, _fresh, _failing = cache.status('bugzilla-bug', str(bug))
    return {k: value.get(k) or '' for k in FIELDS} if has and isinstance(value, dict) else {}


def fetch(bug):
    import lavtomate_api
    row = lavtomate_api.bug(bug)
    return {k: row.get(k) or '' for k in FIELDS}


def poll(queue, fetcher=fetch):
    path = Path(queue) / 'review-board.json'
    try:
        cards = json.loads(path.read_text()).get('tasks', [])
    except (OSError, ValueError):
        return []
    waiting = {d['bug'] for card in cards for d in card.get('bug_deps', []) if not d.get('resolved')}
    closed = {}
    for bug in sorted(waiting):
        try:
            row = cache.cached('bugzilla-bug', str(bug), lambda bug=bug: fetcher(bug))
        except Exception as error:  # lavtomate down or no ticket: the next poll asks again (cache backoff)
            print(f'bug {bug}: {type(error).__name__}: {error}', file=sys.stderr)
            continue
        if row.get('status') in CLOSED:
            closed[bug] = row
    if not closed:
        return []
    found = []
    with locked(path, {'tasks': []}) as board:
        for card in board.get('tasks', []):
            for dep in card.get('bug_deps', []):
                row = closed.get(dep['bug'])
                if row and not dep.get('resolved'):
                    dep['resolved'] = {'status': row['status'], 'resolution': row.get('resolution', ''), 'at': now()}
                    found.append({'task': int(card['task']), 'bug': dep['bug'], 'status': row['status'],
                                  'resolution': row.get('resolution', ''), 'summary': row.get('summary', '')})
    return found


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--queue', type=Path)
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('poll').add_argument('--json', action='store_true')
    args = parser.parse_args()
    found = poll(args.queue or settings.require_queue())
    if args.json:
        print(json.dumps(found, ensure_ascii=False))
    for item in found if not args.json else ():
        print(f"#{item['task']}: bug {item['bug']} {item['status']} {item['resolution']} — {item['summary']}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
