"""Host checks of a package worker's runtime before the model starts (board-dispatcher.py
prelaunch_access) and of the hasher identities (board_env_probe.py). No model, no retries."""
import os
from pathlib import Path
import pwd
import re
import socket
import subprocess
import tempfile
from urllib.parse import urlsplit


NEW_PACKAGE_PROBE = 'https://git.altlinux.org/gears/r/rpm.git'


class CheckoutPreflightError(ValueError):
    """A checkout configuration problem, not evidence of a shared outage."""


def checks(checkout, results=None):
    if results is None:
        results = []
    pwd.getpwuid(os.getuid())
    results.append('UID resolved through NSS')
    if os.statvfs(checkout).f_flag & os.ST_RDONLY:
        raise ValueError('Package filesystem is read-only')
    def git(*args):
        result = subprocess.run(['git', '-C', str(checkout), *args], capture_output=True,
                                text=True, timeout=20, env=dict(os.environ, GIT_TERMINAL_PROMPT='0'))
        if result.returncode:
            raise ValueError(result.stderr[:1500])
        return result.stdout.strip()
    metadata = Path(git('rev-parse', '--absolute-git-dir')).resolve()
    if not metadata.is_relative_to(checkout.resolve()):
        raise ValueError('Git metadata is outside the verified checkout')
    if os.statvfs(metadata).f_flag & os.ST_RDONLY:
        raise ValueError('Git metadata filesystem is read-only')
    with tempfile.NamedTemporaryFile(prefix='packboat-preflight-', dir=metadata) as probe:
        probe.write(b'preflight\n')
        probe.flush()
        os.fsync(probe.fileno())
    results.append('Disposable Git metadata write and cleanup passed')
    remotes = git('remote').splitlines()
    # Connectivity only: git.alt is a submission destination, not a substitute
    # for the worker's mandatory gpull -r gear on existing Sisyphus packages.
    preferred = ('gear', 'origin', 'git.alt')
    remote_name = next((name for name in preferred if name in remotes), None)
    if not remote_name and remotes:
        remote_name = sorted(remotes)[0]
    if remote_name:
        remote = git('remote', 'get-url', remote_name)
    else:
        # a new package that was never pushed has no remote yet (koharu, 2026-11-12): its own repository
        # cannot be probed, so the network read is checked on a public Sisyphus gear instead
        remote = NEW_PACKAGE_PROBE
        results.append('No Git remote yet (new package): network read probed on ' + remote)
    parsed = urlsplit(remote)
    host = parsed.hostname if parsed.scheme in ('ssh', 'http', 'https', 'git') else None
    if not host and '://' not in remote and re.fullmatch(r'(?:[\w.-]+@)?[\w.-]+:[^\s]+', remote):
        host = remote.split(':', 1)[0].split('@')[-1]
    if not host:
        raise CheckoutPreflightError('Remote transport is not a supported network read probe')
    if host.startswith('-'):
        raise CheckoutPreflightError('Unsafe configured remote hostname')
    if parsed.scheme == 'ssh' or '://' not in remote:
        config = subprocess.run(['ssh', '-G', host], capture_output=True, text=True, timeout=10, check=True)
        host = next((line.split(None, 1)[1] for line in config.stdout.splitlines()
                     if line.startswith('hostname ')), host)
    socket.getaddrinfo(host, None)
    results.append('Configured remote hostname resolved')
    git('-c', 'protocol.allow=never', '-c', 'protocol.ssh.allow=always',
        '-c', 'protocol.http.allow=always', '-c', 'protocol.https.allow=always', '-c', 'protocol.git.allow=always',
        '-c', 'core.sshCommand=ssh -o BatchMode=yes -o ConnectTimeout=8 -o StrictHostKeyChecking=yes '
        '-o ControlMaster=no -o ControlPath=none -o ForwardAgent=no', 'ls-remote', remote, 'HEAD')
    results.append('Configured remote HEAD read passed (no fetch)')
    return results


def hasher_checks(workdir, results):
    """Check host identities, without assuming which build slot will be selected.

    rpmbsh selects and locks its directory later. Inspecting the configured base
    chroot here races other builds and can reject a job using another slot (or
    rpmbb, which does not use hasher). hsh validates the selected chroot and locks
    its user pair at execution time; busy slots and pairs wait there.
    """
    helper_dir = '/usr/libexec/hasher-priv'
    identity = pwd.getpwuid(os.getuid())
    config_dir = Path('/etc/hasher-priv/user.d')
    numbers = {0}
    for prefix in (identity.pw_name, str(identity.pw_uid)):
        for config in config_dir.glob(prefix + ':*'):
            suffix = config.name.rsplit(':', 1)[1]
            if re.fullmatch(r'[1-9][0-9]*', suffix):
                numbers.add(int(suffix))
    process_groups = set(os.getgroups()) | {os.getegid()}
    missing = []
    for number in sorted(numbers):
        for member in (1, 2):
            command = [f'{helper_dir}/getugid{member}.sh'] + ([f'-{number}'] if number else [])
            reply = subprocess.run(command, capture_output=True, text=True, timeout=10, check=True)
            if not re.fullmatch(r'[1-9][0-9]*:[1-9][0-9]*', reply.stdout.strip()):
                raise ValueError('Invalid hasher-priv identity response')
            gid = int(reply.stdout.strip().split(':')[1])
            if gid not in process_groups:
                missing.append(f'config {number} user{member} gid {gid}')
    if missing:
        raise ValueError('Hasher groups missing from current process: ' + ', '.join(missing)
                         + '. Refresh login/service-manager supplementary groups; restarting a child '
                           'service alone retains the old groups. Recheck before resuming the queue.')
    results.append('hasher-priv user identities accessible')
    results.append('Hasher directory and user-pair locking deferred to build slot selection')
