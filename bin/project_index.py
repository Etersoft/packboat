#!/usr/bin/python3
"""Local checkout index. Reads never walk PACKAGE_ROOT; mutations use a locked overlay."""
import bisect
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import tempfile

_CACHE = {}


def relative(root, value):
    path = Path(value)
    if path.is_absolute():
        path = path.resolve().relative_to(root.resolve())
    parts = path.parts
    if not parts or '..' in parts or any('\n' in p or '\t' in p for p in parts):
        raise ValueError(f'Invalid project path: {value}')
    return path.as_posix()


@contextmanager
def locked(root, write=False):
    path = root / '.projects-index.lock'
    try:
        stream = path.open('a' if write else 'r')
    except FileNotFoundError:
        if write:
            raise
        yield
        return
    with stream:
        fcntl.flock(stream, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
        yield


def stamp(path):
    try:
        s = path.stat()
        return s.st_ino, s.st_size, s.st_mtime_ns
    except FileNotFoundError:
        return None


def base_rows(root):
    base = root / 'projects.cache'
    if base.exists():
        return [tuple(line.split('\t', 1)) for line in base.read_text().splitlines()]
    # One-time compatibility with the original directory cache; no filesystem walk.
    paths = set()
    try:
        with (root / 'dirs.cache').open() as stream:
            for line in stream:
                line = line.rstrip('\n')
                if line.endswith('/.git'):
                    paths.add(relative(root, line[:-5]))
    except FileNotFoundError:
        pass
    return sorted((Path(p).name, p) for p in paths)


def overlay(root):
    try:
        return json.loads((root / 'projects.delta.json').read_text())
    except FileNotFoundError:
        return {}


def rows(root):
    root = Path(root).resolve()
    with locked(root):
        signature = tuple(stamp(root / name) for name in ('projects.cache', 'dirs.cache', 'projects.delta.json'))
        cached = _CACHE.get(root)
        if cached and cached[0] == signature:
            return cached[1]
        changes = overlay(root)
        result = [row for row in base_rows(root) if row[1] not in changes]
        result.extend((Path(p).name, p) for p, present in changes.items() if present)
        result.sort()
        _CACHE[root] = signature, result
        return result


def search(root, pattern='', exact=False):
    data = rows(root)
    if exact:
        start = bisect.bisect_left(data, (pattern, ''))
        selected = []
        while start < len(data) and data[start][0] == pattern:
            selected.append(data[start][1])
            start += 1
        return selected
    regex = re.compile(pattern)
    return sorted(path for _, path in data if regex.search('./' + path))


def atomic(path, text):
    # Same-directory staging is required for atomic rename of the index.
    fd, temporary = tempfile.mkstemp(prefix='.' + path.name + '-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def update(root, paths, present):
    root = Path(root).resolve()
    paths = [relative(root, p) for p in paths]
    if present:
        for path in paths:
            if not (root / path / '.git').exists():
                raise ValueError(f'Not a Git checkout: {root / path}')
    with locked(root, write=True):
        changes = overlay(root)
        changes.update({path: present for path in paths})
        atomic(root / 'projects.delta.json', json.dumps(changes, ensure_ascii=False, sort_keys=True) + '\n')


def compact(root, rebuild=False):
    root = Path(root).resolve()
    with locked(root, write=True):
        if rebuild:
            paths = set()
            def failed(error):
                raise error
            for directory, dirs, files in os.walk(root, followlinks=False, onerror=failed):
                if '.git' in dirs or '.git' in files:
                    if Path(directory) != root:
                        paths.add(relative(root, Path(directory)))
                    # Do not index vendored repositories inside an existing checkout.
                    dirs[:] = []
        else:
            paths = {path for _, path in base_rows(root)}
            for path, present in overlay(root).items():
                if present:
                    paths.add(path)
                else:
                    paths.discard(path)
        data = sorted((Path(p).name, p) for p in paths)
        atomic(root / 'projects.cache', ''.join(f'{name}\t{path}\n' for name, path in data))
        atomic(root / 'projects.delta.json', '{}\n')
        return len(data)


def main(argv=None):
    import argparse
    import settings
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=settings.path('PACKAGE_ROOT'))
    parser.add_argument('--exact', action='store_true', help='exact project name (binary search)')
    parser.add_argument('--absolute', action='store_true')
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument('--add', nargs='+', metavar='PATH')
    actions.add_argument('--remove', nargs='+', metavar='PATH', help='remove from index only')
    actions.add_argument('--compact', action='store_true', help='merge/import caches without scanning disk')
    actions.add_argument('--rebuild', action='store_true', help='explicit full checkout discovery')
    parser.add_argument('pattern', nargs='?', default='')
    args = parser.parse_args(argv)
    if not args.root:
        parser.error('PACKAGE_ROOT is unset; pass --root')
    root = args.root.expanduser().resolve()
    try:
        if args.add or args.remove:
            update(root, args.add or args.remove, bool(args.add))
        elif args.compact or args.rebuild:
            print(f'{compact(root, args.rebuild)} projects')
        else:
            for path in search(root, args.pattern, args.exact):
                print(root / path if args.absolute else './' + path)
    except (OSError, ValueError, re.error) as error:
        parser.exit(2, f'dirs_search: {error}\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
