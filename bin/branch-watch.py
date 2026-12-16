#!/usr/bin/python3
"""Tracked packages for stable branches (p11, c11f1, p10, c10f2, c9f2): versions, changelog, branch tasks, send.

Usage: branch-watch.py [UPDATE_QUEUE] [--json]       print the table (or JSON)
       branch-watch.py send BRANCH PKG [PKG ...] -m REASON [UPDATE_QUEUE] [--dry-run] [--copy SRC ...] [--commit]
                            [--task N] [--del PKG ...]
       branch-watch.py check BRANCH PKG [PKG ...] [UPDATE_QUEUE] [--json]
       branch-watch.py links [UPDATE_QUEUE] [--json]
       branch-watch.py resync TASK [UPDATE_QUEUE] [--dry-run]
       branch-watch.py chain [--dry-run] [--task N]

Tracked = packages of the review-board cards sent to Sisyphus (committed) plus
UPDATE_QUEUE/branch-watch.json "packages", minus its "excluded". Groups come from
STATE_DIR/manifests/package-groups.json ("order"): a group is sent as one
task in that order. For every package: our version (newest card or Sisyphus),
Sisyphus/branch versions (RDB), changelog entries the branch lacks (from the
package checkout, else the Sisyphus spec in SPECS_DIR), security marks
(CVE/GHSA/security) and open tasks of the package in the branches (taskoteka).

send: gita new BRANCH; gita add NEW build NAME.git=VERSION-RELEASE for every
package (tag from the personal gitery repo; `copy NAME` when there is no tag and
Sisyphus already has that version; a package sent from src.rpm gets the same src.rpm of
our Sisyphus task, uploaded to girar as `task add srpm`); `gita deps NEW add SISTASK` only when the
Sisyphus task's taskoteka state is BUILDING; otherwise test without that dependency. Then
gita run NEW -m REASON (test-only: the commit stays with the user), or with --commit
gita commit NEW -m REASON (the board's "send" button: branch tasks then wait for approval, EPERM).
The release sent is the newest of: our card/checkout, Sisyphus, and our open (not yet committed)
Sisyphus task carrying the package - so a new version goes to the branch right after its Sisyphus
task is sent, without waiting for its commit.
--copy SRC: `gita add NEW copy SRC` before the packages (a dependency the branch lacks).

links: our open branch tasks against Sisyphus - for every package of a branch task the release it
carries (tag of the subtask), the Sisyphus task that built it (RDB) or our open Sisyphus task with it,
and a NEWER release when there is one: in our open Sisyphus task (a fix in progress) or already in
Sisyphus. A branch can't take a release Sisyphus does not have, and a fix found in a branch is made in
Sisyphus first - links shows which branch copies have to follow.
chain: commit order Sisyphus -> branch. A branch task is sent without a dependency on our open Sisyphus task
(unless that one is BUILDING) so that it is tested at once; when it is TESTED/EPERM and its Sisyphus task
is still open, `gita deps TASK add SISTASK` (resets it to NEW) and `gita run`: it waits POSTPONED and
builds by itself after the Sisyphus commit. The board looks every 10 minutes (chain --dry-run in it) and queues a
job for each such task (board_external_actions.py, action girar-deps): the worker runs `chain --task N`.
resync TASK: replace the stale packages of the branch task with the newer release (gita add TASK build
NAME.git=TAG, or copy NAME when only Sisyphus has it), gita deps on the Sisyphus task only in BUILDING,
gita run TASK; existing dependencies are kept, the commit (approval) stays with the user.

check: unmet build (BuildRequires of the src.rpm of the tag) and runtime (Requires of
the binary packages from the Sisyphus build task) dependencies of the packages sent
together, resolved with `apt-get install -s` in a docker container of the branch
(alt-test:BRANCH); for each unmet dep the Sisyphus package/source that satisfies it.
"""

import argparse
import concurrent.futures
import functools
import importlib.util
import json
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import netlog  # noqa: E402
netlog.enable()  # log external requests (urllib, eget, ssh) with the caller
from girar_tasks import task_rows  # noqa: E402
from altrepo_sync import branch_versions, rdb, versions, taskoteka  # noqa: E402
from girar_tasks import build_subtasks, listing, task_full, task_info  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
import board_store  # noqa: E402
import cache  # noqa: E402
import package_busy  # noqa: E402
import package_groups  # noqa: E402
import settings  # noqa: E402
# security fixes go to c11f1 and c10f2 as well; c9f2 is still supported (docs/rules.md)
BRANCHES = ['p11', 'c11f1', 'p10', 'c10f2', 'c9f2']
BULK_FROM = 20  # more names than this: whole branch lists instead of per-package RDB requests
SECURITY = re.compile(r'CVE-\d{4}-\d+|GHSA-[\w-]+|security', re.I)
CACHE = {}


def queue_module():
    spec = importlib.util.spec_from_file_location('package_update_queue', ROOT / 'bin/package-update-queue.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def config(key, default=''):
    """A setting of config.md / config.local.md (bin/settings.py)."""
    return settings.get(key) or default


def groups():
    """{package: (group, [packages in task order])} from STATE_DIR/manifests/package-groups.json."""
    result = {}
    for group in package_groups.groups().values():
        for name in group['order']:
            result.setdefault(name, (group['name'], group['order']))
    return result


def _versions_of(data):
    return {v['branch']: f"{v['version']}-{v['release']}" for v in (data or {}).get('versions', [])}


def gears_head_evr(name, branch):
    """version-release of the tag at the head of BRANCH in /gears/X/NAME.git (None: no gear repo, no tag
    there): fresher than RDB, which takes Sisyphus once a day."""
    url = f'git://git.altlinux.org/gears/{name[0].lower()}/{name}.git'
    try:
        out = subprocess.run(['git', 'ls-remote', url, f'refs/heads/{branch}', 'refs/tags/*'], capture_output=True,
                             text=True, timeout=30).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    refs = [line.split('\t') for line in out.splitlines() if '\t' in line]
    head = next((sha for sha, ref in refs if ref == f'refs/heads/{branch}'), None)
    tags = [ref[len('refs/tags/'):-3] for sha, ref in refs if sha == head and ref.endswith('^{}')]
    return tags[0] if head and tags else None


def rdb_versions(name):
    """{branch: version-release} of NAME (RDB through altrepo_sync.versions, cached 10 min)."""
    return rdb_versions_many([name])[name]


def rdb_versions_many(names):
    """{name: {branch: version-release}} for all names: many names - the whole package lists of Sisyphus and
    the tracked branches (one RDB request per branch), a few - per package (cached answers reused)."""
    if len(names) > BULK_FROM:
        return branch_versions(names, ['sisyphus'] + BRANCHES)
    answers = versions(names)
    return {n: _versions_of(answers.get(n)) for n in names}


def changelog(spec_text):
    """[(evr, header, [lines])] newest first."""
    body = spec_text.split('\n%changelog\n', 1)
    entries = []
    for block in (body[1] if len(body) > 1 else '').split('\n* ')[0:]:
        block = block.lstrip('* ').strip('\n')
        if not block:
            continue
        head, *lines = block.split('\n')
        evr = re.search(r'(\S+-alt\S*)\s*$', head)
        entries.append(((evr[1] if evr else '').split(':')[-1], head, [l for l in lines if l.strip()]))
    return entries


def package_dir(name, cards):
    for card in cards:
        for directory in card.get('dirs', []):
            if Path(directory).name == name:
                return Path(directory)
    return settings.package_dir(name)



def spec_text(name, directory):
    if directory and directory.is_dir():
        for spec in list(directory.glob('*.spec')) + list(directory.glob('.gear/*.spec')):
            return spec.read_text(errors='replace')
    specs = settings.path('SPECS_DIR')
    for spec in specs.glob(f'*/{name}.spec') if specs else ():
        return spec.read_text(errors='replace')
    return ''


def evr_of(card_line):
    """Version of 'NAME OLD -> NEW' card line."""
    match = re.match(r'\S+ .*?->\s*(\S+)', card_line)
    return match[1] if match else None


def tracked(directory):
    board = board_store.read(directory / 'review-board.json')
    try:
        watch = json.loads((directory / 'branch-watch.json').read_text())
    except (OSError, ValueError):
        watch = {}
    return board, watch


def rows(directory, gita_rows, committed_tasks, branches=BRANCHES):
    """Data for the branches page."""
    queue = queue_module()
    board, watch = tracked(directory)
    cards = board.get('tasks', [])
    names, sis_task = [], {}
    for card in cards:
        if int(card['task']) in committed_tasks:
            for line in card.get('packages', []):
                name = line.split()[0]
                if name != 'rebuild' and name not in names:
                    names.append(name)
                sis_task[name] = int(card['task'])
    names += [n for n in watch.get('packages', []) if n not in names]
    group_of = groups()
    for name in list(names):  # a group goes to a branch together: track all its members
        for member in group_of.get(name, (None, []))[1]:
            if member not in names:
                names.append(member)
    names = [n for n in names if n not in set(watch.get('excluded', []))]
    versions = rdb_versions_many(names)
    result = []
    for name in names:
        card = next((c for c in reversed(cards) if any(l.split()[0] == name for l in c.get('packages', []))), {})
        directory_ = package_dir(name, cards)
        entries = changelog(spec_text(name, directory_))
        sisyphus = versions[name].get('sisyphus')
        ours = entries[0][0] if entries else sisyphus
        if sisyphus and ours != sisyphus and evr_cmp(queue, sisyphus, ours) > 0:
            ours = sisyphus  # a stale checkout: Sisyphus got newer releases from other maintainers
        row = {'name': name, 'ours': ours, 'sisyphus': versions[name].get('sisyphus'),
               'sisyphus_task': sis_task.get(name), 'branches': {}, 'group': None, 'dir': str(directory_ or '')}
        if name in group_of:
            row['group'] = {'name': group_of[name][0], 'order': group_of[name][1]}
        for branch in branches:
            have = versions[name].get(branch)
            missing = []
            for evr, head, lines in entries:
                if have and evr_cmp(queue, evr, have) <= 0:
                    break  # the branch already has this entry and everything older
                missing.append({'evr': evr, 'head': head, 'lines': lines,
                                'security': bool(SECURITY.search('\n'.join(lines)))})
            tasks = [{'task': r['task'], 'state': r['state'], 'try': r['try']} for r in gita_rows
                     if r['branch'] == branch and re.search(rf'(^|[\s/]){re.escape(name)}(\.git)?[=\s]|copy {re.escape(name)}\b|\({re.escape(name)}\)',
                                                            r['subtasks'] + ' ')]
            row['branches'][branch] = {'version': have, 'missing': missing, 'tasks': tasks,
                                       'security': any(m['security'] for m in missing),
                                       'behind': bool(missing) or (have is None)}
        row['security'] = any(b['security'] for b in row['branches'].values())
        result.append(row)
    return result


def evr_cmp(queue, left, right):
    """-1/0/1 for [EPOCH:]VERSION-RELEASE strings (epoch, then rpmvercmp of version, then release)."""
    le, _, left = left.rpartition(':') if ':' in left else ('0', '', left)
    re_, _, right = right.rpartition(':') if ':' in right else ('0', '', right)
    if int(le or 0) != int(re_ or 0):
        return 1 if int(le or 0) > int(re_ or 0) else -1
    lv, _, lr = left.rpartition('-')
    rv, _, rr = right.rpartition('-')
    return queue.compare_versions(lv, rv) or queue.compare_versions(lr, rr)


def run(command, log, stdin=None):
    result = subprocess.run(command, capture_output=True, text=True, timeout=300, input=stdin)
    log.append('$ ' + ' '.join(command) + '\n' + (result.stdout + result.stderr).strip())
    return result


def spec_epoch(directory):
    """Epoch (Serial) of the package checkout's spec, 0 without one."""
    for spec in Path(directory or '/nonexistent').glob('*.spec'):
        match = re.search(r'^(?:Epoch|Serial):\s*(\d+)', spec.read_text(errors='replace'), re.M)
        return int(match[1]) if match else 0
    return 0


def gitery_tag_id(name, evr, fresh=False):
    """Object id of tag EVR in the personal gitery repo ('' without it; cached a few minutes, FRESH asks gitery now)."""
    def fetch():
        for attempt in range(3):
            result = subprocess.run(['git', 'ls-remote', f'{settings.gitery_host()}:/people/{settings.gitery_user()}/packages/{name}.git',
                                     f'refs/tags/{evr}'], capture_output=True, text=True, timeout=60)
            if not result.returncode:
                return result.stdout.split()[0] if result.stdout.strip() else ''
            time.sleep(2 * (attempt + 1))
        raise cache.Unavailable(f'git ls-remote {name} failed')
    try:
        return cache.cached('gitery-tag', f'{name}={evr}', fetch, refresh=fresh)
    except cache.Unavailable:
        return None  # unknown: not a reason to call the copy stale


def gears_tag_id(name, evr):
    """Object id of tag EVR in /gears (what Sisyphus built from), '' without it, None when unknown."""
    def fetch():
        result = subprocess.run(['git', 'ls-remote', f'https://git.altlinux.org/gears/{name[0]}/{name}.git',
                                 f'refs/tags/{evr}'], capture_output=True, text=True, timeout=60)
        if result.returncode:
            raise cache.Unavailable(f'git ls-remote gears {name} failed')
        return result.stdout.split()[0] if result.stdout.strip() else ''
    try:
        return cache.cached('gitery-tag', f'gears:{name}={evr}', fetch)
    except cache.Unavailable:
        return None


def tag_exists(name, evr):
    """Whether the personal gitery repo has tag EVR; a failed ssh (many in a row get refused now and then)
    is retried, only a clean answer counts."""
    for attempt in range(3):
        result = subprocess.run(['git', 'ls-remote', f'{settings.gitery_host()}:/people/{settings.gitery_user()}/packages/{name}.git',
                                 f'refs/tags/{evr}'], capture_output=True, text=True, timeout=60)
        if not result.returncode:
            return bool(result.stdout.strip())
        time.sleep(2 * (attempt + 1))
    return False


# --- dependency pre-check for a branch task -------------------------------------------------
# Build requirements come from the src.rpm of the exact tag (gear -t TAG --rpmbuild -- rpmbuild -bs),
# runtime requirements from the binary packages of that version (girar task repo of the Sisyphus
# build). Both are turned into small stand-in rpms (build: one package requiring all BuildRequires;
# runtime: same name/EVR/provides as the real package, ABI-level requires dropped because a rebuild
# in the branch regenerates them) and `apt-get install -s` resolves them in the branch repository
# inside a docker container. Packages sent together satisfy each other.

CHECK_DIR = settings.tmp_dir() / 'branch-check'
IMAGES = {'p11': ['alt-test:p11', 'alt:p11'], 'p10': ['alt-test:p10', 'alt:p10'],
          'c11f1': ['alt-test:c11f1', 'alt:p11'], 'c10f2': ['alt-test:c10f2', 'alt:p10'],
          'c9f2': ['alt-test:c9f2', 'alt:p9', 'alt:p10'], 'sisyphus': ['alt-test:sisyphus', 'alt:sisyphus']}
# branches without the x86_64-i586 component
NO_I586 = {'c11f1'}
LOCAL_MIRROR = '/var/ftp'
# rebuilt in the branch anyway: sonames/glibc symbols, python ABI, rpmlib features
ABI_DEP = re.compile(r'\.so[\d.]*\(|\.so[\d.]*$|^rpmlib\(|^python3-ABI|GLIBC_|^ld-linux|^/lib64/ld-linux|^debug\d*\(')
GIRAR = 'https://git.altlinux.org/tasks'
CHECK_TTL = 600


def http_get(url, limit=None):
    request = urllib.request.Request(url, headers={'Range': f'bytes=0-{limit - 1}'} if limit else {})
    with urllib.request.urlopen(request, timeout=120) as reply:
        return reply.read()


def rpm_links(url):
    return listing(url, r'href="([^"/?]+\.rpm)"')


def rpm_header(url):
    """Local file with (at least) the rpm header of URL, cached by file name."""
    path = CHECK_DIR / 'headers' / url.rsplit('/', 1)[1]
    if path.exists():
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    for limit in (2 << 20, 16 << 20, None):
        path.write_bytes(http_get(url, limit))
        if not rpm_query(path, '%{NAME}').returncode:
            return path
    raise RuntimeError(f'bad rpm {url}')


def rpm_query(path, fmt=None, *options):
    command = ['rpm', '-qp', '--nosignature', '--nodigest', *options]
    if fmt:
        command += ['--qf', fmt]
    return subprocess.run(command + [str(path)], capture_output=True, text=True, timeout=60)


def sisyphus_build_task(name, evr):
    """girar task that built NAME-EVR in Sisyphus (RDB), or None; cached a day (bin/cache.py)."""
    try:
        return cache.cached('rdb-build-task', f'{name}-{evr}', lambda: _sisyphus_build_task(name, evr), ttl=cache.DAY)
    except cache.Unavailable:
        return None


def _sisyphus_build_task(name, evr):
    try:
        data = versions([name])[name]
        pkghash = next(v['pkghash'] for v in data['versions']
                       if v['branch'] == 'sisyphus' and f"{v['version']}-{v['release']}" == evr)
        info = rdb('get', f'/site/package_info/{pkghash}', {'branch': 'sisyphus'})
        return info.get('task')
    except Exception:
        return None


def task_srpm(task, name, evr):
    """URL of NAME-EVR.src.rpm among the subtasks of the girar TASK."""
    for sub in build_subtasks(task):
        url = f'{GIRAR}/{task}/build/{sub}/x86_64/srpm/'
        if f'{name}-{evr}.src.rpm' in rpm_links(url):
            return url + f'{name}-{evr}.src.rpm'
    return None


def task_binaries(task, name, evr):
    """Header files of the binary packages of NAME-EVR in the repo of girar TASK (no debuginfo)."""
    result = []
    for arch in ('x86_64', 'noarch'):
        url = f'{GIRAR}/{task}/build/repo/{arch}/RPMS.task/'
        for link in rpm_links(url):
            if re.search(r'-(debuginfo|checkinstall)-', link):
                continue
            path = rpm_header(url + link)
            if rpm_query(path, '%{SOURCERPM}').stdout.strip() == f'{name}-{evr}.src.rpm':
                result.append(path)
    return result


def gear_build_requires(directory, evr, log):
    """BuildRequires of the src.rpm made from the gear tag EVR (macros like %py3_use expanded)."""
    if not directory or not (Path(directory) / '.git').exists():
        return None
    if subprocess.run(['git', '-C', str(directory), 'rev-parse', '-q', '--verify', f'refs/tags/{evr}'],
                      capture_output=True).returncode:
        log.append(f'{Path(directory).name}: no tag {evr} in {directory}')
        return None
    out = CHECK_DIR / 'srpm' / f'{Path(directory).name}-{evr}'
    out.mkdir(parents=True, exist_ok=True)
    srpms = list(out.glob('*.src.rpm'))
    if not srpms:
        result = subprocess.run(['gear', '-t', evr, '--rpmbuild', '--', 'rpmbuild', '-bs', '--nodeps',
                                 '--define', f'_srcrpmdir {out}'], cwd=directory, capture_output=True,
                                text=True, timeout=600)
        srpms = list(out.glob('*.src.rpm'))
        if result.returncode or not srpms:
            log.append(f'gear -t {evr} --rpmbuild failed: ' + (result.stdout + result.stderr).strip()[-500:])
            return None
    return rpm_query(srpms[0], None, '--requires').stdout.splitlines()


def spec_line(dep):
    return dep.replace('%', '%%').strip()


def build_standin(out, name, requires, provides=(), epoch=None, version='1', release='bwcheck'):
    """Noarch rpm NAME with the given requires/provides (payload-less stand-in for apt)."""
    work = CHECK_DIR / 'rpmbuild'
    work.mkdir(parents=True, exist_ok=True)
    spec = work / f'{name}.spec'
    lines = [f'Name: {name}', f'Version: {version}', f'Release: {release}', 'Summary: stand-in', 'License: none',
             'Group: Other', 'BuildArch: noarch', 'AutoReqProv: no']
    if epoch:
        lines.append(f'Epoch: {epoch}')
    lines += [f'Requires: {spec_line(r)}' for r in requires]
    lines += [f'Provides: {spec_line(p)}' for p in provides]
    spec.write_text('\n'.join(lines) + '\n%description\nstand-in\n%files\n')
    result = subprocess.run(['rpmbuild', '-bb', '--define', f'_rpmdir {out}', '--define', '_build_name_fmt %%{NAME}.rpm',
                             '--define', f'_topdir {work}', str(spec)], capture_output=True, text=True, timeout=120)
    if result.returncode:
        raise RuntimeError(f'rpmbuild stand-in {name}: ' + result.stderr[-500:])


def runtime_standin(out, header):
    """Stand-in of a real binary package: same name/EVR/provides, requires without ABI-level ones."""
    query = rpm_query(header, '%{NAME}\t%{EPOCH}\t%{VERSION}\t%{RELEASE}').stdout.split('\t')
    name, epoch, version, release = query
    provides = [p for p in rpm_query(header, None, '--provides').stdout.splitlines()
                if not re.match(rf'{re.escape(name)}( |$)', p)]
    provides += [f for f in rpm_query(header, None, '-l').stdout.splitlines()
                 if re.match(r'/(usr/)?s?bin/[^/]+$', f)]
    # stand-ins carry no disttag: "= 8.6.2-alt1:sisyphus+436538.100.1.1" on a sibling would never match
    requires = [re.sub(r'(-[^\s:-]+):\S+$', r'\1', r) for r in rpm_query(header, None, '--requires').stdout.splitlines()
                if not ABI_DEP.search(r.split()[0]) and r.split()[0] != name]
    build_standin(out, name, requires, provides, None if epoch == '(none)' else epoch, version, release)
    return name


class Container:
    """docker container with the BRANCH repository from the local mirror, else download.etersoft.ru (any ALT image will do:
    apt works against an empty rpm database, so c10f2 can use alt:p10)."""

    def __init__(self, branch):
        images = subprocess.run(['docker', 'images', '--format', '{{.Repository}}:{{.Tag}}'],
                                capture_output=True, text=True).stdout.split()
        image = next((i for i in IMAGES.get(branch, [f'alt:{branch}']) if i in images), None)
        if not image:
            raise RuntimeError(f'no docker image for {branch} ({settings.stapel_dir()}/bin/build-test-images.sh {branch})')
        path = 'ALTLinux/Sisyphus' if branch == 'sisyphus' else f'ALTLinux/{branch}/branch'
        arches = ('x86_64', 'noarch') if branch in NO_I586 else ('x86_64', 'x86_64-i586', 'noarch')
        # the local mirror /var/ftp/pub/... (p11, c11f1, ... as stapel lib/test-image-lib.sh uses it), else download.etersoft.ru
        local = Path(LOCAL_MIRROR, 'pub', path, 'x86_64').is_dir()
        volume = ['-v', f'{LOCAL_MIRROR}:{LOCAL_MIRROR}:ro'] if local else []
        self.id = subprocess.run(['docker', 'run', '-d', '--rm', *volume, image, 'sleep', '1800'],
                                 capture_output=True, text=True, check=True).stdout.strip()
        if local:
            arches = [arch for arch in arches if Path(LOCAL_MIRROR, 'pub', path, arch).is_dir()]
        base = f'file://{LOCAL_MIRROR}' if local else 'http://download.etersoft.ru/pub'
        where = f'pub/{path}' if local else path
        sources = ''.join(f'rpm {base} {where}/{arch} classic\n' for arch in arches)
        self.source = 'local mirror' if local else 'download.etersoft.ru'
        self.sh('cat > /etc/apt/sources.list', sources)
        # empty rpm database: resolve from the repository alone (like hasher), whatever the image has installed
        self.sh('mkdir -p /tmp/emptyroot && rpm --root /tmp/emptyroot --initdb')
        update = self.apt('update')
        if update.returncode:
            self.close()
            raise RuntimeError(f'apt-get update in {image}: ' + update.stdout[-500:])

    def sh(self, script, stdin=None, binary=False):
        return subprocess.run(['docker', 'exec', '-i', self.id, 'sh', '-c', script], input=stdin,
                              capture_output=True, text=not binary, timeout=600)

    def apt(self, *args, tool='apt-get'):
        quoted = ' '.join("'" + a.replace("'", "'\\''") + "'" for a in args)
        result = self.sh(f'LC_ALL=C {tool} -q -o Dir::Etc::SourceParts=/nonexistent -o RPM::RootDir=/tmp/emptyroot '
                         f'{quoted} 2>&1')
        result.stdout = result.stdout or ''
        return result

    def put(self, directory):
        """Copy local DIRECTORY to /w in the container; returns rpm paths there."""
        data = subprocess.run(['tar', 'c', '-C', str(directory), '.'], capture_output=True, check=True).stdout
        self.sh('mkdir -p /w && tar x -C /w', data, binary=True)
        return [f'/w/{p.name}' for p in sorted(Path(directory).glob('*.rpm'))]

    def version(self, name):
        """Version of NAME (package, else provider of the virtual name) in the repository."""
        candidate = re.search(r'Candidate: (\S+)', self.apt('policy', name, tool='apt-cache').stdout)
        if candidate and candidate[1] != '(none)':
            return name, clean_evr(candidate[1])
        show = self.apt('showpkg', name, tool='apt-cache').stdout
        provides = show.split('Reverse Provides:', 1)
        match = re.search(r'^(\S+) (\S+)', provides[1].strip(), re.M) if len(provides) > 1 else None
        return (match[1], clean_evr(match[2])) if match else (None, None)

    def close(self):
        subprocess.run(['docker', 'kill', self.id], capture_output=True)


def clean_evr(evr):
    """1:1.5.0-alt1:sisyphus+427304.100.1.1@1785235550 -> 1:1.5.0-alt1."""
    return re.sub(r':[^:]*$', '', evr.split('@')[0]) if evr.count(':') >= 2 or '@' in evr else evr


UNMET = re.compile(r'^\s*(?:(\S+): )?\s*(Depends|PreDepends|Conflicts|Obsoletes): (\S+)(?: \(([<>=]+) ([^)]+)\))?(?: but (.+))?$')


def unmet(output):
    """[(package, kind, dep, op, version, reason)] from the apt-get 'unmet dependencies' block."""
    result, package = [], None
    block = output.split('have unmet dependencies:', 1)
    for line in (block[1].splitlines() if len(block) > 1 else []):
        if line.startswith('E:'):
            break
        match = UNMET.match(line)
        if match:
            package = match[1] or package
            result.append((package, match[2], match[3], match[4], match[5], match[6]))
    return result


def batch_contents(task):
    """(builds, deletes) of a Sisyphus task in subtask order: package names built or copied there, removed ones."""
    builds, deletes = [], []
    for item in sorted(task_info(task).get('items', []), key=lambda i: int(i.get('id') or 0)):
        name = item.get('pkgname')
        target = deletes if item.get('type') == 'delete' else builds
        if name and name not in builds and name not in deletes:
            target.append(name)
    return builds, deletes


def batches(directory, gita_rows, committed_tasks, branches=BRANCHES):
    """Our multi-package Sisyphus tasks (board cards sent to Sisyphus), to copy to a branch the same way:
    [{task, tasks, packages, deletes, comment, branches: {BRANCH: [{task, state}]}}]. The tasks this one
    depended on (gita deps) come first: what the batch needs got in the same way (rpm-macros-* and so on)."""
    board, _ = tracked(directory)
    cards = {int(c['task']): c for c in board.get('tasks', [])}
    carried = {}  # package -> our branch tasks carrying it
    for row in gita_rows:
        if row['branch'] in branches:
            for name, _, _ in _subtask_releases(row):
                carried.setdefault(name, []).append(row)
            for item in row.get('items', []):
                if item.get('type') == 'delete' and item.get('pkgname'):
                    carried.setdefault(item['pkgname'], []).append(row)
    result = []
    for task, card in sorted(cards.items(), reverse=True):
        if task not in committed_tasks or len([l for l in card.get('packages', []) if l.split()[0] != 'rebuild']) < 2:
            continue
        builds, deletes = batch_contents(task)
        if len(builds) + len(deletes) < 2:
            continue
        before = [int(t) for t in task_info(task).get('depends') or [] if int(t) in cards]
        packages = []
        for dep in before:
            packages += [n for n in batch_contents(dep)[0] if n not in packages and n not in builds]
        packages += builds
        per_branch = {}
        for branch in branches:
            seen = {}
            for name in packages + deletes:
                for row in carried.get(name, []):
                    if row['branch'] == branch:
                        seen[row['task']] = {'task': row['task'], 'state': row['state']}
            per_branch[branch] = sorted(seen.values(), key=lambda x: -x['task'])
        result.append({'task': task, 'tasks': before + [task], 'packages': packages, 'deletes': deletes,
                       'comment': (card.get('comment') or '').split('\n')[0][:300], 'branches': per_branch})
    return result


def open_sisyphus(gita_rows):
    """{name: [(evr, task)]} of the releases in our open Sisyphus tasks."""
    result = {}
    for row in gita_rows:
        if row['branch'] == 'sisyphus' and row['state'] != 'DONE':
            for name, evr, _ in _subtask_releases(row):
                if evr:
                    result.setdefault(name, []).append((evr, row['task']))
    return result


def with_open_sisyphus(row, sis_open):
    """ROW with 'ours' raised to a newer release in our open Sisyphus task ('sisyphus_task' = that task)."""
    queue = queue_module()
    for evr, task in sis_open.get(row['name'], []):
        if not row['ours'] or evr_cmp(queue, evr, row['ours']) > 0:
            row = {**row, 'ours': evr, 'sisyphus_task': task}
    return row


def plain_row(name, branch):
    """Row for a package not tracked on the branches page: the Sisyphus version is what goes to the branch."""
    versions = rdb_versions(name)
    if not versions.get('sisyphus'):
        return None
    return {'name': name, 'ours': versions['sisyphus'], 'sisyphus': versions['sisyphus'], 'sisyphus_task': None,
            'dir': '', 'group': None, 'branches': {branch: {'version': versions.get(branch)}}}


def valid_release(tag):
    return bool(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._+~]*-alt[A-Za-z0-9._+]+', tag))


def release_row(row, sis_open, restore_tag):
    if row and restore_tag:
        return {**row, 'ours': restore_tag, 'sisyphus_task': None,
                'dir': row.get('dir') or settings.package_dir(row['name'])}
    return row and with_open_sisyphus(row, sis_open)


def check(directory, branch, names, gita_rows, committed_tasks, data=None, log=None, restore_tag=None):
    """_check plus open tasks of other users carrying NAMES in BRANCH: entry['foreign'], result['foreign']."""
    result = _check(directory, branch, names, gita_rows, committed_tasks, data, log, restore_tag)
    others = package_busy.foreign(names, branch)
    packages = {name: {**entry, 'foreign': others.get(name, [])} for name, entry in result['packages'].items()}
    return {**result, 'packages': packages, 'foreign': bool(others)}


def _check(directory, branch, names, gita_rows, committed_tasks, data=None, log=None, restore_tag=None):
    """Unmet build/runtime dependencies of NAMES (sent together) in BRANCH.

    {'packages': {name: {'evr', 'build': [...], 'runtime': [...], 'notes': [...]}}, 'ok': bool,
     'copies': [Sisyphus source packages to copy] or None when some dep has no satisfying Sisyphus version}
    Every unmet item: {'dep', 'need', 'have', 'reason', 'via', 'sisyphus': {'package', 'version', 'source', 'ok'}}
    """
    log = [] if log is None else log
    data = data or {row['name']: row for row in rows(directory, gita_rows, committed_tasks, [branch])}
    queue = queue_module()
    report, todo = {}, []
    sis_open = open_sisyphus(gita_rows)
    for name in names:
        row = data.get(name) or plain_row(name, branch)
        row = release_row(row, sis_open, restore_tag)
        entry = report[name] = {'evr': row and row['ours'], 'build': [], 'runtime': [], 'notes': []}
        if not row or not row['ours']:
            entry['notes'].append('нет данных о версии')
            continue
        have = row['branches'].get(branch, {}).get('version')
        if have and evr_cmp(queue, row['ours'], have) <= 0:
            entry['notes'].append(f'в {branch} уже {have}')
            continue
        todo.append(row)
    key = (branch, tuple((row['name'], row['ours']) for row in todo))
    cached = CACHE.get(('check',) + key)
    if cached and time.time() - cached[0] < CHECK_TTL:
        for name, entry in cached[1]['packages'].items():
            report[name] = entry
        return {**cached[1], 'packages': report}
    out = CHECK_DIR / 'ctx' / f'{branch}-{"-".join(r["name"] for r in todo)[:120]}'
    if out.exists():
        for old in out.glob('*.rpm'):
            old.unlink(missing_ok=True)
    out.mkdir(parents=True, exist_ok=True)
    owner = {}  # stand-in package name -> (checked package, 'build'|'runtime')
    for row in todo:
        name, evr = row['name'], row['ours']
        task = sisyphus_build_task(name, evr) if row['sisyphus'] == evr else None
        task = task or row.get('sisyphus_task')
        requires = gear_build_requires(row.get('dir'), evr, log)
        if requires is None and task:
            url = task_srpm(task, name, evr)
            requires = url and rpm_query(rpm_header(url), None, '--requires').stdout.splitlines()
        if requires is None:
            report[name]['notes'].append(f'BuildRequires не получены (нет тега {evr} и src.rpm в задаче)')
        else:
            requires = [r for r in requires if not r.startswith('rpmlib(')]
            build_standin(out, f'bwcheck-buildreqs-{name}', requires)
            owner[f'bwcheck-buildreqs-{name}'] = (name, 'build')
        headers = task_binaries(task, name, evr) if task else []
        if not headers:
            report[name]['notes'].append('бинарные пакеты версии не найдены (задача Sisyphus?) — runtime не проверен')
        for header in headers:
            owner[runtime_standin(out, header)] = (name, 'runtime')
    pending = []
    if owner:
        container = Container(branch)
        try:
            paths = container.put(out)
            result = container.apt('install', '-s', *paths)
            log.append(result.stdout[-3000:])
            if 'have unmet dependencies' not in result.stdout and result.returncode:
                raise RuntimeError('apt-get install -s: ' + result.stdout[-800:])
            for package, kind, dep, op, version, reason in unmet(result.stdout):
                if package not in owner or ABI_DEP.search(dep):
                    continue
                name, where = owner[package]
                item = {'dep': dep + (f' {op} {version}' if op else ''), 'name': dep, 'need': f'{op} {version}' if op else '',
                        'kind': kind, 'reason': reason or '', 'have': None, 'via': [], 'sisyphus': None}
                if any(i['dep'] == item['dep'] for i in report[name][where]):
                    continue
                item['have'] = container.version(dep)[1]
                if reason and 'not going to be installed' in reason:  # installable, but its own deps are not
                    deeper = container.apt('install', '-s', dep)
                    item['via'] = [d + (f' ({o} {v})' if o else '') + (f': {r}' if r else '')
                                   for _, _, d, o, v, r in unmet(deeper.stdout) if not ABI_DEP.search(d)]
                report[name][where].append(item)
                pending.append(item)
        finally:
            container.close()
    copies = []
    if pending:
        sisyphus_providers(pending, out.with_name(out.name + '-sisyphus'), log)
        for item in pending:
            source = (item['sisyphus'] or {}).get('source')
            if not (item['sisyphus'] or {}).get('ok') or not source:
                copies = None
                break
            if source not in copies and source not in names:
                copies.append(source)
    result = {'branch': branch, 'packages': report, 'ok': not pending, 'copies': copies if pending else []}
    CACHE[('check',) + key] = (time.time(), result)
    return result


def sisyphus_providers(items, out, log):
    """Fill item['sisyphus'] = {'package', 'version', 'source', 'ok'}: who satisfies the dep in Sisyphus."""
    if out.exists():
        for old in out.glob('*.rpm'):
            old.unlink(missing_ok=True)
    out.mkdir(parents=True, exist_ok=True)
    for number, item in enumerate(items):
        build_standin(out, f'bwcheck-dep-{number}', [item['dep']])
    container = Container('sisyphus')
    try:
        paths = container.put(out)
        result = container.apt('install', '-s', *paths)
        failed = {package for package, *_ in unmet(result.stdout)}
        for number, item in enumerate(items):
            package, version = container.version(item['name'])
            source = None
            if package:
                try:
                    source = rdb('get', '/site/find_source_package',
                                 {'branch': 'sisyphus', 'name': package})['source_package']
                except Exception:
                    pass
            item['sisyphus'] = {'package': package, 'version': version, 'source': source,
                                'ok': bool(package) and f'bwcheck-dep-{number}' not in failed}
    finally:
        container.close()


def format_check(result):
    lines = []
    for name, entry in result['packages'].items():
        problems = entry['build'] + entry['runtime']
        lines.append(f"{name} {entry['evr'] or ''}: " + ('no unmet dependencies' if not problems else
                                                         f'{len(problems)} unmet dependencies'))
        for where in ('build', 'runtime'):
            for item in entry[where]:
                have = item['have'] or 'nothing'
                sis = item['sisyphus'] or {}
                text = f"  {where}: {item['dep']} ({item['kind'].lower()}"
                text += f", needs {item['need']}" if item['need'] else ''
                text += f", {result['branch']} has {have})"
                if sis:
                    text += (f"; Sisyphus: {sis['package']} {sis['version']} from {sis['source']}"
                             + ('' if sis['ok'] else ' (NOT enough)')) if sis['package'] else '; Sisyphus: nothing'
                lines.append(text)
                lines += [f'      via {v}' for v in item['via']]
        lines += [f'  note: {n}' for n in entry['notes']]
        lines += [f'  {n}' for n in entry.get('foreign', [])]
    if result['copies']:
        lines.append('copy from Sisyphus: ' + ' '.join(result['copies']))
    elif result['copies'] is None:
        lines.append('some deps have no satisfying version in Sisyphus: copy is not enough')
    return '\n'.join(lines)


# p-branches must not get a newer release than the next one up: p10 <= p11 <= Sisyphus
NEWER_BRANCH = {'p9': 'p10', 'p10': 'p11', 'p11': 'sisyphus'}


CERT_BASE = {'c11f1': 'p11', 'c10f2': 'p10', 'c10f1': 'p10', 'c9f2': 'p9'}

# girar neighbour check between c-branches of one base: c10f1 <= c10f2 (eepm c10f1 #444345 FAILED 2026-12-11)
CERT_NEWER = {'c10f1': 'c10f2'}


def newer_branches(branch):
    """Branches a task of BRANCH may wait for: the newer p-branches up to Sisyphus (a c-branch: the newer
    c-branch of the same base, its p-branch and those above it)."""
    chain, current = [CERT_NEWER[branch]] if branch in CERT_NEWER else [], CERT_BASE.get(branch)
    if current:
        chain.append(current)
    else:
        current = branch
    while current in NEWER_BRANCH:
        current = NEWER_BRANCH[current]
        chain.append(current)
    return chain or ['sisyphus']


def dependency_allowed(task, dep, gita_rows, log=None):
    """May TASK wait for DEP? Only for a task of the same or a newer branch, and never into a cycle (roundcube
    2026-11-26: p11 #442460 waited for p10 #437759 and p10 for p11, so neither ever built)."""
    rows = {int(r['task']): r for r in gita_rows}
    mine, other = rows.get(int(task)), rows.get(int(dep))
    if not mine or not other:
        return True  # unknown (e.g. a committed Sisyphus task): girar answers «not found» itself
    reason = None
    if other['branch'] not in [mine['branch'], *newer_branches(mine['branch'])]:
        reason = f'{other["branch"]} is not newer than {mine["branch"]}'
    else:
        seen, todo = set(), [int(dep)]
        while todo:
            current = todo.pop()
            if current == int(task):
                reason = f'#{dep} already waits for #{task}'
                break
            if current not in seen:
                seen.add(current)
                todo += [int(x) for x in (rows.get(current) or {}).get('depends') or []]
    if reason and log is not None:
        log.append(f'gita deps {task} add {dep}: skipped, {reason}')
    return not reason


def above_newer_branch(name, evr, branch, gita_rows):
    """(refusal, task): a p-branch must not get a release newer than the next branch has (RDB) or gets from
    our open task there; refusal is why sending NAME EVR to BRANCH is refused (None when allowed), task is
    that open task of the next branch when only it carries the release (dependency policy is separate).
    c10f1 is bounded by c10f2 the same way (CERT_NEWER)."""
    newer = CERT_NEWER.get(branch) or NEWER_BRANCH.get(branch)
    if not newer:
        return None, None
    queue = queue_module()
    have = rdb_versions(name).get(newer)
    if have and evr_cmp(queue, evr, have) <= 0:
        return None, None
    gears = gears_head_evr(name, newer)  # RDB refreshes Sisyphus once a day: a release committed today is in /gears
    if gears and evr_cmp(queue, evr, gears) <= 0:
        return None, None
    for r in gita_rows:
        if r['branch'] == newer and r['state'] not in ('DONE', 'DELETED') and any(
                n == name and e and evr_cmp(queue, evr, e) <= 0 for n, e, _ in _subtask_releases(r)):
            return None, r['task']
    return (f'{name} {evr}: в {newer} {have or "нет пакета"} — в {branch} нельзя отправлять версию новее, '
            f'чем в {newer} (сначала {newer})'), None


def needs_branch_dependency(task, gita_rows):
    """Wait for the next stable branch, or for Sisyphus only while it is actually BUILDING.

    girar_tasks._row passes taskoteka's state through unchanged. PENDING/AWAITING are
    not BUILDING; an open TESTED/EPERM task must not block testing in the target branch.
    An absent task (e.g. an old card's source) is not evidence of an ongoing build.
    """
    row = next((r for r in gita_rows if int(r['task']) == int(task)), None)
    return bool(row and (row['branch'] != 'sisyphus' or row['state'] == 'BUILDING'))


def send(directory, branch, names, message, gita_rows, committed_tasks, dry_run=False, extra_copies=(),
         commit=False, into=None, deletes=(), allow_foreign=False, restore_tag=None):
    """One branch task with all NAMES (group order kept); EXTRA_COPIES (Sisyphus source packages the
    branch lacks) go first as `copy` subtasks, DELETES (packages to remove from the branch) last;
    INTO: add to that open branch task instead of a new one (releases it already carries are skipped);
    run test-only, or committed with COMMIT; returns (rc, new_task, log).
    An open task of another user carrying a package in BRANCH stops the send unless ALLOW_FOREIGN."""
    bad = [n for n in list(names) + list(extra_copies) if message and n.lower() in message.lower()]
    if bad:  # the message goes to the repository history; the task already names the packages (docs/rules.md)
        return 1, None, [f"сообщение задачи без имени и версии пакета ({', '.join(bad)}): "
                         "«security fixes» (несколько CVE), «fix CVE-…» (одна), иначе коротко суть"]
    data = {row['name']: row for row in rows(directory, gita_rows, committed_tasks, [branch])}
    log, adds, deps = [], [['copy', name] for name in extra_copies], set()
    sis_open = open_sisyphus(gita_rows)
    target = next((r for r in gita_rows if r['task'] == int(into)), None) if into else None
    if into and (not target or target['branch'] != branch):
        return 1, None, [f'#{into}: не наша открытая задача в {branch}']
    carried = {(n, e) for n, e, _ in _subtask_releases(target)} if target else set()
    if restore_tag:
        if (not target or branch == 'sisyphus' or target['state'] != 'FAILED' or commit or
                extra_copies or deletes or len(names) != 1 or not valid_release(restore_tag) or
                not any(n == names[0] and kind == 'build' for n, _, kind in _subtask_releases(target))):
            return 1, None, ['restore requires one existing build in a failed branch task, test-only']
        if not gitery_tag_id(names[0], restore_tag, fresh=True):
            return 1, None, [f'cannot confirm gitery tag {restore_tag}']
    removed = {i.get('pkgname') for i in (target or {}).get('items', []) if i.get('type') == 'delete'}
    for name in names:
        row = data.get(name) or plain_row(name, branch)
        if not row and sis_open.get(name):  # not in Sisyphus yet: only in our open task
            row = {'name': name, 'ours': None, 'sisyphus': None, 'sisyphus_task': None, 'dir': '', 'group': None,
                   'branches': {branch: {'version': rdb_versions(name).get(branch)}}}
        row = release_row(row, sis_open, restore_tag)
        if not row or not row['ours']:
            return 1, None, [f'{name}: нет данных о версии']
        evr = row['ours']
        have = row['branches'][branch]['version']
        epoch = spec_epoch(row.get('dir') or settings.package_dir(name))  # tags and RDB versions carry no epoch
        if have and evr_cmp(queue_module(), f'{epoch}:{evr}' if epoch else evr, have) <= 0:
            log.append(f'{name}: {branch} already has {have}, skipped')
            continue
        refused, waits = above_newer_branch(name, evr, branch, gita_rows)
        if refused:
            return 1, None, log + [refused]
        if waits and needs_branch_dependency(waits, gita_rows) and not (into and int(waits) == int(into)):
            deps.add(waits)
        if (name, evr) in carried:
            log.append(f'{name}: #{into} already carries {evr}, skipped')
        elif restore_tag or tag_exists(name, evr):
            adds.append(['build', f'{name}.git={evr}'])
        elif row['sisyphus'] == evr:
            adds.append(['copy', name])
        elif row.get('sisyphus_task') and (url := task_srpm(row['sisyphus_task'], name, evr)):
            # sent from src.rpm (no gear tag): the same src.rpm of our Sisyphus task (perl-libnet, perl-HTTP-Body)
            adds.append(['srpm', url])
        else:
            return 1, None, [f'{name}: нет тега {evr} в личном репозитории, src.rpm в задаче Sisyphus '
                             f'и в Sisyphus другая версия ({row["sisyphus"]})']
        if row['sisyphus'] != evr and row.get('sisyphus_task') and \
                needs_branch_dependency(row['sisyphus_task'], gita_rows) and \
                not (into and int(row['sisyphus_task']) == int(into)):
            deps.add(row['sisyphus_task'])
    adds += [['del', name] for name in deletes if name not in removed]
    if not adds:
        return 1, None, log + ['nothing to send']
    built = [a[1].split('.git=')[0] if a[0] != 'srpm' else srpm_name(a[1]) for a in adds
             if a[0] in ('build', 'copy', 'srpm')]
    others = {} if allow_foreign else package_busy.foreign(built, branch)
    if others:
        return 1, None, log + [r for name in built for r in others.get(name, [])] + [
            f'в {branch} уже есть чужая открытая задача с пакетом: спросить на доске (ждать, присоединиться '
            'или отправлять своё); отправить всё равно — --allow-foreign']
    final = 'commit' if commit else 'run'
    if dry_run:
        planned = into or 'NEW'
        return 0, None, log + ([] if into else [f'gita new {branch}']) + \
            [f'gita add {planned} {" ".join(a)}' for a in adds] + \
            [f'gita deps {planned} add {t}' for t in sorted(deps)] + [f'gita {final} {planned} -m {message!r}']
    if into:
        new = int(into)
    else:
        created = run(['gita', 'new', branch], log)
        match = re.search(r'^\s*(\d{5,})\s*$', created.stdout, re.M)
        if created.returncode or not match:
            return created.returncode or 1, None, log
        new = int(match[1])
    for kind, what in adds:
        result = add_srpm(new, what, log) if kind == 'srpm' else run(['gita', 'add', str(new), kind, what], log)
        if result.returncode:
            return result.returncode, new, log
    known = gita_rows + [{'task': new, 'branch': branch, 'depends': []}] if into is None else gita_rows
    for task in sorted(deps):
        if not dependency_allowed(new, task, known, log):
            continue
        result = run(['gita', 'deps', str(new), 'add', str(task)], log)
        # the Sisyphus task got committed meanwhile («task #N not found»): nothing to wait for
        if result.returncode and 'not found' not in result.stdout + result.stderr:
            return result.returncode, new, log
    result = run(['gita', final, str(new), '-m', message], log)
    card(new, message, log)
    return result.returncode, new, log


def srpm_name(url):
    """Package name of a NAME-VERSION-RELEASE.src.rpm file or URL."""
    return re.sub(r'-[^-]+-[^-]+\.src\.rpm$', '', url.rsplit('/', 1)[-1])


def add_srpm(task, url, log):
    """Add the src.rpm at URL (a subtask of another girar task) to TASK: upload it to girar and `task add srpm`,
    as `gita merge` does."""
    import tempfile
    name = url.rsplit('/', 1)[-1]
    with tempfile.TemporaryDirectory(prefix='branch-srpm-', dir=settings.tmp_dir()) as tmp:
        path = Path(tmp) / name
        result = run(['eget', '-q', '-O', str(path), url], log)
        if result.returncode or not path.exists():
            return result
        host = settings.girar_host()
        result = run(['rsync', '-ay', '--partial', '--checksum', '-e', 'ssh', str(path), f'{host}:'], log)
        if result.returncode:
            return result
        return run(['ssh', '-n', host, 'task', 'add', str(task), 'srpm', name], log)


def card(task, message, log):
    """A board card for the branch task (board-card.py --from-task): every task the agents send is on the board,
    "Остальные задачи" keeps only what they have nothing to do with. A later call refreshes its package lines."""
    run([sys.executable, str(Path(__file__).resolve().parent / 'board-card.py'), str(task), '--from-task',
         '--comment', message], log)


def _subtask_releases(row):
    """[(name, evr or None, kind)] of a gita ls row (tags of build subtasks, copies)."""
    result = []
    for item in row.get('items', []):
        # a subtask added (again) and not built yet has no pkgname: its repository dir names it
        name = item.get('pkgname') or Path(item.get('dir') or '').name.removesuffix('.git')
        if not name or item.get('type') == 'delete':
            continue
        if item.get('tag'):
            result.append((name, item['tag'], 'build'))
        elif item.get('type') == 'copy' or item.get('copy_repo'):
            result.append((name, None, 'copy'))
        elif item.get('srpm'):
            result.append((name, item['srpm'].removesuffix('.src.rpm')[len(name) + 1:], 'srpm'))
    return result


def links(gita_rows, fresh=False):
    """[{task, branch, state, packages: [{name, evr, kind, source, newer}]}] for our open branch tasks."""
    queue = queue_module()
    sis_open = open_sisyphus(gita_rows)  # name -> [(evr, task)] in our open Sisyphus tasks
    rows = [row for row in gita_rows if row['branch'] != 'sisyphus' and row['state'] != 'DONE']
    names = sorted({n for row in rows for n, _, _ in _subtask_releases(row)})
    versions = rdb_versions_many(names) if names else {}  # one batch for all tasks
    open_state = {r['task']: r['state'] for r in gita_rows if r['branch'] == 'sisyphus'}  # our Sisyphus tasks

    def one(row):
        subtasks = (task_full(row['task']) or {}).get('subtasks') or {}
        tag_ids = {}  # package -> tag object of its newest subtask (a re-added tag is a later subtask, without pkgname yet)
        for sub_id, sub in sorted(subtasks.items(), key=lambda x: int(x[0])) if isinstance(subtasks, dict) else []:
            name = sub.get('pkgname') or Path(sub.get('dir') or '').name.removesuffix('.git')
            if name and sub.get('tag_id'):
                tag_ids[name] = sub['tag_id']
        packages = []
        for name, evr, kind in _subtask_releases(row):
            sisyphus = versions.get(name, {}).get('sisyphus')
            evr = evr or sisyphus  # a copy carries what Sisyphus has
            source = next((t for e, t in sis_open.get(name, []) if e == evr), None) or \
                (sisyphus_build_task(name, evr) if evr and evr == sisyphus else None)
            candidates = [(e, t) for e, t in sis_open.get(name, []) if evr and evr_cmp(queue, e, evr) > 0]
            if sisyphus and evr and evr_cmp(queue, sisyphus, evr) > 0:
                candidates.append((sisyphus, 'sisyphus'))
            newer = candidates[0] if candidates else None
            for c in candidates[1:]:  # the newest by rpm order
                if evr_cmp(queue, c[0], newer[0]) > 0:
                    newer = c
            newer = {'evr': newer[0], 'task': newer[1]} if newer else None
            if not newer and kind == 'build' and tag_ids.get(name):  # same release, but the tag was made again
                if evr == sisyphus:
                    # Sisyphus already built this release: the branch must carry that very source (girar refuses
                    # another one, "source id check FAILED"), i.e. the /gears tag, whatever the personal tag is now
                    built = gears_tag_id(name, evr)
                    if built and built != tag_ids[name]:
                        newer = {'evr': evr, 'task': 'sisyphus', 'retagged': True, 'copy': True}
                else:
                    current = gitery_tag_id(name, evr, fresh)
                    if current and current != tag_ids[name]:
                        newer = {'evr': evr, 'task': next((t for e, t in sis_open.get(name, []) if e == evr), 'sisyphus'),
                                 'retagged': True}
            packages.append({'name': name, 'evr': evr, 'kind': kind, 'source': source, 'newer': newer,
                             'sisyphus': sisyphus,  # what Sisyphus has now
                             'source_state': open_state.get(source) if isinstance(source, int) else None})
        return {'task': row['task'], 'branch': row['branch'], 'state': row['state'], 'packages': packages,
                'stale': [p['name'] for p in packages if p['newer']]}

    # tasks one by one wait on the network (task info, RDB build task, git ls-remote over ssh per package): in parallel
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        return list(pool.map(one, rows))



CHAIN_STATES = ('TESTED', 'EPERM')  # tested in the branch: now it may wait for its Sisyphus task


def neighbour_failure(task):
    """TASK failed only because the branch got a release Sisyphus has not committed yet (girar's neighbour
    version check, p11/c11f1 against Sisyphus): waiting for the Sisyphus task fixes it (liburiparser #439353,
    #439354, 2026-10-31)."""
    try:
        log = subprocess.run(['gita', 'log', str(task)], capture_output=True, text=True, timeout=120).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    failed = [line for line in log.splitlines() if 'FAILED' in line]
    return bool(failed) and all('neighbour version check FAILED' in line or f'#{task} for' in line for line in failed)


def chain(records, gita_rows, done=None, dry_run=False):
    """Commit order Sisyphus -> branch for our tested branch tasks (LINKS records): a branch task whose
    packages come from our open Sisyphus task gets `gita deps` on it and `gita run`, so it goes POSTPONED
    and builds again by itself once Sisyphus is committed. `deps add` resets the task to NEW, which is why
    a branch task is sent without it first: its own test result is seen before Sisyphus is committed.
    DONE: {task: [linked Sisyphus tasks]} already chained (taskoteka lags behind girar). -> [(task, sources, rc, log)]"""
    rows = {int(r['task']): r for r in gita_rows}
    done = done if done is not None else {}
    result = []
    for record in records:
        row = rows.get(int(record['task']))
        if not row or row['branch'] == 'sisyphus' or row['state'] not in CHAIN_STATES + ('FAILED',):
            continue
        sources = {p['source'] for p in record['packages'] if isinstance(p.get('source'), int)}
        sources = {t for t in sources if t in rows and rows[t]['branch'] == 'sisyphus' and rows[t]['state'] != 'DONE'}
        linked = {int(t) for t in row.get('depends') or []} | set(done.get(str(row['task']), []))
        missing = sorted(sources - linked)
        if not missing or (row['state'] == 'FAILED' and not neighbour_failure(row['task'])):
            continue
        log = []
        commands = [['gita', 'deps', str(row['task']), 'add', str(t)] for t in missing
                    if dependency_allowed(row["task"], t, gita_rows, log)]
        commands.append(['gita', 'run', str(row['task'])] + (['-m', row['message']] if row.get('message') else []))
        rc = 0
        for command in commands:
            if dry_run:
                log.append(' '.join(command))
                continue
            rc = run(command, log).returncode
            if rc:
                break
        if not dry_run and not rc:
            done[str(row['task'])] = sorted(set(done.get(str(row['task']), [])) | set(missing))
            card(row['task'], 'Ждёт задачу Сизифа ' + ', '.join(f'#{t}' for t in missing)
                 + ': соберётся сама после её коммита (branch-watch.py chain)', log)
        result.append((row['task'], missing, rc, log))
    return result


def free_subtask(task, name, log):
    """A free subtask number right after NAME's current subtask (or after the last one)."""
    try:
        data = taskoteka('tasks', task_id=int(task))  # fresh: called immediately after an attempted add
        subtasks = (data or {}).get('subtasks') or {}
        numbers = sorted(int(number) for number in subtasks)
        own = sorted(int(number) for number, sub in subtasks.items()
                     if (sub.get('pkgname') or (sub.get('dir') or '').rstrip('/').rsplit('/', 1)[-1].removesuffix('.git')) == name)
    except Exception as error:
        log.append(f'taskoteka #{task}: {error}')
        return None
    if not numbers:
        return None
    start = own[0] if own else numbers[-1]
    following = [n for n in numbers if n > start]
    end = following[0] if following else start + 20
    return (start + end) // 2 if end - start > 1 else None


def resync(task, gita_rows, dry_run=False):
    """Bring the stale packages of branch TASK up to the newer Sisyphus-side release; (rc, log)."""
    # a re-made tag must be seen at once: ask gitery, not the few-minute cache
    record = next((r for r in links(gita_rows, fresh=True) if r['task'] == int(task)), None)
    if not record:
        return 1, [f'#{task}: not an open branch task of ours']
    log, deps = [], set()
    for package in record['packages']:
        newer = package['newer']
        if not newer:
            continue
        name, evr = package['name'], newer['evr']
        refused, waits = above_newer_branch(name, evr, record['branch'], gita_rows)
        if refused:
            log.append(refused + ' - skipped')
            continue
        if waits and int(waits) != int(task) and needs_branch_dependency(waits, gita_rows):
            deps.add(waits)
        what = ['copy', name] if newer.get('copy') else \
            ['build', f'{name}.git={evr}'] if tag_exists(name, evr) else ['copy', name]
        if what[0] == 'copy' and newer['task'] != 'sisyphus':
            log.append(f'{name}: {evr} is only in our Sisyphus task #{newer["task"]} without a tag in gitery - skipped')
            continue
        if newer['task'] != 'sisyphus' and needs_branch_dependency(newer['task'], gita_rows):
            deps.add(newer['task'])
        log.append(f"{name}: {package['evr']} -> {evr}{' (the source Sisyphus built, from /gears)' if newer.get('copy') else ' (tag made again)' if newer.get('retagged') else ''} "
                   f"({'Sisyphus' if newer['task'] == 'sisyphus' else '#' + str(newer['task'])})")
        if not dry_run:
            result = run(['gita', 'add', str(task), *what], log)
            if result.returncode and 'no room left' in result.stdout + result.stderr:
                # girar finds no free number before the next dependent subtask: place the
                # replacement right after the package's current subtask
                number = free_subtask(task, name, log)
                if number:
                    result = run(['gita', 'add', str(task), str(number), *what], log)
            if result.returncode:
                return result.returncode, log
    if not deps and not any(p['newer'] for p in record['packages']):
        return 0, log + ['nothing stale']
    for dep in sorted(deps):
        if not dependency_allowed(task, dep, gita_rows, log):
            continue
        if dry_run:
            log.append(f'gita deps {task} add {dep}')
        else:
            result = run(['gita', 'deps', str(task), 'add', str(dep)], log)
            if result.returncode and 'not found' not in result.stdout + result.stderr:
                return 1, log
    if dry_run:
        return 0, log + [f'gita run {task}']
    result = run(['gita', 'run', str(task)], log)
    card(task, 'Обновлено из Сизифа (branch-watch.py resync)', log)
    return result.returncode, log


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('args', nargs='*')
    parser.add_argument('-m', '--message', default='')
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--copy', nargs='+', action='extend', default=[], help='send: Sisyphus source packages to copy first (repeatable)')
    parser.add_argument('--commit', action='store_true', help='send: gita commit the new task (default: gita run, test-only)')
    parser.add_argument('--task', type=int, help='send: add to this open branch task instead of gita new; '
                        'chain: only this branch task')
    parser.add_argument('--restore-tag', help='check/send: use this exact personal tag for one package in a failed branch task')
    parser.add_argument('--allow-foreign', action='store_true', help='send: even when another user has an open task with the package in the branch')
    parser.add_argument('--del', dest='deletes', nargs='+', default=[], help='send: packages to delete from the branch')
    args = parser.parse_args()
    words = list(args.args)
    if args.restore_tag is not None and (not valid_release(args.restore_tag) or len(words) != 3 or
            words[0] not in ('check', 'send') or (words[0] == 'send' and not args.task) or
            args.commit or args.copy or args.deletes or args.allow_foreign):
        parser.error('--restore-tag requires check or test-only send --task with one package')
    if words[:1] in (['links'], ['resync'], ['chain']):
        rows_ = task_rows()
        if words[0] == 'chain':
            records = [r for r in links(rows_) if not args.task or int(r['task']) == args.task]
            if args.task and not records:
                print(f'#{args.task}: not an open branch task of ours, nothing to chain')
            failed = 0
            for task, sources, rc, log in chain(records, rows_, dry_run=args.dry_run):
                failed = failed or rc
                print(f"#{task} -> {' '.join('#' + str(t) for t in sources)}" + (f' FAILED rc={rc}' if rc else ''))
                print('\n'.join(log))
            return 1 if failed else 0
        if words[0] == 'links':
            data = links(rows_)
            if args.json:
                print(json.dumps(data, ensure_ascii=False, indent=1))
                return 0
            for r in data:
                print(f"#{r['task']} {r['branch']} {r['state']}" + (f"  STALE: {' '.join(r['stale'])}" if r['stale'] else ''))
                for p in r['packages']:
                    print(f"   {p['name']} {p['evr'] or '?'} ({p['kind']})" + (f" from #{p['source']}" if p['source'] else '')
                          + (f"  -> newer {p['newer']['evr']} in " + ('Sisyphus' if p['newer']['task'] == 'sisyphus'
                                                                     else f"#{p['newer']['task']}") if p['newer'] else ''))
            return 0
        if len(words) < 2:
            parser.error('resync TASK')
        rc, log = resync(int(words[1]), rows_, args.dry_run)
        print('\n'.join(log))
        return rc
    sending = words[:1] == ['send']
    checking = words[:1] == ['check']
    directory = None
    if words and Path(words[-1]).is_dir():
        directory = Path(words.pop())
    directory = directory or settings.require_queue()
    gita_rows = task_rows()
    committed = {r['task'] for r in gita_rows if '[test-only]' not in r['subtasks']}
    board, _ = tracked(directory)
    committed |= {int(c['task']) for c in board.get('tasks', []) if c['task'] not in {r['task'] for r in gita_rows}}
    if sending:
        if len(words) < 3 or not args.message:
            parser.error('send BRANCH PKG ... -m REASON')
        rc, new, log = send(directory, words[1], words[2:], args.message, gita_rows, committed, args.dry_run,
                            args.copy, args.commit, args.task, args.deletes, args.allow_foreign, args.restore_tag)
        print('\n\n'.join(log))
        print(f'task: {new}' if new else '')
        return rc
    if checking:
        if len(words) < 3:
            parser.error('check BRANCH PKG ...')
        result = check(directory, words[1], words[2:], gita_rows, committed, restore_tag=args.restore_tag)
        print(json.dumps(result, indent=2, ensure_ascii=False) if args.json else format_check(result))
        return 0 if result['ok'] else 2
    data = rows(directory, gita_rows, committed)
    if args.json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
        return 0
    for row in data:
        marks = ' SECURITY' if row['security'] else ''
        print(f"{row['name']} ours {row['ours']} sisyphus {row['sisyphus']}{marks}" +
              (f" [group {row['group']['name']}]" if row['group'] else ''))
        for branch, info in row['branches'].items():
            tasks = ', '.join(f"#{t['task']} {t['state']}" for t in info['tasks'])
            print(f"  {branch}: {info['version']} missing {len(info['missing'])}" + (f' tasks {tasks}' if tasks else ''))
    return 0


if __name__ == '__main__':
    sys.exit(main())
