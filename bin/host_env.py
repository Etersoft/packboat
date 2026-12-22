#!/usr/bin/python3
"""Host environment for long-running Packboat services (board, dispatcher).

The services run under systemd, outside any login or agent session, so the
ssh-agent socket of the session that holds the keys is not inherited and
changes with every login. Before an action that may need ssh (gita, gpush,
rpmbs) the services pick a live agent that has keys.

The agents here are mostly forwarded by sshd (/tmp/ssh-*/agent.PID): such a
socket lives only as long as its ssh connection. A worker running for minutes
must not hold one of them by its path, so the services export the stable
symlink $XDG_RUNTIME_DIR/packboat-ssh-agent and keep it pointed at a live agent
with keys (ssh follows the link on every connection). The link keeps its agent
while that one works; a new one is the longest-lived agent with keys, since an
ssh session that has lasted is the one likely to last.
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


def runtime_dir():
    return os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}'


def link_path():
    return os.path.join(runtime_dir(), 'packboat-ssh-agent')


def candidates():
    """Agent sockets, the longest-lived first."""
    runtime = runtime_dir()
    found = glob.glob('/tmp/ssh-*/agent.*') + [os.path.join(runtime, 'ssh-agent.socket'),
                                              os.path.join(runtime, 'gnupg/S.gpg-agent.ssh')]

    def mtime(path):
        try:
            return os.lstat(path).st_mtime
        except OSError:
            return 0
    return sorted((path for path in found if mtime(path)), key=mtime)


def ssh_agent():
    """The agent behind the link while it has keys, else the current SSH_AUTH_SOCK with keys,
    else the longest-lived agent with keys (an agent without keys when none has them)."""
    link = link_path()
    try:
        linked = os.readlink(link)
    except OSError:
        linked = None
    current = os.environ.get('SSH_AUTH_SOCK')
    for path in (linked, current if current != link else None):
        if path and agent_keys(path) == 0:
            return path
    alive = None
    for path in candidates():
        keys = agent_keys(path)
        if keys == 0:
            return path
        if keys == 1 and not alive:
            alive = path
    return alive or current


def point_link(path):
    """Atomically point the stable link at PATH; False when the runtime dir is not writable."""
    link = link_path()
    try:
        if os.readlink(link) == path:
            return True
    except OSError:
        pass
    temporary = f'{link}.{os.getpid()}'
    try:
        if os.path.lexists(temporary):
            os.unlink(temporary)
        os.symlink(path, temporary)
        os.replace(temporary, link)
        return True
    except OSError:
        return False


def refresh(max_age=60):
    """Point this process (and its future children) at a usable ssh-agent through the stable link.

    Rechecked at most every MAX_AGE seconds; cheap enough for every request. Long-running services call it
    periodically too: the link then follows agents for workers started earlier.
    """
    if time.monotonic() - CHECKED['at'] < max_age:
        return os.environ.get('SSH_AUTH_SOCK')
    CHECKED['at'] = time.monotonic()
    path = ssh_agent()
    if path:
        os.environ['SSH_AUTH_SOCK'] = link_path() if point_link(path) else path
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
