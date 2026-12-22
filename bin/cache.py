#!/usr/bin/python3
"""One cache for answers of external services (RDB, taskoteka, beehive, GitHub, Repology, OSV, girar...).

    from cache import cached, refresh_later, memo, TTL
    cached('repology', name, lambda: fetch(name))                  # file in ~/.cache/alt-packaging-agents/repology/
    cached('rdb-rdeps', name, fetch, path=queue / 'evidence/rdeps/NAME.json')   # a file others read as is
    value = refresh_later('beehive', 'ftbfs', fetch)              # long-lived process: stale now, fresh later
    @memo('taskoteka-task')                                         # in memory, for a running board
    def task(n): ...

Rules, the same for every service:
  - the age limit of an answer is TTL[namespace] (seconds; None - never expires), ttl= overrides;
  - one fetch at a time per key (flock next to the file): parallel scripts wait and reuse the answer;
  - a failed fetch is remembered in a .fail file next to the value: retries wait FAIL_TTL, doubling with
    every failure up to the TTL, so a service that is down is not asked on every board poll;
    meanwhile the last good value is returned (stale beats nothing), without one the error is raised
    as Unavailable;
  - refresh=True (scripts' --refresh/--force) asks the service now, failure backoff included.
Values are JSON; text=True keeps a str as a plain text file (beehive lists and logs). The file holds the
value itself, so files under UPDATE_QUEUE/evidence keep their format.

Why not a ready module: requests-cache caches only `requests` (we use eget, aiohttp, ssh, git);
cachetools is in-memory only; dogpile.cache and diskcache have TTLs and single-flight, but a failing
creator raises to the caller - no stale value and no backoff, which is the point here; diskcache would also
turn the evidence files others read into sqlite rows.
"""

import fcntl
import functools
import hashlib
import json
import re
import threading
import time
from pathlib import Path

ROOT = Path.home() / '.cache/alt-packaging-agents'
HOUR = 3600
DAY = 24 * HOUR
FAIL_TTL = 60  # first retry after a failure; doubles up to the namespace TTL

# How long an answer stays good, per service/kind of data (seconds; None - never expires).
TTL = {
    'altrepo-query': 60,           # agent queries: ACL, package versions and clone URLs
    'girar-queue': 50,
    'girar-quota': 30 * 60,         # ssh gitery/gyle quota (girar_quota.py; the board warns in its top bar)
    'gitery-tag': 900,              # tag object id of a package release in the personal gitery repo (branch-watch links)              # the build queue of all users (girar_queue.py, polled every minute)
    'taskoteka-tasks': 20,          # our task list (gita ls): changes with every action
    'taskoteka-task': 60,           # one task: state/try
    'taskoteka-search': 10 * 60,    # tasks of a package, all users (package_busy.girar_tasks)
    'taskoteka-open': 10 * 60,      # open tasks of a branch, all users, per state (package_busy.open_tasks)
    'taskoteka-final': None,        # DONE/DELETED tasks never change
    'taskoteka-full': 120,          # full record of a TESTED/EPERM task (approvals)
    'girar-events': None,           # events.TRY.ITER.log of a run
    'girar-listing': 5 * 60,        # git.altlinux.org/tasks/N/build/ listings
    'girar-acl': DAY,               # ssh girar acl BRANCH NAME show
    'rdb-versions': 10 * 60,        # source_package_versions
    'rdb-branch-packages': 10 * 60,  # all source packages of a branch at once (altrepo_sync.branch_packages)
    'rdb-rdeps': 12 * HOUR,         # what_depends_src
    'rdb-bugs': 12 * HOUR,          # bugs of a package
    'rdb-my-bugs': HOUR,            # bugs by maintainer
    'rdb-misc': HOUR,
    'bugzilla-comments': HOUR,      # bug texts through lavtomate
    'bugzilla-bug': 30 * 60,        # status of a bug a card waits for (bug_deps.py)
    'beehive': HOUR,                # FTBFS lists
    'beehive-log': None,            # build logs of an EVR never change
    'github-prs': HOUR,
    'github-pr': HOUR,              # one PR (fork-accept-pr.py)
    'gitlab-prs': HOUR,             # our merge requests and issues on a GitLab host (upstream_prs.py)
    'gitlab-mr': HOUR,              # state of our GitLab merge request on a card (upstream_prs.py)
    'github-repo': DAY,             # repository About of a PR target (pr-target-check.py)
    'repology': DAY,
    'repocop': 12 * HOUR,           # repocop findings through RDB
    'osv': DAY,
    'github-release': DAY,          # release notes of an upstream tag (osv-check.py: CVE not yet in OSV)
    'metacpan': DAY,                # latest CPAN release of a distribution
    'package-source': DAY,          # gear or src.rpm by DONE history
    'distro-git': DAY,              # clones of other distros' packaging
}


class Unavailable(Exception):
    """The service failed (now or recently, see backoff) and there is no earlier answer."""


LOCK_WAIT = 180  # seconds to wait for another process fetching the same key

def _safe(key):
    key = str(key)
    name = re.sub(r'[^\w.+-]', '_', key)[:100]
    return name if name == key else f'{name}-{hashlib.sha1(key.encode()).hexdigest()[:8]}'


def path_of(namespace, key, text=False):
    return ROOT / namespace / (_safe(key) + ('' if text else '.json'))


def _ttl(namespace, ttl):
    return TTL.get(namespace, HOUR) if ttl is ... else ttl


def _age(path):
    try:
        return time.time() - path.stat().st_mtime
    except OSError:
        return None


def _read(path, text=False):
    try:
        data = path.read_text(errors='replace')
        return True, data if text else json.loads(data)
    except (OSError, ValueError):
        return False, None


def _write(path, value, text=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(value if text else json.dumps(value, ensure_ascii=False, indent=1, default=sorted) + '\n')
    tmp.replace(path)


def _fail_state(path):
    ok, state = _read(path.with_name(path.name + '.fail'))
    return state if ok and isinstance(state, dict) else None


def pending(namespace, key, path=None):
    """Is a background refresh of KEY running (refresh_later)?"""
    return (namespace, str(path or key)) in _pending


def _backoff(state, ttl):
    wait = FAIL_TTL * 2 ** max(0, state.get('count', 1) - 1)
    return min(wait, ttl or DAY)


# Adaptive lifetime (lav 2026-11-12: «если изменений нет, удваивай интервал… сбросить по активности»; «не должны
# одну и ту же информацию часто запрашивать»): a refetch that brings the same answer doubles the key's lifetime
# (the multiplier is kept next to the entry in NAME.adapt, up to ADAPT_CAP); a changed answer brings it back
# to 1. User activity on the board (poll_backoff.activity() touches ACTIVITY) also resets it: an entry
# written before the last activity lives its base TTL only, so what the user looks at is current again.
ADAPT_CAP = 64
ACTIVITY = ROOT / 'board-activity'


def _activity_time():
    try:
        return ACTIVITY.stat().st_mtime
    except OSError:
        return 0


def touch_activity():
    ACTIVITY.parent.mkdir(parents=True, exist_ok=True)
    ACTIVITY.touch()


def _mult(path):
    """The lifetime multiplier of the entry at PATH (1 when unknown or the user was active since it was written)."""
    try:
        written = path.stat().st_mtime
    except OSError:
        return 1
    if _activity_time() > written:
        return 1
    ok, state = _read(path.with_name(path.name + '.adapt'))
    return max(1, int(state.get('mult', 1))) if ok and isinstance(state, dict) else 1


# fields a service changes on every answer without the data changing (taskoteka 'updated' is its indexing time,
# 'age' the seconds since): left out when deciding whether an answer is the same
VOLATILE = {'updated', 'age'}


def stable(value):
    if isinstance(value, dict):
        return {k: stable(v) for k, v in value.items() if k not in VOLATILE}
    if isinstance(value, list):
        return [stable(v) for v in value]
    return value


def _adapt(path, ttl, had, old, new):
    """After a fetch: same answer as before - double the multiplier, else reset it."""
    if ttl is None:
        return
    mult = min(_mult(path) * 2, ADAPT_CAP) if had and old == new else 1
    side = path.with_name(path.name + '.adapt')
    if mult == 1:
        side.unlink(missing_ok=True)
    else:
        _write(side, {'mult': mult})


def status(namespace, key, *, path=None, ttl=..., text=False):
    """(has_value, value, fresh, failing) without fetching."""
    path = Path(path) if path else path_of(namespace, key, text)
    ttl = _ttl(namespace, ttl)
    has, value = _read(path, text)
    age = _age(path)
    fresh = has and (ttl is None or (age is not None and age < ttl * _mult(path)))
    state = _fail_state(path)
    failing = bool(state) and time.time() - state.get('at', 0) < _backoff(state, ttl)
    return has, value, fresh, failing


def cached(namespace, key, fetch, *, path=None, ttl=..., refresh=False, text=False, stale=True):
    """The answer of FETCH() for KEY: from the cache while fresh, else fetched (see the module rules);
    stale=False: a failure raises Unavailable even when an old answer exists (security checks)."""
    path = Path(path) if path else path_of(namespace, key, text)
    ttl = _ttl(namespace, ttl)
    has, value, fresh, failing = status(namespace, key, path=path, ttl=ttl, text=text)
    if fresh and not refresh:
        return value
    if failing and not refresh:
        if has and stale:
            return value
        raise Unavailable(f'{namespace} {key}: {(_fail_state(path) or {}).get("error", "failed")} (retry later)')
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_name(path.name + '.lock'), 'w') as lock:
        # a hung fetch of another process must not hang this one too (repology, node26 2026-10-31)
        deadline = time.monotonic() + LOCK_WAIT
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    if has and stale:
                        return value
                    raise Unavailable(f'{namespace} {key}: another process is still fetching it (retry later)') from None
                time.sleep(1)
        if not refresh:  # another process may have fetched it while we waited
            has, value, fresh, _ = status(namespace, key, path=path, ttl=ttl, text=text)
            if fresh:
                return value
        fail = path.with_name(path.name + '.fail')
        previous = (has, value)
        if not has:  # the entry another process left (or none)
            previous = _read(path, text)
        try:
            value = fetch()
        except Exception as error:  # noqa: BLE001 - any failure of the service is remembered the same way
            state = _fail_state(path) or {}
            _write(fail, {'at': time.time(), 'count': state.get('count', 0) + 1, 'error': f'{type(error).__name__}: {error}'[:500]})
            if has and stale:
                return value
            raise Unavailable(f'{namespace} {key}: {error}') from error
        try:  # before the write: the multiplier of the old entry
            _adapt(path, ttl, previous[0],
                   json.dumps(stable(previous[1]), sort_keys=True, default=str) if not text else previous[1],
                   json.dumps(stable(value), sort_keys=True, default=str) if not text else value)
        except (OSError, TypeError, ValueError):
            pass
        _write(path, value, text)
        fail.unlink(missing_ok=True)
        return value


_pending = set()
_pending_lock = threading.Lock()


def refresh_later(namespace, key, fetch, *, path=None, ttl=..., default=None, text=False, force=False):
    """For a long-lived process (the board): return what is cached now (DEFAULT when nothing) and, when it is
    stale and not failing (or FORCE), fetch it in a background thread. One thread per key at a time."""
    has, value, fresh, failing = status(namespace, key, path=path, ttl=ttl, text=text)
    if force or (not fresh and not failing):
        token = (namespace, str(path or key))
        with _pending_lock:
            start = token not in _pending
            _pending.add(token)
        if start:
            def run():
                try:
                    cached(namespace, key, fetch, path=path, ttl=ttl, refresh=force, text=text)
                except Unavailable:
                    pass
                finally:
                    with _pending_lock:
                        _pending.discard(token)
            threading.Thread(target=run, daemon=True).start()
    return value if has else default


def memo(namespace, ttl=...):
    """In-memory cache of a function's answers by arguments, with the namespace TTL and failure backoff
    (the last good answer is returned while failing). For processes that live long (the board)."""
    def decorate(function):
        store = {}
        lock = threading.Lock()

        @functools.wraps(function)
        def wrapper(*args, refresh=False, **kwargs):
            limit = _ttl(namespace, ttl)
            key = (args, tuple(sorted(kwargs.items())))
            now = time.monotonic()
            with lock:
                entry = store.get(key)
            if entry and not refresh:
                if entry.get('ok_at') is not None and (limit is None or now - entry['ok_at'] < limit):
                    return entry['value']
                if entry.get('fail_at') is not None and now - entry['fail_at'] < _backoff(entry, limit):
                    if 'value' in entry:
                        return entry['value']
                    raise Unavailable(f'{namespace} {args}: {entry["error"]} (retry later)')
            try:
                value = function(*args, **kwargs)
            except Exception as error:  # noqa: BLE001
                with lock:
                    entry = store.setdefault(key, {})
                    entry.update(fail_at=now, count=entry.get('count', 0) + 1, error=str(error))
                    if 'value' in entry:
                        return entry['value']
                raise Unavailable(f'{namespace} {args}: {error}') from error
            with lock:
                store[key] = {'value': value, 'ok_at': now}
            return value
        wrapper.cache_clear = store.clear
        return wrapper
    return decorate


def eget(url, timeout=600):
    """Text of URL by eget; an error or an empty answer raises."""
    import subprocess
    result = subprocess.run(['eget', '-q', '-O-', url], capture_output=True, timeout=timeout)
    if result.returncode or not result.stdout.strip():
        raise RuntimeError(f'eget {url}: exit {result.returncode}, {len(result.stdout)} bytes')
    return result.stdout.decode(errors='replace')


def main():
    """cache.py get NAMESPACE URL [--path FILE] [--refresh] - for shell scripts: the cached text of URL
    (the same file other scripts use when --path is given), prints its path; exit 1 when unavailable."""
    import argparse
    import sys
    parser = argparse.ArgumentParser(description=main.__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    p = sub.add_parser('get')
    p.add_argument('namespace', choices=sorted(TTL))
    p.add_argument('url')
    p.add_argument('--path', type=Path)
    p.add_argument('--refresh', action='store_true')
    args = parser.parse_args()
    path = args.path or path_of(args.namespace, args.url, text=True)
    try:
        cached(args.namespace, args.url, lambda: eget(args.url), path=path, text=True, refresh=args.refresh)
    except Unavailable as error:
        print(error, file=sys.stderr)
        return 1
    print(path)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
