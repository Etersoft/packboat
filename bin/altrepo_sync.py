"""Synchronous access to ALTRepo services (python3-module-altrepo) for the scripts of this repository.

    from altrepo_sync import rdb, taskoteka
    rdb('site.source_package_versions', 'perl-Coro')      # -> dict (pydantic model dumped by alias)
    rdb('bug.bugzilla_by_maintainer', 'lav')               # None when the API answers 404
    rdb('get', '/site/watch_by_maintainer', {...})         # raw route (JSON as returned; list values = repeated parameters)
    rdb_many('site.source_package_versions', names)        # {name: result or Exception}, concurrent
    taskoteka('tasks', user='lav')                         # girar tasks (git.altlinux.org/tasks/api)

altrepo is asynchronous (aiohttp). One event loop runs in a daemon thread with one client session
per process, so synchronous calls reuse connections (also from several threads of the board).
Requests are written to the netlog (scripts/netlog.py) through an aiohttp trace hook.
RDB requests share one semaphore (ALTREPO_CONCURRENCY, default 4), are spaced ALTREPO_INTERVAL s apart
(default 0.15: RDB answers 429 above ~8 requests/s after a short burst) and are retried on 429 (waits
15/30/45 s), 5xx, network errors and timeouts; 404 gives None.
"""

import asyncio
import atexit
import os
import threading
import time
from urllib.parse import urlencode

import aiohttp
from altrepo import ALTRepo
from altrepo.api import errors

import netlog

NotFound = errors.DataNotFoundError
ATTEMPTS = 4
CONCURRENCY = int(os.environ.get('ALTREPO_CONCURRENCY') or 4)
INTERVAL = float(os.environ.get('ALTREPO_INTERVAL') or 0.15)  # s between RDB requests (it answers 429 above ~8/s)
_semaphore = None
_next = 0.0
_lock = threading.Lock()
_loop = None
_repo = None


def _trace():
    config = aiohttp.TraceConfig()

    async def start(session, context, params):
        context.started = time.monotonic()

    async def end(session, context, params):
        netlog.record('altrepo', str(params.url), context.started, params.response.status)

    async def failed(session, context, params):
        netlog.record('altrepo', str(params.url), context.started, type(params.exception).__name__)

    config.on_request_start.append(start)
    config.on_request_end.append(end)
    config.on_request_exception.append(failed)
    return config


def _client():
    global _loop, _repo
    with _lock:
        if _loop is None:
            _loop = asyncio.new_event_loop()
            threading.Thread(target=_loop.run_forever, name='altrepo', daemon=True).start()

            async def init():
                global _semaphore
                _semaphore = asyncio.Semaphore(CONCURRENCY)
                repo = ALTRepo()
                await repo.init(aiohttp.ClientSession(trace_configs=[_trace()]))
                return repo
            _repo = asyncio.run_coroutine_threadsafe(init(), _loop).result()
            atexit.register(_close)
    return _repo


def _close():
    try:
        asyncio.run_coroutine_threadsafe(_repo.close(), _loop).result(5)
    except Exception:
        pass


def dump(value):
    """Pydantic models (and lists of them) as JSON-ready dicts, field names as in the API."""
    if hasattr(value, 'model_dump'):
        return value.model_dump(mode='json', by_alias=True)
    if isinstance(value, list):
        return [dump(item) for item in value]
    return value


def _delay(error, attempt):
    """Seconds to wait before the next attempt, None when the error is final."""
    if isinstance(error, errors.TooManyRequests):
        return 15 * (attempt + 1)
    if isinstance(error, errors.UnexpectedResponseError):
        return 2 * (attempt + 1) if error.status_code >= 500 else None
    if isinstance(error, (aiohttp.ClientError, asyncio.TimeoutError)):
        return 2 * (attempt + 1)
    return None


async def _pace(delay=0.0):
    """Global spacing of RDB requests; a positive delay (after 429) pauses all of them."""
    global _next
    now = asyncio.get_running_loop().time()
    if delay:
        _next = max(_next, now + delay)
        return
    slot = max(now, _next)
    _next = slot + INTERVAL
    if slot > now:
        await asyncio.sleep(slot - now)


async def _call(target, method, args, kwargs, timeout, semaphore, caller=None):
    """One request with retries; the semaphore is held only while the request is in flight.
    CALLER: netlog.where() of the thread that asked (the request runs in the loop's thread)."""
    if caller:
        netlog.CALLER.set(caller)
    async def once():
        if method == 'get':  # list values as repeated parameters (state=A&state=B), not comma-joined
            path, params = args[0], (args[1] if len(args) > 1 else kwargs.get('params'))
            query = urlencode(params, doseq=True) if params else ''
            return await target._client.get(path + ('?' + query if query else ''))
        function = target
        for part in method.split('.'):
            function = getattr(function, part)
        return dump(await function(*args, **kwargs))
    for attempt in range(ATTEMPTS):
        try:
            if semaphore is None:
                return await asyncio.wait_for(once(), timeout)
            async with semaphore:
                await _pace()
                return await asyncio.wait_for(once(), timeout)
        except NotFound:
            return None
        except Exception as error:
            delay = _delay(error, attempt)
            if delay is None or attempt == ATTEMPTS - 1:
                raise
            if isinstance(error, errors.TooManyRequests) and semaphore is not None:
                await _pace(delay)
            await asyncio.sleep(delay)


def _run(target, method, args, kwargs, timeout, semaphore=None):
    caller = netlog.where()
    return asyncio.run_coroutine_threadsafe(_call(target, method, args, kwargs, timeout, semaphore, caller),
                                            _loop).result()


def run(function, timeout=120):
    """Run `await function(repo)` (repo: the shared altrepo.ALTRepo) and return its result,
    e.g. to gather several requests concurrently."""
    caller = netlog.where()

    async def attributed(repo):
        netlog.CALLER.set(caller)  # the requests of FUNCTION are logged with the thread that asked
        return await function(repo)
    return asyncio.run_coroutine_threadsafe(asyncio.wait_for(attributed(_client()), timeout), _loop).result()


def rdb(method, *args, timeout=120, **kwargs):
    """Call an ALTRepo API method ('group.method' of altrepo.api, or 'get' with a route)."""
    _client()
    return _run(_repo.api, method, args, kwargs, timeout, _semaphore)


def rdb_many(method, items, *, args=lambda item: ((item,), {}), concurrency=None, timeout=120):
    """Call an RDB method for every item concurrently (bounded by the shared semaphore and, if
    given, by CONCURRENCY more) -> {item: result, None for 404, or the Exception after retries}.
    args(item) -> (args, kwargs)."""
    items = list(items)
    repo = _client()
    caller = netlog.where()

    async def gather():
        limit = asyncio.Semaphore(concurrency) if concurrency else None

        async def one(item):
            a, kw = args(item)
            if limit is None:
                return await _call(repo.api, method, a, kw, timeout, _semaphore, caller)
            async with limit:
                return await _call(repo.api, method, a, kw, timeout, _semaphore, caller)
        results = await asyncio.gather(*(one(item) for item in items), return_exceptions=True)
        return dict(zip(items, results))
    return asyncio.run_coroutine_threadsafe(gather(), _loop).result()


def taskoteka(method, *args, timeout=60, **kwargs):
    """Call a taskoteka method ('tasks', 'owners', 'health'; 'get' with a route)."""
    _client()
    return _run(_repo.taskoteka, method, args, kwargs, timeout)


def versions(names, ttl=...):
    """{name: RDB source_package_versions answer (None for 404)} through scripts/cache.py ('rdb-versions',
    10 min unless TTL): cached answers are reused, the missing ones fetched together; a name RDB fails on
    keeps its last answer, or is left out."""
    import cache
    names = list(dict.fromkeys(names))
    result, missing = {}, []
    for name in names:
        has, value, fresh, failing = cache.status('rdb-versions', name, ttl=ttl)
        if fresh or (failing and has):
            result[name] = value
        elif not failing:
            missing.append(name)
    answers = rdb_many('get', missing, args=lambda name: (('/site/source_package_versions', {'name': name}), {}))
    for name, answer in answers.items():
        try:  # stores the answer, or remembers the failure (backoff) and gives the stale one
            result[name] = cache.cached('rdb-versions', name, lambda answer=answer: _raise_or(answer), ttl=ttl,
                                        refresh=True)
        except cache.Unavailable:
            pass
    return result


def branch_packages(branch, ttl=...):
    """{name: {'version', 'release', 'acl', 'maintainers'}} of all source packages of BRANCH in one request
    (RDB packageset/repository_packages, ~3 s, cached as 'rdb-branch-packages' 10 min): cheaper than one
    source_package_versions request per package when many are needed."""
    import cache

    def fetch():
        data = rdb('get', '/packageset/repository_packages', {'branch': branch, 'package_type': 'source'}, timeout=180)
        return {p['name']: {'version': p['version'], 'release': p['release'], 'acl': p.get('acl_list') or [],
                            'maintainers': p.get('maintainers') or []} for p in data.get('packages', [])}
    return cache.cached('rdb-branch-packages', branch, fetch, ttl=ttl)


def branch_versions(names, branches, ttl=...):
    """{name: {branch: 'version-release'}} for NAMES in BRANCHES through branch_packages(): one request per
    branch instead of one per package (a branch whose list fails is left out)."""
    import cache
    result = {name: {} for name in names}
    for branch in branches:
        try:
            packages = branch_packages(branch, ttl)
        except cache.Unavailable:
            continue
        for name in names:
            package = packages.get(name)
            if package:
                result[name][branch] = f"{package['version']}-{package['release']}"
    return result


def _raise_or(answer):
    if isinstance(answer, BaseException):
        raise answer
    return answer
