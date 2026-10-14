"""Synchronous access to ALTRepo services (python3-module-altrepo) for the scripts of this repository.

    from altrepo_sync import rdb, taskoteka
    rdb('site.source_package_versions', 'perl-Coro')      # -> dict (pydantic model dumped by alias)
    rdb('bug.bugzilla_by_maintainer', 'lav')               # None when the API answers 404
    rdb('get', '/site/watch_by_maintainer', {...})         # raw route (JSON as returned)
    taskoteka('tasks', user='lav')                         # girar tasks (git.altlinux.org/tasks/api)

altrepo is asynchronous (aiohttp). One event loop runs in a daemon thread with one client session
per process, so synchronous calls reuse connections (also from several threads of the board).
Requests are written to the netlog (scripts/netlog.py) through an aiohttp trace hook.
"""

import asyncio
import atexit
import threading
import time

import aiohttp
from altrepo import ALTRepo
from altrepo.api import errors

import netlog

NotFound = errors.DataNotFoundError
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


def _run(target, method, args, kwargs, timeout):
    async def call():
        if method == 'get':
            return await target._client.get(*args, **kwargs)
        function = target
        for part in method.split('.'):
            function = getattr(function, part)
        return dump(await function(*args, **kwargs))
    try:
        return asyncio.run_coroutine_threadsafe(asyncio.wait_for(call(), timeout), _loop).result()
    except NotFound:
        return None


def run(function, timeout=120):
    """Run `await function(repo)` (repo: the shared altrepo.ALTRepo) and return its result,
    e.g. to gather several requests concurrently."""
    return asyncio.run_coroutine_threadsafe(asyncio.wait_for(function(_client()), timeout), _loop).result()


def rdb(method, *args, timeout=120, **kwargs):
    """Call an ALTRepo API method ('group.method' of altrepo.api, or 'get' with a route)."""
    return _run(_client().api, method, args, kwargs, timeout)


def taskoteka(method, *args, timeout=60, **kwargs):
    """Call a taskoteka method ('tasks', 'owners', 'health'; 'get' with a route)."""
    return _run(_client().taskoteka, method, args, kwargs, timeout)
