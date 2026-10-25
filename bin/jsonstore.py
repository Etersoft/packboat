"""Shared JSON files of the review board: load under an exclusive lock, write back atomically.

Used by scripts/review-board.py and scripts/board-record.py (and anything else that changes
UPDATE_QUEUE/evidence/*.json or review-board.json), so concurrent writers don't lose records.
"""

import fcntl
import json
from contextlib import contextmanager


@contextmanager
def locked(path, default):
    """Yield the data of PATH (DEFAULT when missing/broken) under PATH.lock; write it back on exit."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_name(path.name + '.lock'), 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            if path.name == 'review-board.json':
                from board_store import read
                data = read(path)
            else:
                data = json.loads(path.read_text())
        except (OSError, ValueError):
            if path.name == 'review-board.json' and path.exists():
                raise
            data = default
        yield data
        if path.name == 'review-board.json':
            from board_store import write
            write(path, data)
            return
        tmp = path.with_name(path.name + '.tmp')
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + '\n')
        tmp.replace(path)
