#!/usr/bin/python3
"""Carry out one external action the board recorded (a job of the dispatcher runs it; see board_external_actions.py).

  board-external-action.py run [--queue UPDATE_QUEUE] REQUEST      at most once: 0 done, 1 failed, 3 refused
  board-external-action.py status [--queue UPDATE_QUEUE] REQUEST   JSON: state not-started|running|finished|
                                                                   refused|ambiguous, rc, output tail
  board-external-action.py list [--queue UPDATE_QUEUE]             requests of the last day with their state
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import netlog  # noqa: E402
import settings  # noqa: E402
import board_external_actions as actions  # noqa: E402


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('command', choices=('run', 'status', 'list'))
    parser.add_argument('request', nargs='?')
    parser.add_argument('--queue', type=Path)
    args = parser.parse_args()
    queue = args.queue or settings.require_queue()
    if args.command == 'list':
        for row in actions.overview(queue):
            print(f"{row['at']} {row['state']:9} {row['action']:15} #{row['task'] or '-'} {row['request']}"
                  + (f" rc {row['rc']}" if row['rc'] is not None else ''))
        return 0
    if not args.request:
        parser.error('REQUEST is required')
    if args.command == 'status':
        print(json.dumps(actions.status(queue, args.request), ensure_ascii=False, indent=1))
        return 0
    netlog.enable()  # log external requests (urllib, eget, ssh) with the caller
    return actions.execute(queue, args.request)


if __name__ == '__main__':
    sys.exit(main())
