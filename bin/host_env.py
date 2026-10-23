"""Host environment for long-running Packboat services (board, dispatcher).

The services run under systemd, outside any login or agent session, so the
ssh-agent socket of the session that holds the keys is not inherited and
changes with every login. Before an action that may need ssh (gita, gpush,
rpmbs) the services pick a live agent that has keys.
"""
import glob
import os
import stat
import subprocess
import time

CHECKED = {'at': 0.0}


def agent_keys(path):
    """0 — the agent at PATH has keys, 1 — alive without keys, None — unusable."""
    try:
        info = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
        return None
    try:
        code = subprocess.run(['ssh-add', '-l'], env=dict(os.environ, SSH_AUTH_SOCK=path),
                              stdin=subprocess.DEVNULL, capture_output=True, timeout=5).returncode
    except (OSError, subprocess.SubprocessError):
        return None
    return code if code in (0, 1) else None


def candidates():
    runtime = os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}'
    found = glob.glob('/tmp/ssh-*/agent.*') + [os.path.join(runtime, 'ssh-agent.socket'),
                                              os.path.join(runtime, 'gnupg/S.gpg-agent.ssh')]

    def mtime(path):
        try:
            return os.lstat(path).st_mtime
        except OSError:
            return 0
    return sorted(found, key=mtime, reverse=True)


def ssh_agent():
    """The current SSH_AUTH_SOCK while it has keys, else the newest agent with keys."""
    current = os.environ.get('SSH_AUTH_SOCK')
    if current and agent_keys(current) == 0:
        return current
    alive = None
    for path in candidates():
        keys = agent_keys(path)
        if keys == 0:
            return path
        if keys == 1 and not alive:
            alive = path
    return alive or current


def refresh(max_age=60):
    """Point this process (and its future children) at a usable ssh-agent.

    Rechecked at most every MAX_AGE seconds; cheap enough for every request.
    """
    if time.monotonic() - CHECKED['at'] < max_age:
        return os.environ.get('SSH_AUTH_SOCK')
    CHECKED['at'] = time.monotonic()
    path = ssh_agent()
    if path:
        os.environ['SSH_AUTH_SOCK'] = path
    return path


def systemd_unit(unit):
    """Whether UNIT is an enabled systemd user service (installed by install-services.sh)."""
    try:
        return subprocess.run(['systemctl', '--user', 'is-enabled', '--quiet', unit],
                              capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def systemctl(action, unit):
    """Run systemctl --user ACTION UNIT; return its exit code."""
    return subprocess.run(['systemctl', '--user', action, unit], timeout=60).returncode


if __name__ == '__main__':
    print(refresh() or 'no ssh-agent with keys')
