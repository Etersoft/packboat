#!/usr/bin/python3
"""Host checks behind a worker's SYSTEM_BLOCKER: the queue stops only on what a script confirms.

A worker reports `SYSTEM_BLOCKER[category]: reason` in free text; models put the prefix on package
failures too (libts, 2026-10-25: «SYSTEM_BLOCKER[permissions]: … нет подтверждённой системной ошибки»).
problems(category, packages) runs the bounded host checks of that category and returns the failures
found ([] — the environment is fine and the report is the job's own failure).

  disk         free space of the temporary and hasher directories
  hasher       hasher-priv identities of this process (board_runtime_checks.hasher_checks)
  network      DNS and TCP to gitery, gyle, git.altlinux.org and GitHub
  permissions  ssh to gitery/gyle with the stable agent link, writes to package checkouts and caches
  runtime      the local board answers, ssh to gyle
"""

import os
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import host_env  # noqa: E402
import settings  # noqa: E402

SSH_HOSTS = ('gitery', 'gyle')  # ~/.ssh/config aliases: their real endpoints come from `ssh -G`
HOSTS = (('git.altlinux.org', 443), ('github.com', 443))
CATEGORIES = ('disk', 'hasher', 'network', 'permissions', 'runtime')


def disk():
    from board_queue_health import disk_problem
    problem = disk_problem()
    return [problem] if problem else []


def hasher():
    from board_runtime_checks import hasher_checks
    try:
        hasher_checks(settings.hasher_dir(), [])
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return [f'hasher: {error}']
    return []


def endpoint(alias):
    config = subprocess.run(['ssh', '-G', alias], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                            timeout=10, check=True).stdout.splitlines()
    value = dict(line.split(None, 1) for line in config if ' ' in line)
    return value.get('hostname', alias), int(value.get('port', 22))


def network():
    found = []
    for host, port in [endpoint(alias) for alias in SSH_HOSTS] + list(HOSTS):
        try:
            socket.create_connection((host, port), timeout=8).close()
        except OSError as error:
            found.append(f'{host}:{port}: {error}')
    return found


def ssh(host):
    host_env.refresh(max_age=0)
    try:
        result = subprocess.run(['ssh', '-n', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8', host, 'help'],
                                capture_output=True, text=True, timeout=30)
    except subprocess.SubprocessError as error:
        return [f'ssh {host} help: {error}']
    if result.returncode:
        return [f'ssh {host} help: exit {result.returncode}: {result.stderr.strip()[-300:]}']
    return []


def writable(directory):
    try:
        with tempfile.NamedTemporaryFile(prefix='packboat-probe-', dir=directory):
            pass
    except OSError as error:
        return [f'{directory}: {error}']
    return []


def permissions(packages=()):
    found = ssh('gitery') + ssh('gyle')
    places = [settings.tmp_dir(), Path(os.environ.get('XDG_CACHE_HOME', Path.home() / '.cache'))]
    for name in packages:
        checkout = settings.package_dir(name)
        if checkout and Path(checkout, '.git').is_dir():
            places.append(Path(checkout, '.git'))
    for place in places:
        if Path(place).is_dir():
            found += writable(place)
    return found


def runtime():
    found = []
    result = subprocess.run([sys.executable, str(Path(__file__).with_name('review-board-control.py')), 'status'],
                            capture_output=True, text=True, timeout=30)
    if result.returncode:
        found.append('board: ' + (result.stdout + result.stderr).strip()[-300:])
    return found + ssh('gyle')


def problems(category, packages=()):
    """Failures the host checks of CATEGORY confirm now; [] when the environment is fine."""
    if category not in CATEGORIES:
        raise ValueError(f'unknown environment category: {category}')
    try:
        found = disk() if category == 'disk' else hasher() if category == 'hasher' else \
            network() if category == 'network' else permissions(packages) if category == 'permissions' else runtime()
    except (OSError, subprocess.SubprocessError) as error:
        found = [f'{category} probe: {type(error).__name__}: {error}']
    return found if category == 'disk' else disk() + found


if __name__ == '__main__':
    for name in sys.argv[1:] or CATEGORIES:
        print(name, problems(name) or 'ok')
