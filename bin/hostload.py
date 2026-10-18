"""Whether the build host can take more work now: the 1-min load average and free memory.

    from hostload import busy, wait
    reason = busy()        # '' when there is room, else why not
    wait('netdata')        # sleep until there is room (hasher-build.py before each build)

Limits (config.md / config.local.md): AGENT_MAX_LOAD (default 3/4 of the CPUs), AGENT_MIN_MEM_GB (default 4).
board-agents.py hands out no new building agents while busy; hasher-build.py starts no new build.
"""

import os
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import settings  # noqa: E402


def max_load():
    return float(settings.get('AGENT_MAX_LOAD') or 0.75 * (os.cpu_count() or 4))


def min_mem_gb():
    return float(settings.get('AGENT_MIN_MEM_GB') or 4)


def available_gb():
    try:
        return int(re.search(r'^MemAvailable:\s+(\d+)', Path('/proc/meminfo').read_text(), re.M)[1]) / 2**20
    except (OSError, TypeError):
        return None


def busy():
    """'' when the host has room for one more build, else the reason."""
    load = os.getloadavg()[0]
    if load > max_load():
        return f'load average {load:.1f} > AGENT_MAX_LOAD {max_load():g}'
    available = available_gb()
    if available is not None and available < min_mem_gb():
        return f'MemAvailable {available:.1f} GB < AGENT_MIN_MEM_GB {min_mem_gb():g}'
    return ''


def wait(what='build', poll=30, limit=4 * 3600):
    """Sleep while busy() (at most LIMIT seconds), telling once on stderr why."""
    started, told = time.time(), ''
    while (reason := busy()) and time.time() - started < limit:
        if reason.split()[0] != told:
            print(f'hostload: {what} waits: {reason}', file=sys.stderr, flush=True)
            told = reason.split()[0]
        time.sleep(poll)
    if told:
        print(f'hostload: {what} starts after {int(time.time() - started)} s', file=sys.stderr, flush=True)
