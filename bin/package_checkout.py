"""Prepare one explicitly authorized package workspace before starting a CLI worker."""

import ctypes
import errno
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit

import settings


class CheckoutError(ValueError):
    """Checkout preparation failed; no specialist has started."""


def source_for(name):
    spec = importlib.util.spec_from_file_location('package_source', Path(__file__).with_name('package-source.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.package_source(name)


def in_sisyphus(name):
    """Exact current source-package presence; query failures must not mean new."""
    result = subprocess.run([sys.executable, str(Path(__file__).with_name('altrepo-query.py')),
                             'package', name, '--repo', 'sisyphus'],
                            capture_output=True, text=True, timeout=180)
    if result.returncode:
        raise CheckoutError(f'Cannot establish Sisyphus presence for {name}: {result.stderr[:1500]}')
    try:
        data = json.loads(result.stdout)
    except ValueError as error:
        raise CheckoutError('Invalid Sisyphus presence response') from error
    if (not isinstance(data, dict) or data.get('name') != name or data.get('branch') != 'sisyphus'
            or type(data.get('present')) is not bool):
        raise CheckoutError('Invalid Sisyphus presence response')
    return data['present']


def removed_by(name, kind):
    """The girar task that removed NAME from Sisyphus: its repository has no sisyphus branch, only
    old/sisyphus-taskN (a cleaner removal keeps the history there); None otherwise or when unknown.
    Otherwise the checkout fails with an opaque get_gear_spec error (lizardfs, cpprest 2026-10-31)."""
    url = f'git://git.altlinux.org/{kind}/{name[0].lower()}/{name}.git'
    try:
        out = subprocess.run(['git', 'ls-remote', '--heads', url], capture_output=True, text=True,
                             timeout=60, env=dict(os.environ, GIT_TERMINAL_PROMPT='0')).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    heads = re.findall(r'refs/heads/(\S+)', out)
    if not heads or 'sisyphus' in heads:
        return None
    removed = sorted((int(m[1]) for h in heads if (m := re.fullmatch(r'old/sisyphus-task(\d+)', h))), reverse=True)
    return removed[0] if removed else None


def synchronize(path, name, log):
    """Synchronize existing ALT packages before launch; new packages have no gear."""
    if not in_sisyphus(name):
        print(f'[checkout] {name} absent from Sisyphus: no gear pull required', file=log, flush=True)
        return
    if 'gear' not in git(path, 'remote').splitlines():
        # gremote -o asks girar for the package repository (/gears or /srpms) and adds it as gear
        print(f'[checkout] {name} has no gear remote; running gremote -o', file=log, flush=True)
        code = run_clone(['gremote', '-o'], path, dict(os.environ, GIT_TERMINAL_PROMPT='0'), log, timeout=180)
        if code or 'gear' not in git(path, 'remote').splitlines():
            raise CheckoutError(f'{name} exists in Sisyphus but gear is missing and gremote -o failed '
                                f'(exit {code}); git.alt/origin are not substitutes')
    remote = git(path, 'remote', 'get-url', 'gear')
    parsed = urlsplit(remote)
    host, remote_path = parsed.hostname, parsed.path
    if '://' not in remote and ':' in remote:
        host, remote_path = remote.split(':', 1)
        host = host.rsplit('@', 1)[-1]
    # the directory is the first letter as girar files it: lower case, upper for a capitalized name (/gears/T/TORCS.git)
    expected = rf'/(?:gears|srpms)/[{re.escape(name[0].lower() + name[0])}]/{re.escape(name)}\.git/?'
    if host not in ('git.altlinux.org', 'git.alt', 'gitery.altlinux.org', 'gitery') or not re.fullmatch(expected, remote_path):
        raise CheckoutError(f'gear is not the canonical ALT package repository: {remote}')
    # a package that moved to src.rpm builds keeps a stale /gears repo (only old/sisyphus there): pull
    # from /srpms instead (perl-SQL-Abstract 2026-11-26: `gpull -r gear` failed on the stale gear)
    if '/gears/' in remote_path:
        source = source_for(name)
        if isinstance(source, dict) and source.get('source') == 'srpm':
            srpms = remote.replace('/gears/', '/srpms/', 1)
            print(f'[checkout] {name} is built from src.rpm: gear remote {remote} -> {srpms}', file=log, flush=True)
            git(path, 'remote', 'set-url', 'gear', srpms)
            remote = srpms
    before = git(path, 'rev-parse', 'HEAD')
    env = dict(os.environ, GIT_TERMINAL_PROMPT='0', GIT_EDITOR='true')
    # A prepared update already built on gear/sisyphus needs no rebase: rebasing a merge of an
    # upstream release tag (file 5.48: 119 upstream commits) linearizes it and conflicts.
    if (not run_clone(['git', 'fetch', '--quiet', 'gear', 'sisyphus'], path, env, log, timeout=180)
            and subprocess.run(['git', '-C', str(path), 'merge-base', '--is-ancestor', 'FETCH_HEAD', 'HEAD'],
                               capture_output=True).returncode == 0):
        print(f'[checkout] {name}: HEAD {before} already contains gear/sisyphus; no gpull needed', file=log, flush=True)
        return
    # Uncommitted edits (a previous attempt of the same work) are kept as they are when nothing is
    # pulled; they only stop a pull, which could not keep them.
    if git(path, 'status', '--porcelain', '--untracked-files=no'):
        raise CheckoutError('Uncommitted tracked changes: preserve and resolve them before gpull -r gear')
    print(f'[checkout] {name} exists in Sisyphus; running gpull -r gear (HEAD {before})', file=log, flush=True)
    code = run_clone(['gpull', '-r', 'gear'], path, env, log, timeout=180)
    if code and keep_clobbered_tags(path, log):
        code = run_clone(['gpull', '-r', 'gear'], path, env, log, timeout=180)
    if code:
        state = Path(git(path, 'rev-parse', '--absolute-git-dir'))
        if (state / 'rebase-merge').exists() or (state / 'rebase-apply').exists():
            # Return the branch to its state before the pull, never leave it mid-rebase.
            subprocess.run(['git', '-C', str(path), 'rebase', '--abort'], capture_output=True)
            raise CheckoutError(f'gpull -r gear failed (exit {code}): rebase conflict, aborted; '
                                f'HEAD is back at {git(path, "rev-parse", "HEAD")}; resolve manually')
        raise CheckoutError(f'gpull -r gear failed (exit {code}); inspect checkout, no automatic reset or retry')
    print(f'[checkout] gpull -r gear passed; HEAD {git(path, "rev-parse", "HEAD")}', file=log, flush=True)


def keep_clobbered_tags(path, log):
    """Local tags that gear has on other commits stop gpull's tag fetch (liburiparser 0.9.4-alt1,
    2026-10-31): keep each as local/TAG and let gear's tag in. True when a tag was moved."""
    found = subprocess.run(['git', '-C', str(path), 'fetch', '--dry-run', '--tags', 'gear'],
                           capture_output=True, text=True, timeout=180).stderr
    tags = re.findall(r'\[rejected\]\s+(\S+)\s+->\s+\S+\s+\(would clobber existing tag\)', found)
    for tag in tags:
        git(path, 'tag', '-f', 'local/' + tag, tag)
        git(path, 'tag', '-d', tag)
        print(f'[checkout] local tag {tag} differs from gear: kept as local/{tag}', file=log, flush=True)
    return bool(tags)


def category_for(name):
    # Same ecosystem prefixes as package-update-queue.initial_category.
    ecosystem = next((kind for prefix, kind in (
        ('python3-module-', 'python'), ('perl-', 'perl'), ('pear-', 'php'),
        ('node-', 'node'), ('dotnet-', 'dotnet')) if name.startswith(prefix)), 'native')
    categories = settings.get_map('PACKAGE_CATEGORY_DIRS')
    category = categories.get(ecosystem, categories.get('default', 'main'))
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', category):
        raise CheckoutError(f'Invalid package category: {category!r}')
    return category


def git(path, *args):
    result = subprocess.run(['git', '-C', str(path), *args], capture_output=True, text=True, timeout=30)
    if result.returncode:
        raise CheckoutError(f'Invalid Git checkout {path}: {result.stderr.strip()}')
    return result.stdout.strip()


def resolve_spec(path):
    """Use EBU's filename resolver only; never evaluate package RPM macros."""
    ebu = settings.path('EBU_DIR')
    functions = ebu / 'share/eterbuild/functions'
    command = 'get_root_git_dir() { git -C "${1:-.}" rev-parse --show-toplevel; }\n# spec loads gear through load_mod; only trusted EBU function definitions.\nload_mod() { . "$functions/gear"; }\nfunctions="$1"\n. "$functions/spec"\nget_gear_spec "$2"'
    result = subprocess.run(['bash', '-c', command, 'checkout-spec', str(functions), str(path)],
                            capture_output=True, text=True, timeout=30)
    if result.returncode or not result.stdout.strip():
        raise CheckoutError(f'EBU get_gear_spec could not select a spec in {path}: {result.stderr.strip()}')
    selected = Path(result.stdout.strip()).resolve()
    if not selected.is_relative_to(path) or not selected.is_file():
        raise CheckoutError(f'EBU selected spec outside checkout or missing: {selected}')
    return selected.relative_to(path).as_posix()


def validate(path, name, roots):
    path = path.resolve()
    if not any(path != root and path.is_relative_to(root) for root in roots):
        raise CheckoutError(f'Checkout outside authorized package roots: {path}')
    if (path / '.packboat-checkout-incomplete').exists():
        raise CheckoutError(f'Incomplete checkout installation requires inspection: {path}')
    if path.name != name or not (path / '.git').exists():
        raise CheckoutError(f'Not a package Git checkout: {path}')
    if Path(git(path, 'rev-parse', '--show-toplevel')).resolve() != path:
        raise CheckoutError(f'Checkout is not a repository root: {path}')
    files = git(path, 'ls-files', '-z').split('\0')
    selected = resolve_spec(path)
    if selected not in files:
        raise CheckoutError(f'Package identity mismatch: selected spec is not tracked: {selected}')
    if not any(Path(item).name == name + '.spec' for item in files):
        remotes = git(path, 'remote', '-v').splitlines()
        # the spec name need not match the package (EBU get_gear_spec finds it: libwebsockets22 keeps
        # libwebsockets.spec); the package repository remote proves the identity instead: /gears or /srpms,
        # or the personal gitery repository /people/USER/packages/NAME.git (lav 2026-11-12)
        provenance = any(re.search(rf'/(?:(?:gears|srpms)/[^/ ]+|people/[^/ ]+/packages)/{re.escape(name)}\.git\s', line)
                         for line in remotes)
        if not provenance or not any(item.endswith('.spec') for item in files):
            raise CheckoutError(f'Package identity mismatch: no named spec or package remote with tracked spec in {path}')
    git(path, 'rev-parse', '--verify', 'HEAD')
    return path


def install(source, target):
    """Linux atomic rename with NOREPLACE: even a concurrently created empty dir survives."""
    libc = ctypes.CDLL(None, use_errno=True)
    rename = libc.renameat2
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(-100, os.fsencode(source), -100, os.fsencode(target), 1):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), str(target))


def place_checkout(source, target):
    try:
        install(source, target)
    except OSError as error:
        if error.errno in (errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP):
            copy_exclusive(source, target)
            return
        if error.errno != errno.EXDEV:
            raise
        # This private destination-side assembly
        # is needed only when final placement crosses filesystems; no target is
        # exposed until the complete copy is atomically installed without replacement.
        with tempfile.TemporaryDirectory(prefix='.packboat-install-', dir=target.parent) as assembly:
            copy = Path(assembly) / target.name
            shutil.copytree(source, copy, symlinks=True)
            try:
                install(copy, target)
            except OSError as error:
                if error.errno not in (errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP):
                    raise
                copy_exclusive(copy, target)


def copy_exclusive(source, target):
    """NFS lacks RENAME_NOREPLACE. Reserve with mkdir; every child is exclusive.

    An interrupted installation stays marked and cannot be reused. Never remove
    the target on failure, as another actor could have added its own files.
    """
    target.mkdir()
    marker = target / '.packboat-checkout-incomplete'
    with marker.open('x') as output:
        output.write('Installation in progress; inspect before retry.\n')
    def copy(src, dst):
        if src.is_symlink():
            dst.symlink_to(os.readlink(src))
        elif src.is_dir():
            dst.mkdir()
            for item in src.iterdir():
                copy(item, dst / item.name)
            shutil.copystat(src, dst)
        else:
            with src.open('rb') as inp, dst.open('xb') as out:
                shutil.copyfileobj(inp, out)
            shutil.copystat(src, dst)
    for item in source.iterdir():
        copy(item, target / item.name)
    marker.unlink()


def run_clone(command, stage, env, log, timeout=600):
    child = subprocess.Popen(command, cwd=stage, env=env, stdin=subprocess.DEVNULL,
                             stdout=log, stderr=log, start_new_session=True)
    try:
        return child.wait(timeout=timeout)
    except subprocess.TimeoutExpired as error:
        try:
            os.killpg(child.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        # Kill remaining descendants even if the rpmgp shell exited on SIGTERM.
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        child.wait()
        raise CheckoutError(f'rpmgp checkout timed out after {timeout}s; process group stopped') from error


def lock_path(name):
    """flock file serializing checkout preparation of NAME: in the user's runtime dir (tmpfs, gone on reboot),
    not in PACKAGE_ROOT, where they were never removed (261 .packboat-checkout-*.lock, 2026-11-08).
    Unlinking a flock file after use would let a waiter lock an orphaned inode, so they are kept."""
    runtime = os.environ.get('XDG_RUNTIME_DIR')
    base = Path(runtime) if runtime and os.path.isdir(runtime) else settings.tmp_dir()
    directory = base / 'packboat-checkout'
    directory.mkdir(mode=0o700, exist_ok=True)
    return directory / f'{name}.lock'


def prepare(spec, log):
    """Return effective cwd, or None for contracts without package-build authority.

    Called by the host supervisor, under its ordinary OS permissions. It never
    changes sandbox flags or retries a denied operation with elevated privileges.
    """
    if spec.get('sandbox') != 'workspace-write' or 'package-build' not in spec.get('authorized_actions', []):
        return None
    packages = spec.get('packages', [])
    # a group update (board_queue.execution_contract) lists the group members after the main package:
    # the cwd is the main package's checkout, the worker reaches the others by dirs_search
    if not packages or not all(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9+_.-]*', str(p)) for p in packages):
        raise CheckoutError('Package bootstrap requires safe package names')
    name = packages[0]
    root = settings.path('PACKAGE_ROOT')
    if not root or not root.is_dir():
        raise CheckoutError('Configured PACKAGE_ROOT is unavailable')
    root = root.resolve()
    roots = [root, *(Path(value).expanduser().resolve() for value in settings.get_list('PACKAGE_EXTRA_ROOTS'))]
    cwd = Path(spec['cwd']).resolve()
    if cwd != root and not any(cwd != item and cwd.is_relative_to(item) for item in roots):
        raise CheckoutError(f'Contract cwd is outside authorized package roots: {cwd}')
    if spec.get('package_setup') == 'discover':
        if cwd != root:
            raise CheckoutError('Package discovery must start in PACKAGE_ROOT')
        # New packaging requests must resolve the ALT name/source first. The
        # specialist follows build.md; do not clone a presumed existing package.
        print(f'[checkout] discover package identity/source for {name} from {root}', file=log, flush=True)
        return None
    print(f'[checkout] preparing {name}', file=log, flush=True)
    fd = os.open(lock_path(name), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise CheckoutError(f'Checkout preparation already running for {name}') from error
        existing = settings.package_dir(name)
        if existing:
            path = validate(existing, name, roots)
            if cwd != root and cwd != path:
                raise CheckoutError(f'Contract cwd differs from selected checkout: {cwd} != {path}')
            print(f'[checkout] reuse {path}', file=log, flush=True)
            synchronize(path, name, log)
            return path
        target = root / category_for(name) / name
        if cwd != root and cwd != target:
            raise CheckoutError(f'Contract cwd differs from destination: {cwd} != {target}')
        if target.is_dir() and not target.is_symlink() and (target / '.git').exists():
            # a checkout made by hand (rpmgp -g) and never indexed: it is the package's, adopt it
            path = validate(target, name, roots)
            import project_index
            project_index.update(root, [path], True)
            print(f'[checkout] adopt unindexed {path}', file=log, flush=True)
            synchronize(path, name, log)
            return path
        if target.exists() or target.is_symlink():
            raise CheckoutError(f'Refusing to overwrite existing path: {target}')
        if target.parent.resolve() != target.parent:
            raise CheckoutError(f'Refusing symlinked package category: {target.parent}')
        source = source_for(name)
        if not isinstance(source, dict) or source.get('source') not in ('gear', 'srpm'):
            raise CheckoutError(f'No established package source for {name}: {source!r}')
        print(f"[checkout] source={source['source']}: {source.get('evidence', '')}", file=log, flush=True)
        task = removed_by(name, 'gears' if source['source'] == 'gear' else 'srpms')
        if task:
            raise CheckoutError(f'{name} was removed from Sisyphus by girar task #{task} (only '
                                f'old/sisyphus-task{task} is left): the request needs the user to decide '
                                'whether to resurrect the package')
        ebu = settings.path('EBU_DIR')
        rpmgp = ebu / 'bin/rpmgp' if ebu else None
        if not rpmgp or not rpmgp.is_file():
            raise CheckoutError('Configured EBU_DIR/bin/rpmgp is unavailable')
        target.parent.mkdir(exist_ok=True)
        # staged next to the target: package git work lives in PACKAGE_ROOT, not $TMPDIR (lav 2026-11-01),
        # and the final placement stays on one filesystem
        with tempfile.TemporaryDirectory(prefix=f'.packboat-checkout-{name}-', dir=target.parent) as stage:
            env = dict(os.environ, GIT_TERMINAL_PROMPT='0')
            print(f'[checkout] {rpmgp} -g {name}', file=log, flush=True)
            code = run_clone([str(rpmgp), '-g', name], stage, env, log)
            if code:
                raise CheckoutError(f'rpmgp -g {name} failed (exit {code}); no source fallback')
            checkout = validate(Path(stage) / name, name, [Path(stage).resolve()])
            remote = git(checkout, 'remote', 'get-url', 'gear')
            kind = 'gears' if source['source'] == 'gear' else 'srpms'
            if not re.search(rf'/{kind}/[^/]+/{re.escape(name)}\.git$', remote):
                raise CheckoutError(f'Source mismatch: expected /{kind}/ repository, got {remote}')
            place_checkout(checkout, target)
        import project_index
        project_index.update(root, [target], True)
        print(f'[checkout] ready {target}', file=log, flush=True)
        synchronize(target, name, log)
        return target
