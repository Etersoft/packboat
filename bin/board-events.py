#!/usr/bin/python3
"""The main session's watch over the board events (UPDATE_QUEUE/review-events.jsonl).

  board-events.py wait [--from N]     wait for new events to handle after line N (default: the last seen line)
                                      and print them (line numbers first); while waiting, a heartbeat every 15 s
                                      tells the board "the session is watching". Starting a wait marks lines up
                                      to N as taken.
  board-events.py seen N              mark the events up to line N as taken
  board-events.py status [TEXT]       what the session is busy with (e.g. "переделываю кэш"); no TEXT - clear
  board-events.py pending [--json]    events not taken yet

State: UPDATE_QUEUE/evidence/events-watch.json {seen, heartbeat, pid, status, status_at}; the board shows
the number of events not taken, the oldest one's age and whether the session watches (heartbeat < 60 s).
Events the board itself completes (commit, rm, run, cancel, ignore, hold, rdeps-task...) need no handling.
"""

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import settings  # noqa: E402
from jsonstore import locked  # noqa: E402

# kinds the board completes itself: logged for history, nothing for the session to do
DONE_BY_BOARD = {'commit', 'gcommit', 'rm', 'run', 'cancel', 'ignore', 'hold', 'rdeps-task', 'group-commit',
                 'group-cleanup', 'branch-resync', 'mentee-approve', 'package-ignore', 'package-hold', 'branch-send', 'refresh'}
HEARTBEAT = 15
ALIVE = 60  # s: heartbeat older than this - the session is not watching


def paths(directory):
    return directory / 'review-events.jsonl', directory / 'evidence/events-watch.json'


def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def events(directory, after=0):
    """[(line, event)] needing the session, after line AFTER."""
    path, _ = paths(directory)
    result = []
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return []
    for number, line in enumerate(lines, 1):
        if number <= after:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get('kind') not in DONE_BY_BOARD:
            result.append((number, event))
    return result


def line_count(directory):
    try:
        return len(paths(directory)[0].read_text().splitlines())
    except OSError:
        return 0


def state(directory):
    try:
        return json.loads(paths(directory)[1].read_text())
    except (OSError, ValueError):
        return {}


def update(directory, **fields):
    with locked(paths(directory)[1], {}) as data:
        data.update(fields)
        return dict(data)


def summary(directory):
    """For the board: {'pending', 'oldest', 'watching', 'heartbeat', 'status', 'status_at', 'seen'}."""
    data = state(directory)
    pending = events(directory, data.get('seen', 0))
    beat = data.get('heartbeat')
    watching = bool(beat) and time.time() - datetime.fromisoformat(beat).timestamp() < ALIVE
    return {'pending': len(pending), 'oldest': pending[0][1].get('at') if pending else None,
            'kinds': sorted({e.get('kind') for _, e in pending}), 'watching': watching, 'heartbeat': beat,
            'status': data.get('status') or '', 'status_at': data.get('status_at'), 'seen': data.get('seen', 0),
            'agent': data.get('agent') or ''}


def wait(directory, start, agent=None):
    update(directory, seen=start, pid=os.getpid(), heartbeat=now(), **({'agent': agent} if agent else {}))
    while True:
        found = events(directory, start)
        if found:
            print(f'lines {start + 1}..{line_count(directory)}')
            for number, event in found:
                print(number, json.dumps(event, ensure_ascii=False)[:600])
            return 0
        update(directory, heartbeat=now(), pid=os.getpid())
        time.sleep(HEARTBEAT)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--queue', type=Path)
    sub = parser.add_subparsers(dest='command', required=True)
    p = sub.add_parser('wait')
    p.add_argument('--from', dest='start', type=int)
    p.add_argument('--agent', default=os.environ.get('BOARD_WATCH_AGENT', ''),
                   help='who watches: agent name and model, shown on the board («агент следит: …»); '
                        'kept from the previous wait when not given (env BOARD_WATCH_AGENT)')
    sub.add_parser('seen').add_argument('line', type=int)
    sub.add_parser('status').add_argument('text', nargs='*')
    sub.add_parser('pending').add_argument('--json', action='store_true')
    args = parser.parse_args()
    directory = args.queue or settings.require_queue()
    if args.command == 'wait':
        start = args.start if args.start is not None else state(directory).get('seen', line_count(directory))
        return wait(directory, start, args.agent)
    if args.command == 'seen':
        update(directory, seen=args.line)
    elif args.command == 'status':
        update(directory, status=' '.join(args.text), status_at=now())
    else:
        found = events(directory, state(directory).get('seen', 0))
        if args.json:
            print(json.dumps([{'line': n, **e} for n, e in found], ensure_ascii=False, indent=1))
        for number, event in found if not args.json else ():
            print(number, json.dumps(event, ensure_ascii=False)[:300])
    return 0


if __name__ == '__main__':
    sys.exit(main())
