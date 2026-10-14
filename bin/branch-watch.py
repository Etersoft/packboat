#!/usr/bin/python3
"""Tracked packages for stable branches (p11, c11f1, c10f2, c9f2): versions, changelog, branch tasks, send.

Usage: branch-watch.py [UPDATE_QUEUE] [--json]       print the table (or JSON)
       branch-watch.py send BRANCH PKG [PKG ...] -m REASON [UPDATE_QUEUE] [--dry-run] [--copy SRC ...]
       branch-watch.py check BRANCH PKG [PKG ...] [UPDATE_QUEUE] [--json]

Tracked = packages of the review-board cards sent to Sisyphus (committed) plus
UPDATE_QUEUE/branch-watch.json "packages", minus its "excluded". Groups come from
the table in docs/package-groups.md ("Порядок в задаче"): a group is sent as one
task in that order. For every package: our version (newest card or Sisyphus),
Sisyphus/branch versions (RDB), changelog entries the branch lacks (from the
package checkout, else the Sisyphus spec in SPECS_DIR), security marks
(CVE/GHSA/security) and open tasks of the package in the branches (taskoteka).

send: gita new BRANCH; gita add NEW build NAME.git=VERSION-RELEASE for every
package (tag from the personal gitery repo; `copy NAME` when there is no tag and
Sisyphus already has that version); `gita deps NEW add SISTASK` while the
Sisyphus task is not in the repository yet (no need to wait for it);
gita commit NEW -m REASON (branch tasks then wait for approval: EPERM).
--copy SRC: `gita add NEW copy SRC` before the packages (a dependency the branch lacks).

check: unmet build (BuildRequires of the src.rpm of the tag) and runtime (Requires of
the binary packages from the Sisyphus build task) dependencies of the packages sent
together, resolved with `apt-get install -s` in a docker container of the branch
(alt-test:BRANCH); for each unmet dep the Sisyphus package/source that satisfies it.
"""

import argparse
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
from altrepo_sync import rdb, rdb_many  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
# security fixes go to c11f1 as well; c10f2 and c9f2 are still supported (docs/rules.md)
BRANCHES = ['p11', 'c11f1', 'c10f2', 'c9f2']
SECURITY = re.compile(r'CVE-\d{4}-\d+|GHSA-[\w-]+|security', re.I)
CACHE = {}


def queue_module():
    spec = importlib.util.spec_from_file_location('package_update_queue', ROOT / 'scripts/package-update-queue.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def config(key, default=''):
    match = re.search(rf'^{key}:\s*(.+)$', (ROOT / 'config.md').read_text(), re.M)
    return match[1].strip() if match else default


def groups():
    """{package: (group, [packages in task order])} from docs/package-groups.md."""
    result = {}
    for line in (ROOT / 'docs/package-groups.md').read_text().splitlines():
        cells = [c.strip() for c in line.strip().strip('|').split('|')]
        if len(cells) < 2 or '→' not in cells[1]:
            continue
        order = []
        for part in re.sub(r'\([^)]*\)', '', cells[1]).split('→'):
            name = re.match(r'\s*`?([a-z0-9][\w.+-]*)', part)
            if name:
                order.append(name[1])
        for name in order:
            result.setdefault(name, (cells[0], order))
    return result


def _versions_of(data):
    return {v['branch']: f"{v['version']}-{v['release']}" for v in (data or {}).get('versions', [])}


def rdb_versions(name):
    key = ('rdb', name)
    if key in CACHE and time.time() - CACHE[key][0] < 600:
        return CACHE[key][1]
    try:  # retries are in altrepo_sync; None (404) or an error leaves no versions
        versions = _versions_of(rdb('get', '/site/source_package_versions', {'name': name}))
    except Exception:
        versions = {}
    CACHE[key] = (time.time(), versions)
    return versions


def rdb_versions_many(names):
    """{name: {branch: version-release}} for all names, requested concurrently."""
    stale = [n for n in dict.fromkeys(names) if not (('rdb', n) in CACHE and time.time() - CACHE[('rdb', n)][0] < 600)]
    answers = rdb_many('get', stale, args=lambda n: (('/site/source_package_versions', {'name': n}), {}))
    for name, data in answers.items():
        CACHE[('rdb', name)] = (time.time(), {} if isinstance(data, BaseException) else _versions_of(data))
    return {n: CACHE[('rdb', n)][1] for n in names}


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
    cache = Path(config('PACKAGE_ROOT', '/srv/lav/Projects/git-alt')) / 'dirs.cache'
    try:
        for line in cache.read_text().splitlines():
            if line.endswith(f'/{name}/.git'):
                return cache.parent / line[2:-5]
    except OSError:
        pass
    return None


def spec_text(name, directory):
    if directory and directory.is_dir():
        for spec in list(directory.glob('*.spec')) + list(directory.glob('.gear/*.spec')):
            return spec.read_text(errors='replace')
    specs = Path(config('SPECS_DIR', '/srv/lav/Projects/git-distros/beeheave/specs'))
    for spec in specs.glob(f'*/{name}.spec'):
        return spec.read_text(errors='replace')
    return ''


def evr_of(card_line):
    """Version of 'NAME OLD -> NEW' card line."""
    match = re.match(r'\S+ .*?->\s*(\S+)', card_line)
    return match[1] if match else None


def tracked(directory):
    board = json.loads((directory / 'review-board.json').read_text())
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
        ours = entries[0][0] if entries else versions[name].get('sisyphus')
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
    """-1/0/1 for VERSION-RELEASE strings (rpmvercmp of version, then release)."""
    lv, _, lr = left.rpartition('-')
    rv, _, rr = right.rpartition('-')
    return queue.compare_versions(lv, rv) or queue.compare_versions(lr, rr)


def run(command, log, stdin=None):
    result = subprocess.run(command, capture_output=True, text=True, timeout=300, input=stdin)
    log.append('$ ' + ' '.join(command) + '\n' + (result.stdout + result.stderr).strip())
    return result


def tag_exists(name, evr):
    result = subprocess.run(['git', 'ls-remote', f'gitery:/people/{config("GITERY_USER", "lav")}/packages/{name}.git',
                             f'refs/tags/{evr}'], capture_output=True, text=True, timeout=60)
    return bool(result.stdout.strip())


# --- dependency pre-check for a branch task -------------------------------------------------
# Build requirements come from the src.rpm of the exact tag (gear -t TAG --rpmbuild -- rpmbuild -bs),
# runtime requirements from the binary packages of that version (girar task repo of the Sisyphus
# build). Both are turned into small stand-in rpms (build: one package requiring all BuildRequires;
# runtime: same name/EVR/provides as the real package, ABI-level requires dropped because a rebuild
# in the branch regenerates them) and `apt-get install -s` resolves them in the branch repository
# inside a docker container. Packages sent together satisfy each other.

CHECK_DIR = Path.home() / 'tmp/claude/branch-check'
IMAGES = {'p11': ['alt-test:p11', 'alt:p11'], 'p10': ['alt-test:p10', 'alt:p10'],
          'c11f1': ['alt-test:c11f1', 'alt:p11'], 'c10f2': ['alt-test:c10f2', 'alt:p10'],
          'c9f2': ['alt-test:c9f2', 'alt:p9', 'alt:p10'], 'sisyphus': ['alt-test:sisyphus', 'alt:sisyphus']}
# branches absent on download.etersoft.ru: official mirror, without the x86_64-i586 component
OFFICIAL_MIRROR = {'c11f1'}
# rebuilt in the branch anyway: sonames/glibc symbols, python ABI, rpmlib features
ABI_DEP = re.compile(r'\.so[\d.]*\(|\.so[\d.]*$|^rpmlib\(|^python3-ABI|GLIBC_|^ld-linux|^/lib64/ld-linux|^debug\d*\(')
GIRAR = 'https://git.altlinux.org/tasks'
CHECK_TTL = 600


def http_get(url, limit=None):
    request = urllib.request.Request(url, headers={'Range': f'bytes=0-{limit - 1}'} if limit else {})
    with urllib.request.urlopen(request, timeout=120) as reply:
        return reply.read()


def rpm_links(url):
    try:
        page = http_get(url).decode(errors='replace')
    except Exception:
        return []
    return sorted(set(re.findall(r'href="([^"/?]+\.rpm)"', page)))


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
    """girar task that built NAME-EVR in Sisyphus (RDB), or None."""
    try:
        data = rdb('get', '/site/source_package_versions', {'name': name})
        pkghash = next(v['pkghash'] for v in data['versions']
                       if v['branch'] == 'sisyphus' and f"{v['version']}-{v['release']}" == evr)
        info = rdb('get', f'/site/package_info/{pkghash}', {'branch': 'sisyphus'})
        return info.get('task')
    except Exception:
        return None


def task_srpm(task, name, evr):
    """URL of NAME-EVR.src.rpm among the subtasks of the girar TASK."""
    try:
        page = http_get(f'{GIRAR}/{task}/build/').decode(errors='replace')
    except Exception:
        return None
    for sub in sorted(set(re.findall(r'href="(\d+)/"', page)), key=int):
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
    requires = [r for r in rpm_query(header, None, '--requires').stdout.splitlines()
                if not ABI_DEP.search(r.split()[0]) and r.split()[0] != name]
    build_standin(out, name, requires, provides, None if epoch == '(none)' else epoch, version, release)
    return name


class Container:
    """docker container with the BRANCH repository from download.etersoft.ru (any ALT image will do:
    apt works against an empty rpm database, so c10f2 can use alt:p10)."""

    def __init__(self, branch):
        images = subprocess.run(['docker', 'images', '--format', '{{.Repository}}:{{.Tag}}'],
                                capture_output=True, text=True).stdout.split()
        image = next((i for i in IMAGES.get(branch, [f'alt:{branch}']) if i in images), None)
        if not image:
            raise RuntimeError(f'no docker image for {branch} (scripts/build-test-images.sh {branch})')
        self.id = subprocess.run(['docker', 'run', '-d', '--rm', image, 'sleep', '1800'],
                                 capture_output=True, text=True, check=True).stdout.strip()
        path = 'ALTLinux/Sisyphus' if branch == 'sisyphus' else f'ALTLinux/{branch}/branch'
        if branch in OFFICIAL_MIRROR:
            base, arches = 'http://ftp.altlinux.org/pub/distributions', ('x86_64', 'noarch')
        else:
            base, arches = 'http://download.etersoft.ru/pub', ('x86_64', 'x86_64-i586', 'noarch')
        sources = ''.join(f'rpm {base} {path}/{arch} classic\n' for arch in arches)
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


def plain_row(name, branch):
    """Row for a package not tracked on the branches page: the Sisyphus version is what goes to the branch."""
    versions = rdb_versions(name)
    if not versions.get('sisyphus'):
        return None
    return {'name': name, 'ours': versions['sisyphus'], 'sisyphus': versions['sisyphus'], 'sisyphus_task': None,
            'dir': '', 'group': None, 'branches': {branch: {'version': versions.get(branch)}}}


def check(directory, branch, names, gita_rows, committed_tasks, data=None, log=None):
    """Unmet build/runtime dependencies of NAMES (sent together) in BRANCH.

    {'packages': {name: {'evr', 'build': [...], 'runtime': [...], 'notes': [...]}}, 'ok': bool,
     'copies': [Sisyphus source packages to copy] or None when some dep has no satisfying Sisyphus version}
    Every unmet item: {'dep', 'need', 'have', 'reason', 'via', 'sisyphus': {'package', 'version', 'source', 'ok'}}
    """
    log = [] if log is None else log
    data = data or {row['name']: row for row in rows(directory, gita_rows, committed_tasks, [branch])}
    queue = queue_module()
    report, todo = {}, []
    for name in names:
        row = data.get(name) or plain_row(name, branch)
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
            old.unlink()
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
            old.unlink()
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
    if result['copies']:
        lines.append('copy from Sisyphus: ' + ' '.join(result['copies']))
    elif result['copies'] is None:
        lines.append('some deps have no satisfying version in Sisyphus: copy is not enough')
    return '\n'.join(lines)


def send(directory, branch, names, message, gita_rows, committed_tasks, dry_run=False, extra_copies=()):
    """One branch task with all NAMES (group order kept); EXTRA_COPIES (Sisyphus source packages the
    branch lacks) go first as `copy` subtasks; returns (rc, new_task, log)."""
    data = {row['name']: row for row in rows(directory, gita_rows, committed_tasks, [branch])}
    log, adds, deps = [], [['copy', name] for name in extra_copies], set()
    for name in names:
        row = data.get(name) or plain_row(name, branch)
        if not row or not row['ours']:
            return 1, None, [f'{name}: нет данных о версии']
        evr = row['ours']
        have = row['branches'][branch]['version']
        if have and evr_cmp(queue_module(), evr, have) <= 0:
            log.append(f'{name}: {branch} already has {have}, skipped')
            continue
        if tag_exists(name, evr):
            adds.append(['build', f'{name}.git={evr}'])
        elif row['sisyphus'] == evr:
            adds.append(['copy', name])
        else:
            return 1, None, [f'{name}: нет тега {evr} в личном репозитории и в Sisyphus другая версия ({row["sisyphus"]})']
        if row['sisyphus'] != evr and row.get('sisyphus_task'):
            deps.add(row['sisyphus_task'])
    if not adds:
        return 1, None, log + ['nothing to send']
    if dry_run:
        return 0, None, log + [f'gita new {branch}'] + [f'gita add NEW {" ".join(a)}' for a in adds] + \
            [f'gita deps NEW add {t}' for t in sorted(deps)] + [f'gita commit NEW -m {message!r}']
    created = run(['gita', 'new', branch], log)
    match = re.search(r'^\s*(\d{5,})\s*$', created.stdout, re.M)
    if created.returncode or not match:
        return created.returncode or 1, None, log
    new = int(match[1])
    for kind, what in adds:
        result = run(['gita', 'add', str(new), kind, what], log)
        if result.returncode:
            return result.returncode, new, log
    for task in sorted(deps):
        result = run(['gita', 'deps', str(new), 'add', str(task)], log)
        if result.returncode:
            return result.returncode, new, log
    result = run(['gita', 'commit', str(new), '-m', message], log)
    return result.returncode, new, log


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('args', nargs='*')
    parser.add_argument('-m', '--message', default='')
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--copy', nargs='+', default=[], help='send: Sisyphus source packages to copy first')
    args = parser.parse_args()
    words = list(args.args)
    sending = words[:1] == ['send']
    checking = words[:1] == ['check']
    directory = None
    if words and Path(words[-1]).is_dir():
        directory = Path(words.pop())
    directory = directory or sorted((ROOT / 'manifests').glob('updates-*'))[-1]
    gita_rows = task_rows()
    committed = {r['task'] for r in gita_rows if '[test-only]' not in r['subtasks']}
    board, _ = tracked(directory)
    committed |= {int(c['task']) for c in board.get('tasks', []) if c['task'] not in {r['task'] for r in gita_rows}}
    if sending:
        if len(words) < 3 or not args.message:
            parser.error('send BRANCH PKG ... -m REASON')
        rc, new, log = send(directory, words[1], words[2:], args.message, gita_rows, committed, args.dry_run,
                            args.copy)
        print('\n\n'.join(log))
        print(f'task: {new}' if new else '')
        return rc
    if checking:
        if len(words) < 3:
            parser.error('check BRANCH PKG ...')
        result = check(directory, words[1], words[2:], gita_rows, committed)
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
