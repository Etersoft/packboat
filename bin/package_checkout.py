"""Prepare one explicitly authorized package workspace before starting a CLI worker."""

import ctypes
import errno
import fcntl
import importlib.util
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile

import settings


class CheckoutError(ValueError):
    """Checkout preparation failed; no specialist has started."""


def source_for(name):
    spec = importlib.util.spec_from_file_location('package_source', Path(__file__).with_name('package-source.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.package_source(name)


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
        provenance = any(re.search(rf'/(?:gears|srpms)/[^/ ]+/{re.escape(name)}\.git\s', line) for line in remotes)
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
        # Clone/download remains in $TMPDIR/claude. This private destination-side assembly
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


def prepare(spec, log):
    """Return effective cwd, or None for contracts without package-build authority.

    Called by the host supervisor, under its ordinary OS permissions. It never
    changes sandbox flags or retries a denied operation with elevated privileges.
    """
    if spec.get('sandbox') != 'workspace-write' or 'package-build' not in spec.get('authorized_actions', []):
        return None
    packages = spec.get('packages', [])
    if len(packages) != 1 or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9+_.-]*', packages[0]):
        raise CheckoutError('Package bootstrap requires exactly one safe package name')
    name = packages[0]
    root = settings.path('PACKAGE_ROOT')
    if not root or not root.is_dir():
        raise CheckoutError('Configured PACKAGE_ROOT is unavailable')
    root = root.resolve()
    roots = [root, *(Path(value).expanduser().resolve() for value in settings.get_list('PACKAGE_EXTRA_ROOTS'))]
    cwd = Path(spec['cwd']).resolve()
    if cwd != root and not any(cwd != item and cwd.is_relative_to(item) for item in roots):
        raise CheckoutError(f'Contract cwd is outside authorized package roots: {cwd}')
    print(f'[checkout] preparing {name}', file=log, flush=True)
    lock_path = root / f'.packboat-checkout-{name}.lock'
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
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
            return path
        target = root / category_for(name) / name
        if cwd != root and cwd != target:
            raise CheckoutError(f'Contract cwd differs from destination: {cwd} != {target}')
        if target.exists() or target.is_symlink():
            raise CheckoutError(f'Refusing to overwrite existing path: {target}')
        if target.parent.resolve() != target.parent:
            raise CheckoutError(f'Refusing symlinked package category: {target.parent}')
        source = source_for(name)
        if not isinstance(source, dict) or source.get('source') not in ('gear', 'srpm'):
            raise CheckoutError(f'No established package source for {name}: {source!r}')
        print(f"[checkout] source={source['source']}: {source.get('evidence', '')}", file=log, flush=True)
        ebu = settings.path('EBU_DIR')
        rpmgp = ebu / 'bin/rpmgp' if ebu else None
        if not rpmgp or not rpmgp.is_file():
            raise CheckoutError('Configured EBU_DIR/bin/rpmgp is unavailable')
        target.parent.mkdir(exist_ok=True)
        temp_root = settings.tmp_dir()
        with tempfile.TemporaryDirectory(prefix=f'checkout-{name}-', dir=temp_root) as stage:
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
        print(f'[checkout] ready {target}', file=log, flush=True)
        return target
