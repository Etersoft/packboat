"""Persistent identity for branch notifications, independent of delivery time."""
import fcntl
import json


def branch_key(event):
    if event.get('kind') != 'branch-bug-due':
        return None
    return tuple(event.get(k) for k in ('kind', 'id', 'bug', 'branch', 'package', 'task', 'version', 'text'))


def append_once(path, record):
    with path.open('a+') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        stream.seek(0)
        for line in stream:
            try:
                previous = json.loads(line)
            except ValueError:
                continue
            if isinstance(previous, dict) and branch_key(previous) == branch_key(record):
                return previous
        stream.write(json.dumps(record, ensure_ascii=False) + '\n')
        stream.flush()
        import os
        os.fsync(stream.fileno())
    return record
