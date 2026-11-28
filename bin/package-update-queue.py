#!/usr/bin/env python3
"""Snapshot ALT current versions and render a persistent, evidence-based update queue.

Default mode is offline rendering. Run --fetch-current with network permission
first; only missing/invalid current caches are fetched unless --refresh is set.
Classification evidence lives in evidence/*.json; manual-overrides.json is the
place for explicit operator decisions. Execution results survive regeneration.
"""

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
from fnmatch import fnmatchcase
import functools
import json
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))
import netlog  # noqa: E402
from altrepo_sync import rdb, rdb_many  # noqa: E402
import settings  # noqa: E402
import watch_mismatches  # noqa: E402
netlog.enable()  # log external requests (urllib, eget, ssh) with the caller

ROOT = Path(__file__).resolve().parent.parent
PRESERVED = ('build', 'review', 'execution', 'manual_override')
GENERATED_STATUSES = {'needs-upstream-verification', 'ready', 'up-to-date', 'pending', 'current-version-unavailable', 'held', 'needs-disambiguation', 'needs-approval', 'acl-unavailable'}


def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def api_get(route, **params):
    """RDB route as JSON (python3-module-altrepo: retries on 429/5xx, bounded concurrency)."""
    try:
        data = rdb('get', '/' + route, params)
    except Exception as exc:
        raise ValueError(f'{route} {params}: {exc!r}') from exc
    # These endpoints answer 404 when no task/bug matches; other HTTP failures remain fatal.
    if data is None and route == 'task/progress/find_tasks':
        return {'length': 0, 'tasks': []}
    if data is None and route == 'bug/bugzilla_by_package':
        return {'length': 0, 'bugs': []}
    if data is None:
        raise ValueError(f'{route} {params}: 404 not found')
    if not isinstance(data, dict):
        raise ValueError(f'{route} {params}: expected JSON object')
    return data


def acl_access(members, groups, nickname):
    def contains(member, visited):
        if member in (nickname, '@everybody'):
            return True
        if not member.startswith('@') or member in visited:
            return False
        return any(contains(child, visited | {member}) for child in groups.get(member, []))
    return any(contains(member, set()) for member in members)


def config_value(name, default=None):
    """A setting of config.md / config.local.md (bin/settings.py)."""
    return settings.get(name) or default


def maintainer_nickname():
    return settings.nick()


def update_also_for(nickname=None):
    """Maintainers whose packages the maintainer updates as his own (UPDATE_ALSO_FOR)."""
    return [nick for nick in settings.get_list('UPDATE_ALSO_FOR') if nick != nickname]


def refresh_inputs(directory, nickname, specs, selected=None, also_for=None):
    """Fetch one complete RDB snapshot before replacing any queue input."""
    also_for = update_also_for(nickname) if also_for is None else also_for
    try:
        watch_data = api_get('site/watch_by_maintainer', maintainer_nickname=nickname, by_acl='by_nick_or_group')
    except ValueError as error:
        # 404: nothing watched for this nick. Accepted only for a new queue: an existing
        # watch list is never emptied by a missing answer.
        if '404 not found' not in str(error) or (directory / 'watch.tsv').exists():
            raise
        print(f'{nickname}: no packages in watch_by_maintainer (404), the queue starts empty', file=sys.stderr)
        watch_data = {'length': 0, 'packages': []}
    watch_rows = watch_data['packages']
    if watch_data['length'] != len(watch_rows):
        raise ValueError('incomplete watcher response')
    # Packages of UPDATE_ALSO_FOR maintainers join the same queue; the maintainer's own listing wins.
    update_for_path = directory / 'evidence/rdb-update-for.json'
    update_for = dict(read_json(update_for_path, {}).get('packages', {}))
    watched = {row['pkg_name'] for row in watch_rows}
    for name in watched:
        update_for.pop(name, None)
    by_maintainer = {nickname: len(watch_rows)}
    for nick in also_for:
        data = api_get('site/watch_by_maintainer', maintainer_nickname=nick, by_acl='by_nick')
        if data['length'] != len(data['packages']):
            raise ValueError(f'incomplete watcher response for {nick}')
        by_maintainer[nick] = len(data['packages'])
        rows = [row for row in data['packages'] if row.get('pkg_name') not in watched]
        for name in {row.get('pkg_name') for row in rows}:
            update_for[name] = nick
        watched |= {row.get('pkg_name') for row in rows}
        watch_rows = watch_rows + rows
    watch_data = {**watch_data, 'length': len(watch_rows), 'packages': watch_rows,
                  'by_maintainer': by_maintainer}
    lines = []
    for row in watch_rows:
        fields = [row[k] for k in ('pkg_name', 'old_version', 'new_version', 'url')]
        if not all(isinstance(v, str) and v and not any(c in v for c in '\t\r\n') for v in fields):
            raise ValueError('invalid watcher row')
        if not re.fullmatch(r'[A-Za-z0-9_+.-]+', fields[0]):
            raise ValueError('invalid package name')
        lines.append('\t'.join(fields))
    # Rows the watcher does not know (repology etc.) survive refreshes in watch-extra.tsv.
    extra = directory / 'watch-extra.tsv'
    extra_watch = read_watch(extra) if extra.exists() else {}
    lines += ['\t'.join((name, row['watch_current_version'], row['version'], row['url']))
              for name, rows in extra_watch.items() for row in rows]
    names = sorted({row['pkg_name'] for row in watch_rows} | set(extra_watch) |
                   set(override_rows(read_json(directory / 'inventory.json', {}))))
    if selected is not None:
        selected = {selected} if isinstance(selected, str) else set(selected)
        missing = selected - set(names)
        if missing:
            raise ValueError('package not in watch/history: ' + ', '.join(sorted(missing)))
        names = sorted(selected)
    groups_data = api_get('acl/groups', branch='sisyphus')
    groups = {row['group']: row['maintainers'] for row in groups_data['groups']}
    acl = dict(read_json(directory / 'evidence/rdb-acl.json', {}).get('packages', {}))
    for name in names:
        acl.pop(name, None)
    acl_responses = []
    for start in range(0, len(names), 50):
        data = api_get('acl/by_packages', branch='sisyphus', packages_names=','.join(names[start:start + 50]))
        if data['branch'] != 'sisyphus':
            raise ValueError('ACL response has wrong branch')
        acl_responses.append(data)
        for row in data['packages']:
            nick = update_for.get(row['name'])
            if nick and row['members'] and row['members'][0] in also_for:
                nick = update_for[row['name']] = row['members'][0]  # several watchers: the ACL leader
            own_access = acl_access(row['members'], groups, nickname)
            acl[row['name']] = {'members': row['members'], 'maintainer': nickname,
                                'allowed': own_access or bool(nick and acl_access(row['members'], groups, nick)),
                                'checked_at': now()}
            if nick:
                # Updated for NICK as own; without the maintainer's own ACL girar asks NICK to approve.
                acl[row['name']].update(update_for=nick, maintainer_access=own_access)
    states = ['NEW', 'AWAITING', 'PENDING', 'BUILDING', 'COMMITTING', 'TESTED', 'EPERM', 'POSTPONED', 'FAILED']
    def answers(route, **extra):
        found = rdb_many('get', names, args=lambda name: (('/' + route, dict(extra, **{KEYS[route]: name})), {}))
        for name, data in found.items():
            if isinstance(data, BaseException):
                raise ValueError(f'{route} {name}: {data!r}') from data
        return found
    KEYS = {'site/source_package_versions': 'name', 'task/progress/find_tasks': 'input'}
    versions_found = answers('site/source_package_versions')
    tasks_found = answers('task/progress/find_tasks', branch='sisyphus', state=states, by_package='true',
                          tasks_limit=10000)
    results = []
    for name in names:
        current = versions_found[name]
        tasks = tasks_found[name] or {'length': 0, 'tasks': []}  # find_tasks answers 404 when none match
        if not isinstance(current, dict) or not isinstance(current.get('versions'), list) \
                or not isinstance(tasks.get('tasks'), list):
            # one package RDB has nothing for (cowrie: built only in our TESTED task, not in Sisyphus yet)
            # must not stop the refresh of the whole queue (it failed for a day, 2026-11-27..28)
            print(f'{name}: incomplete RDB response, skipped', file=sys.stderr)
            continue
        if tasks['length'] >= 10000:
            raise ValueError(f'{name}: task response may be truncated')
        results.append((name, current, tasks))
    subprocess.run(['git', '-C', str(specs), 'pull', '-q', '--ff-only'], check=True)
    # All responses validated: persist raw evidence and publish the snapshot marker last.
    directory.mkdir(parents=True, exist_ok=True)
    for name, current, tasks in results:
        write_json(directory / 'evidence/current' / f'{name}.json', current)
        write_json(directory / 'evidence/tasks' / f'{name}.json', tasks)
    write_json(directory / 'evidence/rdb-watch.json', watch_data)
    write_json(directory / 'evidence/rdb-acl-groups.json', groups_data)
    write_json(directory / 'evidence/rdb-acl.json', {'responses': acl_responses, 'packages': acl})
    write_json(update_for_path, {'maintainer': nickname, 'also_for': also_for, 'packages': dict(sorted(update_for.items()))})
    temporary = directory / 'watch.tsv.tmp'
    temporary.write_text(''.join(line + '\n' for line in sorted(set(lines))))
    temporary.replace(directory / 'watch.tsv')
    previous = read_json(directory / 'evidence/rdb-snapshot.json', {})
    checked_at = now()
    dates = previous.get('package_checked_at', {name: previous.get('checked_at') for name in previous.get('packages', [])})
    dates.update({name: checked_at for name in names})
    write_json(directory / 'evidence/rdb-snapshot.json', {'checked_at': checked_at, 'maintainer': nickname,
                                                       'branch': 'sisyphus', 'packages': sorted(dates),
                                                       'package_checked_at': dates})


def matching_tasks(data, name, target, current=None):
    """Open Sisyphus tasks building NAME at TARGET or newer; a task with an older version than
    Sisyphus is stale and never blocks the package (the same version may be a new release)."""
    result = []
    for task in data.get('tasks', []):
        if task.get('task_repo') != 'sisyphus' or task.get('task_state') in ('DONE', 'DELETED', 'CANCELLED'):
            continue
        for subtask in task.get('subtasks', []):
            package = (subtask.get('subtask_srpm_name') or subtask.get('subtask_package') or
                       Path(subtask.get('subtask_dir', '')).name.removesuffix('.git'))
            if package != name or subtask.get('subtask_type') == 'delete':
                continue
            evr = subtask.get('subtask_srpm_evr') or subtask.get('subtask_tag_name') or ''
            version = evr.rsplit('-', 1)[0] if '-' in evr else evr
            comparison = compare_versions(version, target) if version and target else None
            if current and version and (compare_versions(version, current) or 0) < 0:
                continue
            if comparison is None or comparison >= 0:
                result.append({'task': task['task_id'], 'state': task['task_state'],
                               'owner': task['task_owner'], 'version_release': evr})
    return result


def refresh_bugs(directory, name):
    data = api_get('bug/bugzilla_by_package', package_name=name, package_type='source',
                   branch='sisyphus', status='open')
    if not isinstance(data.get('bugs'), list) or data['length'] != len(data['bugs']):
        raise ValueError(f'{name}: incomplete bug response')
    result = {'checked_at': now(), 'bugs': [dict(bug, url=f'https://bugzilla.altlinux.org/{bug["id"]}')
                                          for bug in data['bugs']], 'response': data}
    write_json(directory / 'evidence/bugs' / f'{name}.json', result)
    return result


def resolve_perl_release(directory, row):
    """Resolve conflicting distro spellings against the primary CPAN release."""
    name = row['name']
    distribution = name.removeprefix('perl-')
    url = 'https://fastapi.metacpan.org/v1/release/' + quote(distribution, safe='')
    evidence = {'checked_at': now(), 'url': url,
                'candidate_versions': sorted(set(row['candidate_versions']))}
    try:
        result = subprocess.run(['eget', '-O-', url], capture_output=True, text=True,
                                timeout=60, check=True)
        data = json.loads(result.stdout)
        evidence['response'] = data
        version = data.get('version')
        if not (data.get('distribution') == distribution and data.get('status') == 'latest'
                and data.get('maturity') == 'released' and data.get('authorized') is True
                and isinstance(version, str) and version in row['candidate_versions']
                and data.get('name') == distribution + '-' + version):
            raise ValueError('Primary stable release does not exactly match a raw watcher version')
        evidence['verified_version'] = version
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        evidence['error'] = str(exc)
    write_json(directory / 'evidence/metacpan' / f'{name}.json', evidence)
    return evidence


def primary_perl_version(row):
    evidence = row.get('metacpan') or {}
    version = evidence.get('verified_version')
    return version if (version in row['candidate_versions'] and
                       evidence.get('candidate_versions') == sorted(set(row['candidate_versions']))) else None


def read_json(path, default=None):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')
    temporary.replace(path)


def read_watch(path):
    packages = defaultdict(list)
    for number, line in enumerate(path.read_text().splitlines(), 1):
        fields = line.split('\t')
        if len(fields) != 4 or any(not value for value in fields):
            raise ValueError(f'{path}:{number}: expected four nonempty TSV columns')
        name, old, version, url = fields
        if not re.fullmatch(r'[A-Za-z0-9_+.-]+', name):
            raise ValueError(f'unsafe package name: {name}')
        candidate = {'watch_current_version': old, 'version': version, 'url': url}
        if candidate not in packages[name]:
            packages[name].append(candidate)
    return dict(sorted(packages.items()))


def fetch_current(directory, names, refresh=False):
    cache = directory / 'evidence/current'
    cache.mkdir(parents=True, exist_ok=True)
    previous = read_json(cache / '_fetch.json', {})
    results = previous.get('packages', {})

    todo = []
    for name in names:
        path = cache / f'{name}.json'
        data = read_json(path)
        if not refresh and isinstance(data, dict) and isinstance(data.get('versions'), list):
            results[name] = {'status': 'cached', 'path': str(path.relative_to(directory)),
                             'fetched_at': results.get(name, {}).get('fetched_at')}
        else:
            todo.append(name)
    url = 'https://rdb.altlinux.org/api/site/source_package_versions?name='
    # RDB drops/limits bursts: rdb_many retries 429/5xx/timeouts with backoff, bounded by ALTREPO_CONCURRENCY
    answers = rdb_many('get', todo, args=lambda name: (('/site/source_package_versions', {'name': name}), {}))
    for number, name in enumerate(names, 1):
        if name in answers:
            data = answers[name]
            if isinstance(data, BaseException) or data is None or not isinstance(data.get('versions'), list):
                error = (repr(data) if isinstance(data, BaseException) else
                         'not found (404)' if data is None else 'missing versions array')
                results[name] = {'status': 'error', 'url': url + name, 'checked_at': now(), 'error': error}
            else:
                path = cache / f'{name}.json'
                write_json(path, data)
                results[name] = {'status': 'ok', 'url': url + name, 'fetched_at': now(),
                                 'path': str(path.relative_to(directory))}
        if number % 20 == 0 or number == len(names):
            write_json(cache / '_fetch.json', {'updated_at': now(), 'packages': results})
            print(f'Current versions: {number}/{len(names)}; '
                  f'errors={sum(x["status"] == "error" for x in results.values())}', flush=True)
    return all(results[name]['status'] != 'error' for name in names)


def override_rows(data):
    if isinstance(data, list):
        return {row['name']: row for row in data if isinstance(row, dict) and 'name' in row}
    if isinstance(data, dict):
        if 'packages' in data:
            return override_rows(data['packages'])
        # A bare map is accepted for manual overrides.
        return {name: row for name, row in data.items() if isinstance(row, dict)}
    return {}


def current_version(directory, name):
    path = directory / 'evidence/current' / f'{name}.json'
    data = read_json(path, {})
    versions = [v for v in data.get('versions', []) if v.get('branch') == 'sisyphus']
    if len(versions) != 1:
        return None, None, ('No Sisyphus version in API cache' if not versions else
                            'Multiple Sisyphus versions in API cache')
    version = versions[0]
    return f'{version["version"]}-{version["release"]}', version['version'], None


def spec_evidence(specs, name):
    directory = specs / name[0] / name
    files = sorted(directory.glob('*.spec'))
    if not files:
        return None, '', None
    preferred = directory / f'{name}.spec'
    path = preferred if preferred in files else files[0]
    text = path.read_text(errors='replace')
    if re.search(r'^# Source\d*-(?:git|svn):', text, re.M):
        scheme = 'upstream-vcs-comment (gear history still requires inspection)'
    elif re.search(r'^# Source\d*-script:', text, re.M):
        scheme = 'source-script (gear rules/hook not in spec mirror)'
    elif re.search(r'^# Source\d*-url:', text, re.M):
        scheme = 'source-url (gear rules/history not in spec mirror)'
    elif re.search(r'^Source\d*:\s*(?:https?|ftp)://', text, re.M):
        scheme = 'direct-url (gear rules/history not in spec mirror)'
    else:
        scheme = 'needs-gear-inspection (watch/git cannot be inferred from spec alone)'
    return str(path), text, scheme


def initial_category(name, spec):
    if name.startswith('python3-module-'):
        native = bool(re.search(r'(?i)cython|\.so\b|%python3_dynload|%cmake|meson|gcc|g\+\+|pkgconfig\(', spec))
        return ('python', 'python-native-api' if native else 'python-simple',
                'individual' if native else 'group', 'medium' if native else 'low',
                'Python extension/dependency review required' if native else
                'Python spec; pure-module grouping provisional until source/dependency inspection')
    if name.startswith('perl-'):
        native = bool(re.search(r'\.so\b|\.xs\b|%perl_vendor_archlib|%_libdir|gcc|pkgconfig\(', spec))
        return ('perl', 'perl-xs' if native else 'perl-pure',
                'individual' if native else 'group', 'medium' if native else 'low',
                'Perl XS/native review required' if native else 'Perl pure-module grouping provisional')
    if name.startswith('pear-'):
        return 'php', 'php', 'group', 'medium', 'PEAR module; validate maintained PHP compatibility'
    if name.startswith('node-'):
        return 'node', 'node', 'individual', 'medium', 'Node package; dependency/vendor scheme needs inspection'
    if name.startswith('dotnet-'):
        return 'dotnet', 'vendor-runtime', 'individual', 'high', 'Runtime/SDK requires a coordinated source bootstrap'
    if name.startswith('lib') or re.search(r'%post\s+-p\s+/sbin/ldconfig|%_libdir/[^\n]*\.so', spec):
        return 'native', 'native-abi', 'individual', 'high', 'Native library/ABI and reverse dependencies require individual review'
    return 'native', 'native-cli', 'individual', 'medium', 'Application classification provisional; inspect sources and dependencies'


def rpmvercmp(a, b):
    """ALT rpm's rpmvercmp in Python (checked against the rpmvercmp binary on 3000 version pairs): -1/0/1; '~' sorts before anything, '^' after the base."""
    if a == b:
        return 0
    i = j = 0
    while i < len(a) or j < len(b):
        while i < len(a) and not a[i].isalnum() and a[i] not in '~^':
            i += 1
        while j < len(b) and not b[j].isalnum() and b[j] not in '~^':
            j += 1
        if (i < len(a) and a[i] == '~') or (j < len(b) and b[j] == '~'):
            if not (i < len(a) and a[i] == '~'):
                return 1
            if not (j < len(b) and b[j] == '~'):
                return -1
            i += 1; j += 1
            continue
        if (i < len(a) and a[i] == '^') or (j < len(b) and b[j] == '^'):
            if i >= len(a):
                return -1
            if j >= len(b):
                return 1
            if a[i] != '^':
                return 1
            if b[j] != '^':
                return -1
            i += 1; j += 1
            continue
        if not (i < len(a) and j < len(b)):
            break
        if a[i].isdigit():
            m1 = re.match(r'\d*', a[i:]).group(); m2 = re.match(r'\d*', b[j:]).group()
            if not m2:  # ALT rpm: an alphabetic segment is newer than a numeric one (upstream rpm: the opposite)
                return -1
            isnum = True
        else:
            m1 = re.match(r'[^\W\d_]*', a[i:]).group() if a[i].isalpha() else ''
            m2 = re.match(r'[^\W\d_]*', b[j:]).group() if b[j].isalpha() else ''
            if not m2:
                return 1
            isnum = False
        i += len(m1); j += len(m2)
        if isnum:
            m1, m2 = m1.lstrip('0'), m2.lstrip('0')
            if len(m1) != len(m2):
                return 1 if len(m1) > len(m2) else -1
        if m1 != m2:
            return 1 if m1 > m2 else -1
    if i >= len(a) and j >= len(b):
        return 0
    return -1 if i >= len(a) else 1


@functools.lru_cache(maxsize=65536)
def compare_versions(left, right):
    """-1/0/1 like `rpmvercmp LEFT RIGHT`, without a process per call (branch-watch compares thousands)."""
    if left is None or right is None:
        return None
    return rpmvercmp(str(left), str(right))


PERL_DOTTED = re.compile(r'\d+(?:\.\d{1,3}){2,}')


def perl_dotted(version):
    """CPAN decimal 1.3701 -> 1.370.100, the dotted form watch (Fedora) gives perl versions."""
    match = re.fullmatch(r'(\d+)\.(\d+)', version)
    if not match:
        return version
    fraction = match[2] + '0' * (-len(match[2]) % 3)
    return '.'.join([match[1]] + [str(int(fraction[i:i + 3])) for i in range(0, len(fraction), 3)])


def comparable(target, current, ecosystem=None):
    """Bring a watch candidate and the Sisyphus version to one numbering scheme.

    rpmvercmp alone calls perl 1.3701 newer than 1.410.0 (= CPAN 1.41) and a date 20200207
    newer than 0.20201003, so such packages showed up as up to date."""
    if ecosystem == 'perl':
        head, _, tail = target.partition('.')
        if f"{head}.{tail.replace('.', '')}" == current:  # watch splits 2.005003 as 2.0050.03
            target = current
        elif PERL_DOTTED.fullmatch(target) or PERL_DOTTED.fullmatch(current):
            # 1.600.0 and 1.60 are the same perl version: trailing zero parts do not count
            target, current = (re.sub(r'(?:\.0+)+$', '', perl_dotted(v)) for v in (target, current))
    date = r'(?:19|20)\d{6}'
    if re.fullmatch(r'0\.' + date, target) and re.fullmatch(date, current):
        target = target[2:]
    elif re.fullmatch(r'0\.' + date, current) and re.fullmatch(date, target):
        current = current[2:]
    return target, current


def cpan_version(name):
    """The version string of the latest CPAN release of perl-NAME, None when unknown."""
    import cache
    distribution = name.removeprefix('perl-')

    def fetch():
        result = subprocess.run(['eget', '-q', '-O-', 'https://fastapi.metacpan.org/v1/release/' +
                                 quote(distribution, safe='')], capture_output=True, text=True, timeout=60, check=True)
        return json.loads(result.stdout)
    try:
        data = cache.cached('metacpan', distribution, fetch)
    except (cache.Unavailable, ValueError):
        return None
    version = data.get('version') if data.get('distribution') == distribution else None
    return version.removeprefix('v') if isinstance(version, str) else None


def rpm_downgrade(target, current, ecosystem=None, name=None):
    """The Version: the update gets when rpm/apt would order it below Sisyphus (rpmevrcmp, same epoch).

    Upstream is newer (compare_target) but its version sorts lower for rpm, e.g. perl 1.41 after
    1.3701: the update needs Epoch raised by one, else rpm and apt never install it. A perl version
    in dotted form (1.410.0) does not say how CPAN writes it (1.41 or 1.410), so the CPAN release
    decides; without it nothing is claimed."""
    if (compare_target(target, current, ecosystem) or 0) <= 0:
        return None
    version = comparable(target, current)[0]
    if ecosystem == 'perl' and PERL_DOTTED.fullmatch(target):
        version = cpan_version(name) if name else None
        if not version or compare_target(target, version, 'perl') != 0:
            return None
    try:
        result = subprocess.run(['rpmevrcmp', f'0:{version}', f'0:{current}'], capture_output=True,
                                text=True, check=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return version if int(result.stdout.strip()) < 0 else None


def compare_target(target, current, ecosystem=None):
    """compare_versions(target, current) across the numbering schemes of comparable(); None when one of them
    is unknown (a package RDB had nothing for: the row says so instead of stopping the queue)."""
    if not target or not current:
        return None
    return compare_versions(*comparable(target, current, ecosystem))


def select_target(row):
    primary = primary_perl_version(row) if row['ecosystem'] == 'perl' else None
    if primary:
        return primary, 'verified-upstream', None
    verified = row.get('verified_upstream_version')
    constraint = row.get('version_constraint')
    versions = row['candidate_versions']
    # Historical verification does not pin a package forever when watch advances.
    if verified and (constraint or not any(
            compare_versions(candidate, verified) == 1 and not re.search(
                r'(?i)(?:~|(?:^|[.+_-])(?:git|svn|hg|snapshot|dev|alpha|beta|pre|rc)[.0-9_-]*|(?:a|b|rc)\d+$)', candidate)
            for candidate in versions)):
        if constraint and not fnmatchcase(verified, constraint):
            return None, None, f'Verified version does not match version constraint {constraint}'
        return verified, 'verified-upstream', None
    if constraint:
        versions = [version for version in versions if fnmatchcase(version, constraint)]
        if not versions:
            return None, None, f'No watch candidate matches version constraint {constraint}'
    # Prefer a release-shaped watch hint over a distro development snapshot.
    # Keep raw hints unchanged; never normalize CPAN numbers or invent a tag.
    stable = [version for version in versions if not re.search(
        r'(?i)(?:~|(?:^|[.+_-])(?:git|svn|hg|snapshot|dev|alpha|beta|pre|rc)[.0-9_-]*|(?:a|b|rc)\d+$)', version)]
    if not stable:
        return None, None, 'Watch only supplies prerelease/development snapshots'
    versions = stable
    if len(versions) == 1:
        return versions[0], 'watcher', None
    # Distribution-normalized Perl numbers (4.02 vs 4.20.0, etc.) do not
    # preserve CPAN ordering. Keep all hints until an operator selects one.
    if row['ecosystem'] == 'perl':
        return None, None, 'Conflicting Perl watch versions require disambiguation'
    selected = versions[0]
    for version in versions[1:]:
        comparison = compare_versions(version, selected)
        if comparison is None:
            return None, None, 'Cannot reliably compare conflicting watch versions'
        if comparison > 0:
            selected = version
    return selected, 'watcher', None


def worked_version(state, previous):
    """Version the recorded work was done for: the built/executed EVR wins over a
    target that may have advanced after the work was recorded."""
    for record in (state.get('execution'), state.get('build')):
        version = (record or {}).get('version') if isinstance(record, dict) else None
        if isinstance(version, str) and version:
            return re.sub(r'-alt[^-]*$', '', version)
    return previous.get('target_version')


def render(directory, watch, specs):
    old = override_rows(read_json(directory / 'inventory.json', {}))
    present = set(watch)
    watch = dict(watch)
    # Keep completed and claimed work when watcher stops listing the package.
    for name, previous in old.items():
        if name not in watch:
            watch[name] = previous.get('watch_candidates', [])
    old_index = read_json(directory / 'index.json', {})
    classification = {}
    execution_evidence = {}
    for path in sorted((directory / 'evidence').glob('*.json')):
        if path.name not in ('python-node-perl-php.json', 'native-services.json'):
            # Preserve only execution facts from historical task manifests.
            data = read_json(path, {})
            if isinstance(data, dict) and data.get('task'):
                for name, value in override_rows(data).items():
                    execution_evidence[name] = (path, data['task'], value)
            continue
        for name, values in override_rows(read_json(path, {})).items():
            classification.setdefault(name, {}).update(values)
            classification[name].setdefault('evidence', []).append(str(path.relative_to(directory)))
    manual = override_rows(read_json(directory / 'manual-overrides.json', {}))
    manual_changed = False
    task_text = (directory / 'evidence/girar.txt').read_text() if (directory / 'evidence/girar.txt').exists() else ''
    packages = []
    mismatches = watch_mismatches.load()
    for name, candidates in watch.items():
        # Candidates recorded as false (another project, a distro's own numbering) never become a target.
        candidates, dropped = watch_mismatches.split(name, candidates, mismatches)
        current, version, error = current_version(directory, name)
        path, spec, scheme = spec_evidence(specs, name)
        ecosystem, category, policy, risk, reason = initial_category(name, spec)
        row = {'name': name, 'current_sisyphus': current, 'current_version': version,
               'candidate_versions': list(dict.fromkeys(c['version'] for c in candidates)),
               'watch_candidates': candidates, 'verified_upstream_version': None, 'target_version': None, 'target_source': None, 'target_urls': [],
               'ecosystem': ecosystem, 'category': category, 'batch_policy': policy,
               'risk': risk, 'reason': reason, 'source_scheme': scheme,
               'spec_path': path, 'existing_task': None, 'status': 'needs-upstream-verification',
               'build': None, 'review': None,
               'evidence': [f'evidence/current/{name}.json'] if current else []}
        if error:
            row['current_error'] = error
        # Only explicit evidence can turn an upstream hint into a verified version.
        for key, value in classification.get(name, {}).items():
            if key not in ('name', 'current_sisyphus', 'current_version', 'candidate_versions', 'watch_candidates'):
                if key == 'evidence':
                    row[key].extend(value)
                else:
                    row[key] = value
        row['metacpan'] = read_json(directory / 'evidence/metacpan' / f'{name}.json', {})
        primary = primary_perl_version(row) if ecosystem == 'perl' else None
        if primary:
            row['verified_upstream_version'] = primary
            row['evidence'].append(f'evidence/metacpan/{name}.json')
        target, source, target_error = select_target(row)
        row['target_version'] = target
        row['target_source'] = source
        row['target_urls'] = list(dict.fromkeys(c['url'] for c in candidates if c['version'] == target))
        if target_error:
            row['status'] = 'held' if row.get('version_constraint') or 'prerelease/development' in target_error else 'needs-disambiguation'
            row['target_error'] = target_error
        if target is not None and version is not None:
            comparison = compare_target(target, version, row.get('ecosystem'))
            if comparison is not None:
                row['status'] = 'ready' if comparison > 0 else 'up-to-date'
            else:
                row['status'] = 'needs-disambiguation'
                row['target_error'] = 'Target/current RPM version comparison unavailable'
        if row['category'] in ('watch-mismatch', 'prerelease'):
            row['status'] = 'held'
        if dropped:
            row['mismatches'] = [{**record, 'candidate_url': candidate['url']} for candidate, record in dropped]
            if not candidates and target is None:
                row['status'] = 'held'
                row['target_error'] = row['reason'] = '; '.join(
                    f"ложный кандидат {candidate['version']} ({candidate['url']}): {record.get('reason', '')} (watch-mismatches)"
                    for candidate, record in dropped)
        if error:
            row['status'] = 'current-version-unavailable'
        for key in PRESERVED:
            if key in old.get(name, {}):
                row[key] = old[name][key]
        task_lines = [line for line in (task_text.splitlines() if not (directory / 'evidence/rdb-snapshot.json').exists() else [])
                      if re.search(r'(?<![A-Za-z0-9_+.-])' + re.escape(name) + r'(?:\.git)?(?==|\s|$)', line)]
        row['related_tasks'] = [line for line in task_lines
                                if not re.match(r'^\d+\s+\S+\s+#\d+\s+sisyphus\b', line)]
        task_lines = [line for line in task_lines
                      if re.match(r'^\d+\s+\S+\s+#\d+\s+sisyphus\b', line)]
        if task_lines:
            row['existing_task'] = '\n'.join(task_lines)
            row['original_category'] = row['category']
            row['category'] = 'pending'
            row['batch_policy'] = 'individual'
            row['reason'] = 'Existing girar task; reuse or wait before another update'
            row['status'] = 'pending'
            row['evidence'].append('evidence/girar.txt')
        if name in execution_evidence and row['build'] is None:
            evidence_path, task, done = execution_evidence[name]
            row['build'] = {key: done[key] for key in ('version', 'path', 'base', 'head', 'build_log') if key in done}
            row['build']['task'] = task
            row['review'] = done.get('review')
            row['evidence'].append(str(evidence_path.relative_to(directory)))
        # Generated status is recalculated as evidence improves. Explicit work
        # state (building/tested/failed/etc.) survives a stale task snapshot.
        # «done» with neither a job nor a task is only an earlier version comparison
        # (queue-sync-tasks: Sisyphus already has it): compare again
        carried = old.get(name, {})
        if carried.get('status') not in GENERATED_STATUSES | {None} and not (
                carried['status'] == 'done' and not carried.get('execution') and not carried.get('existing_task')):
            row['status'] = carried['status']
        # the watcher's target before overrides: finished work pins its own target_version there
        fresh = {key: row[key] for key in ('target_version', 'target_source', 'target_urls')}
        if row.get('manual_override'):
            row.update(row['manual_override'])
        row.update(manual.get(name, {}))
        previous = old.get(name, {})
        state = {**previous, **manual.get(name, {})}
        if state.get('status') == 'tested' and state.get('existing_task') and previous.get('target_version') \
                and row['target_version'] and row['target_version'] != previous['target_version']:
            # A girar task waits for commit: keep its version until the task is DONE
            # (queue-sync-tasks.py then marks it done and the next refresh takes the newer one).
            row['newer_upstream'] = row['target_version']
            for key in ('target_version', 'target_source', 'target_urls'):
                if key in previous:
                    row[key] = previous[key]
        elif state.get('status') == 'in-progress':
            # A running job owns the version it claimed, even if watcher advances.
            for key in ('target_version', 'target_source', 'target_urls'):
                if key in previous:
                    row[key] = previous[key]
            row['target_version'] = (state.get('execution') or {}).get('target_version', row['target_version'])
        elif (state.get('status') in ('done', 'built', 'blocked', 'failed') and
              worked_version(state, previous) and fresh['target_version'] and
              worked_version(state, previous) != fresh['target_version']):
            row.update(fresh)  # a newer upstream version: a new cycle, not the finished work's target
            history = list(previous.get('history', []))
            history.append({key: state.get(key) for key in
                            ('target_version', 'status', 'execution', 'build', 'review', 'existing_task')})
            row['history'] = history
            for key in ('execution', 'build', 'review', 'existing_task'):
                row[key] = None
            order = compare_target(row['target_version'], version, row.get('ecosystem'))
            row['status'] = ('current-version-unavailable' if order is None else
                             'ready' if order == 1 else 'up-to-date')
            patch = manual.setdefault(name, {})
            for key in ('status', 'execution', 'build', 'review', 'existing_task', 'target_version', 'reason'):
                patch.pop(key, None)
            patch['history'] = history
            manual_changed = True
        elif previous.get('history') and 'history' not in row:
            row['history'] = previous['history']
        if row['category'] == 'pending':
            row['original_category'] = old.get(name, {}).get('original_category', category)
        row['watch_present'] = name in present
        reconcile_live(directory, row)
        if row['batch_policy'] not in ('group', 'individual'):
            raise ValueError(f'{name}: invalid batch_policy')
        packages.append(row)
    if manual_changed:
        write_json(directory / 'manual-overrides.json', manual)
    timestamp = now()
    inventory = {'schema_version': 1, 'generated_at': timestamp,
                 'watch_snapshot': 'watch.tsv', 'specs_dir': str(specs),
                 'counts': {'packages': len(packages), 'watch_rows': sum(map(len, watch.values())),
                            'current_known': sum(p['current_sisyphus'] is not None for p in packages),
                            'upstream_verified': sum(p['verified_upstream_version'] is not None for p in packages)},
                 'packages': packages}
    write_json(directory / 'inventory.json', inventory)
    categories = defaultdict(list)
    for package in packages:
        categories[package['category']].append(package)
    category_index = []
    for category, rows in sorted(categories.items()):
        if not re.fullmatch('[a-z0-9-]+', category):
            raise ValueError(f'unsafe category: {category}')
        filename = f'categories/{category}.json'
        write_json(directory / filename, {'schema_version': 1, 'generated_at': timestamp,
                                         'category': category, 'count': len(rows), 'packages': rows})
        category_index.append({'category': category, 'count': len(rows), 'manifest': filename,
                               'batch_policy_counts': dict(Counter(r['batch_policy'] for r in rows))})
    active_files = {item['manifest'] for item in category_index}
    for previous_category in old_index.get('categories', []):
        filename = previous_category.get('manifest', '')
        if re.fullmatch(r'categories/[a-z0-9-]+\.json', filename) and filename not in active_files:
            (directory / filename).unlink(missing_ok=True)
    write_json(directory / 'index.json', {'schema_version': 1, 'generated_at': timestamp,
                                        'inventory': 'inventory.json', **inventory['counts'],
                                        'categories': category_index,
                                        'status_counts': dict(Counter(p['status'] for p in packages))})
    print(f'Rendered {len(packages)} packages in {len(categories)} categories; '
          f'{inventory["counts"]["current_known"]} current versions; '
          f'{inventory["counts"]["upstream_verified"]} verified upstream releases')


def reconcile_live(directory, row):
    """Fresh repository/ACL/task facts take precedence over stale overrides."""
    snapshot = read_json(directory / 'evidence/rdb-snapshot.json')
    if not snapshot:
        return
    name = row['name']
    bugs = read_json(directory / 'evidence/bugs' / f'{name}.json', {})
    row['bugs'] = bugs.get('bugs')
    row['bugs_checked_at'] = bugs.get('checked_at')
    row['rdb_checked_at'] = snapshot.get('package_checked_at', {}).get(name, snapshot['checked_at'])
    current, version, error = current_version(directory, name)
    row['current_sisyphus'], row['current_version'] = current, version
    acl = read_json(directory / 'evidence/rdb-acl.json', {}).get('packages', {}).get(name)
    row['acl'] = acl or {'allowed': None, 'members': [], 'maintainer': snapshot['maintainer']}
    # Maintainer (UPDATE_ALSO_FOR) this package is updated for as own; None for the maintainer's own packages.
    row['update_for'] = read_json(directory / 'evidence/rdb-update-for.json', {}).get('packages', {}).get(name)
    tasks = matching_tasks(read_json(directory / 'evidence/tasks' / f'{name}.json', {}),
                           name, row.get('target_version'), version)
    row['rdb_tasks'] = tasks
    target = row.get('target_version')
    comparison = compare_target(target, version, row.get('ecosystem')) if target and version else None
    if row.get('status') == 'ignored':  # user: never check this package again
        return
    user_held = row.get('user_hold') or (row['status'] == 'held' and
                re.search(r'user|explicit', row.get('reason', ''), re.I))
    if user_held:
        row['user_hold'] = True
        row['status'] = 'held'
        if acl and not acl['allowed']:
            row['status'], row['reason'] = 'needs-approval', 'User hold retained; maintainer lacks ACL'
        return
    if error:
        row['status'], row['reason'] = 'current-version-unavailable', error
    elif row['status'] == 'tested' and row.get('existing_task'):
        # our girar task is not DONE yet: queue-sync-tasks.py decides (a release-only build such as
        # 6.0.2-alt1 -> 6.0.2-alt2 has the same version as Sisyphus before it is committed)
        pass
    elif comparison is not None and comparison <= 0:
        row['status'] = 'done' if row.get('execution') else 'up-to-date'
        row['reason'] = ('Target version is already present in Sisyphus according to RDB' if comparison == 0 else
                         f'Sisyphus {version} is newer than the watch candidate {target} according to RDB')
    elif row['status'] in ('tested', 'done') and row.get('existing_task'):
        pass  # queue-sync-tasks.py follows our girar task (DONE = done before RDB publishes it)
    elif tasks:
        row['status'] = 'pending'
        row['existing_task'] = ','.join(str(task['task']) for task in tasks)
        row['reason'] = 'Matching Sisyphus task already exists according to RDB'
    elif row['status'] == 'pending' and comparison is not None and comparison > 0 and not row.get('execution'):
        row['status'] = 'ready'
        row['category'] = row.get('original_category', row['category'])
        row['existing_task'] = None
        reconcile_live(directory, row)
    elif row['status'] == 'ready':
        if not row.get('watch_present', True):
            row['status'], row['reason'] = 'held', 'Watcher no longer lists an update for this package'
        elif not acl or not acl['allowed']:
            row['status'] = 'acl-unavailable' if not acl else 'needs-approval'
            row['reason'] = ('No ACL record in RDB' if not acl else
                             f'Maintainer {snapshot["maintainer"]} is not in package ACL or its groups')
        elif not row.get('maintainer_note') and not own_package(row, acl, snapshot['maintainer'], row.get('update_for')):
            row['status'] = 'held'
            row['reason'] = (f'Foreign package: ACL leader {(acl.get("members") or ["?"])[0]}, recent releases by others '
                             f'(access only through a group). Mark maintainer_note in overrides to update.')
    row['rpm_downgrade'] = rpm_downgrade(target, version, row.get('ecosystem'), name) if target and version else None
    if row['rpm_downgrade'] and 'Epoch' not in (row.get('reason') or ''):
        row['reason'] = (f"{row.get('reason') or ''} rpm/apt order {row['rpm_downgrade']} below Sisyphus {version}: "
                         f"raise Epoch by one").strip()
    # Mentees' packages (UPDATE_ALSO_FOR) are never taken automatically: only after the user pressed
    # «Обновить» on the board's «Подопечные» page (manual override mentee_requested).
    if row.get('update_for'):
        wait = 'Пакет подопечного'
        if row['status'] == 'ready' and not row.get('mentee_requested'):
            row['status'] = 'held'
            row['reason'] = f'{wait} {row["update_for"]}: ждёт «Обновить»'
        elif row['status'] == 'held' and row.get('mentee_requested') and (row.get('reason') or '').startswith(wait):
            row['status'], row['reason'] = 'ready', f'Обновление запрошено на странице «Подопечные» ({row["update_for"]})'


def own_package(row, acl, nickname, update_for=None):
    """The maintainer (MAINTAINER nick) maintains a package when he is first in its ACL, or when the ACL starts with a group
    and one of the last three %changelog entries is his (group-maintained packages he releases).
    A package updated for an UPDATE_ALSO_FOR maintainer counts the same way for that nickname."""
    nicknames = {nickname, update_for} - {None}
    members = acl.get('members') or []
    if members and members[0] in nicknames:
        return True
    if not members:
        return True  # members unknown: keep the ACL decision
    if not members[0].startswith('@'):
        return False
    try:
        text = Path(row.get('spec_path') or '').read_text(errors='replace')
    except OSError:
        return True  # no spec to judge by: keep the ACL decision
    entries = re.findall(r'^\* .*?<([^>@]+)@', text.split('%changelog', 1)[-1], re.M)[:3]
    return bool(nicknames & set(entries))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path)
    parser.add_argument('--fetch-current', action='store_true', help='fetch actual versions, then render')
    parser.add_argument('--fetch-only', action='store_true')
    parser.add_argument('--refresh', action='store_true', help='refresh already cached current versions')
    args = parser.parse_args()
    specs = config_value('SPECS_DIR')
    if not specs:
        parser.error('SPECS_DIR missing from config.md/config.local.md')
    specs = Path(specs).expanduser()
    if args.fetch_current and args.refresh and not args.fetch_only:
        # Full refresh: watcher (maintainer + UPDATE_ALSO_FOR), ACL, versions and tasks from RDB.
        refresh_inputs(args.directory, maintainer_nickname(), specs)
        watch = read_watch(args.directory / 'watch.tsv')
    else:
        watch = read_watch(args.directory / 'watch.tsv')
        if args.fetch_current or args.fetch_only:
            success = fetch_current(args.directory, watch, args.refresh)
            if args.fetch_only:
                raise SystemExit(0 if success else 1)
    render(args.directory, watch, specs)


if __name__ == '__main__':
    main()
