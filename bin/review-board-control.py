#!/usr/bin/env python3
"""Start, stop, restart, or inspect the local review board."""

import argparse
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'scripts'))
from settings import Settings  # noqa: E402


settings = Settings.load()
uid = os.getuid()
port = int(settings.get('REVIEW_BOARD_PORT') or 30000 + uid % 30000)
board = ROOT / 'scripts' / 'review-board.py'
runtime = settings.tmp_dir()
pidfile = runtime / f'review-board-{uid}.pid'
logfile = runtime / f'review-board-{uid}.log'


class LocalStatusHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, newurl):
        # Probe the local listener, without following its canonical-host redirect.
        return None


def http_status():
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), LocalStatusHandler())
        with opener.open(f'http://127.0.0.1:{port}/', timeout=2) as response:
            return response.status
    except urllib.error.HTTPError as error:
        with error:
            return error.code
    except (OSError, TimeoutError):
        return None


def is_board_process(pid):
    """Match this checkout's Python script, including a relative launch path."""
    proc = Path('/proc') / str(pid)
    try:
        if proc.stat().st_uid != uid:
            return False
        args = proc.joinpath('cmdline').read_bytes().split(b'\0')
        args = [os.fsdecode(arg) for arg in args if arg]
        if not args or not Path(args[0]).name.startswith('python'):
            return False
        index = 1
        while index < len(args) and args[index].startswith('-'):
            option = args[index]
            if option in ('-c', '-m'):
                return False
            index += 2 if option in ('-W', '-X') else 1
            if option == '--':
                break
        if index >= len(args):
            return False
        script = Path(args[index])
        if not script.is_absolute():
            script = proc.joinpath('cwd').readlink() / script
        if script.resolve() != board.resolve():
            return False
        # Leave explicitly configured instances on other ports alone.
        script_args = args[index + 1:]
        for offset, arg in enumerate(script_args):
            if arg == '--port' and int(script_args[offset + 1]) != port:
                return False
            if arg.startswith('--port=') and int(arg.partition('=')[2]) != port:
                return False
        return True
    except (OSError, ValueError, IndexError):
        return False


def board_pids():
    return sorted(int(proc.name) for proc in Path('/proc').iterdir()
                  if proc.name.isdigit() and is_board_process(int(proc.name)))


def read_pid():
    try:
        pid = int(pidfile.read_text().strip())
        os.kill(pid, 0)
        return pid if pid in board_pids() else None
    except (OSError, ValueError):
        return None


def stop():
    pid = read_pid()
    pids = [pid] if pid else board_pids()
    if not pids:
        pidfile.unlink(missing_ok=True)
        print('review board is not running')
        return 0
    for pid in pids:
        try:
            if not is_board_process(pid):
                continue
            os.kill(pid, 15)
        except ProcessLookupError:
            continue
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline and any(_alive(pid) for pid in pids):
        time.sleep(0.2)
    remaining = [pid for pid in pids if _alive(pid)]
    for pid in remaining:
        if is_board_process(pid):
            os.kill(pid, 9)
    pidfile.unlink(missing_ok=True)
    print('review board stopped')
    return 0


def _alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def start():
    status = http_status()
    pids = board_pids()
    if status and (200 <= status < 400):
        if pids:
            runtime.mkdir(parents=True, exist_ok=True)
            pidfile.write_text(f'{pids[0]}\n')
        print(f'review board already responds: HTTP {status} at http://127.0.0.1:{port}/')
        return 0
    if pids:
        print(f'review-board process exists (PID {pids[0]}), but HTTP on port {port} does not respond', file=sys.stderr)
        return 1
    runtime.mkdir(parents=True, exist_ok=True)
    with logfile.open('ab') as log:
        process = subprocess.Popen(
            [sys.executable, str(board)], cwd=ROOT,
            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
            start_new_session=True, close_fds=True,
        )
    pidfile.write_text(f'{process.pid}\n')
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        status = http_status()
        if status and 200 <= status < 400:
            print(f'review board started (PID {process.pid}): HTTP {status} at http://127.0.0.1:{port}/')
            return 0
        if process.poll() is not None:
            break
        time.sleep(0.2)
    detail = logfile.read_text(errors='replace')[-1200:] if logfile.exists() else ''
    print(f'review board failed to start; see {logfile}\n{detail}', file=sys.stderr)
    pidfile.unlink(missing_ok=True)
    return 1


UNIT = 'packboat.service'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('start', 'stop', 'restart', 'status'))
    action = parser.parse_args().action
    import host_env
    if action != 'status' and host_env.systemd_unit(UNIT):
        # The board runs as a systemd user service: never start a second copy beside it.
        return host_env.systemctl(action, UNIT)
    if action == 'stop':
        return stop()
    if action == 'restart':
        stop()
        return start()
    if action == 'start':
        return start()
    status = http_status()
    if status and 200 <= status < 400:
        pids = board_pids()
        print(f'running: HTTP {status} at http://127.0.0.1:{port}/' + (f' (PID {pids[0]})' if pids else ''))
        return 0
    print(f'not responding on http://127.0.0.1:{port}/')
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
