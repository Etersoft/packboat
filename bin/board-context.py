#!/usr/bin/env python3
"""Print one complete board record, never the entire board or agent journal."""
import argparse
import hashlib
import json
from pathlib import Path
import settings
import board_store
from package_worker_context import snapshot


def select(queue, kind, value):
    if kind == 'package':
        return snapshot(queue, [value])
    if kind == 'event':
        with (queue / 'review-events.jsonl').open() as stream:
            for line in stream:
                raw = line.rstrip('\n')
                if hashlib.sha256(raw.encode()).hexdigest() == value:
                    return json.loads(raw)
        raise ValueError('Event not found')
    field, key = ('decisions', 'id') if kind == 'decision' else ('tasks', 'task')
    matches = [r for r in board_store.read(queue / 'review-board.json').get(field, []) if str(r.get(key)) == value]
    if len(matches) != 1:
        raise ValueError('No unique matching board record')
    return matches[0]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--queue', type=Path, default=settings.update_queue())
    selector = parser.add_mutually_exclusive_group(required=True)
    for kind in ('event', 'decision', 'task', 'package'):
        selector.add_argument('--' + kind)
    args = parser.parse_args()
    kind = next(k for k in ('event', 'decision', 'task', 'package') if getattr(args, k))
    try:
        print(json.dumps(select(args.queue.resolve(), kind, getattr(args, kind)), ensure_ascii=False, indent=2))
    except (OSError, ValueError) as error:
        parser.exit(2, str(error) + '\n')


if __name__ == '__main__':
    main()
