#!/usr/bin/env python3
"""Local review board for girar tasks prepared by the update agents.

  review-board.py [--port N] [--host 127.0.0.1 [--host builder ...]] UPDATE_QUEUE_DIR

The default port is per user, 30000 + uid % 30000 (uid 502 -> 30502), so boards of
several users on one host do not collide; REVIEW_BOARD_PORT or --port override it.

"Требуется решение" (under "В работе"): open questions from review-board.json "decisions"
(bin/board-decision.py add ...); an answer (option button and/or comment) is stored in the
item and logged as event "decision" in review-events.jsonl.

UPDATE_QUEUE_DIR/review-board.json (maintained by the agent):
  {"tasks": [{"task": 436405, "packages": ["treeline 3.1.6 -> 3.2.1"], "dirs": ["/path/to/pkg"],
              "level": "new|version|spec|rework", "comment": "...", "history": ["treeline"]}]}

Built and reviewed packages not yet in girar (e.g. waiting for signing) go to
  "pending": [{"packages": ["aws-lc 1.71.0 -> 5.11.0"], "level": ..., "comment": ...,
               "waiting": "rpmbs -G", "history": ["aws-lc"]}]
and are shown in a separate section; their "Переделать" is a package rework. Works waiting for the
signing passphrase (ledger events waiting-gpg and such pending entries, bin/gpg_cache.py) make one line on
the main page while the passphrase is not cached: «Подпись не закеширована — ждут N работ: ...; выполни
`! rpmbs -G`» (/api/watch "gpg"); no question per work.
A rework request shows on the card as "requested" until the agent sets
"rework": {"status": "working"|"done", "at": <request time>, "text": ..., "note": ...} in review-board.json.
Buttons append events to UPDATE_QUEUE_DIR/review-events.jsonl (the agent watches it):
  Commit   -> runs `gita commit TASK` right away, logs the result;
  checkboxes + "Commit одной задачей" -> gita new BRANCH; gita add NEW build repo.git=tag ... (all
             gear subtasks of the selected TESTED tasks); gita commit NEW [-m comment];
             the group task is listed under "sent to Sisyphus" instead of its members; once it is
             DONE the member test-only tasks are removed (gita rm, event group-cleanup) by a command job of the
             dispatcher (event external-action, bin/board_external_actions.py: no model, as the other automatic
             girar writes of the board: the chain gita deps of branch tasks, the removal of test rebuild tasks);
  Rework   -> logs the user's text for the agent.
Each card shows the docker test of its packages from UPDATE_QUEUE_DIR/evidence/docker-tests/NAME.json
(STAPEL_DIR/bin/package-docker-test.sh, packboat-stapel): kind, clean/upgrade result and date; no file = "нет docker-теста".
"Diff коммита" shows `git show TAG` of the tagged spec commit (tag from the task subtasks); a new file is
shown whole, highlighted by its type (highlight.js; own grammars for RPM spec and .gear/rules).
Second list: own girar tasks (taskoteka via girar_tasks.py, as `taskoteka`) not on the review list,
with run / commit / remove buttons.
Sign-in: REVIEW_BOARD_AUTH none (default: no sign-in, so it listens on localhost only and refuses other
addresses) or kerberos (the older REVIEW_BOARD_KERBEROS: yes means the same).
Kerberos (SPNEGO, `Authorization: Negotiate`) when REVIEW_BOARD_AUTH: kerberos (config.local.md):
sign-ins accepted through gssproxy (no keytab of its own), allowed users REVIEW_BOARD_PRINCIPALS
(empty = any authenticated); the user is recorded in review-events.jsonl.
"""
import argparse
import hashlib
import pwd
import urllib.parse
import base64
import functools
import gzip
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import urllib.request
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cache  # noqa: E402
import poll_backoff  # noqa: E402
import host_env  # noqa: E402
import netlog  # noqa: E402
from jsonstore import locked  # noqa: E402
from girar_tasks import FINAL, RUNNING, USER, build_subtasks, full_tasks, listing, task_info, task_rows  # noqa: E402
from altrepo_sync import dump, rdb, taskoteka  # noqa: E402
import upstream_prs  # noqa: E402
import settings  # noqa: E402
# packboat-stapel: only its data in STATE_DIR (screenshots, test stands, the journal of test findings, the index of
# the package tests, docker test results), never its code (bin/stapel_data.py)
import stapel_data  # noqa: E402
import bug_replies  # noqa: E402
import bug_deps  # noqa: E402
import bugrefs  # noqa: E402
import board_ledger  # noqa: E402
import girar_queue  # noqa: E402
# the automatic girar writes (chain gita deps, removal of test rebuild and group member tasks) are command jobs of
# the dispatcher, without a model; the buttons stay here, synchronous (owner decision 2026-11-28)
import board_external_actions as EXTERNAL  # noqa: E402
import girar_quota  # noqa: E402
from disk_space import tmp_status  # noqa: E402
import gpg_cache  # noqa: E402
import package_busy  # noqa: E402
import board_deferred  # noqa: E402
import watch_mismatches  # noqa: E402
netlog.enable()  # log external requests (urllib, eget, ssh) with the caller

CACHE_SECONDS = 20
GIRAR = 'https://git.altlinux.org/tasks/'
# Build histories live per package, not per update queue: STATE_DIR/history.
HISTORY = settings.history_dir()
DONE_SHOWN, DONE_DAYS = 30, 3  # the queue lists done packages of the last days only, at most this many
# upstream fixes of the cards that need nothing more: a PR exists or the fix is not needed upstream
UPSTREAM_DONE = ('sent', 'merged', 'closed', 'declined', 'not-sent', 'not-needed', 'archived',
                 'already-fixed-upstream')
# Task states in which each action of the second list makes sense.
ALLOWED = {'run': {'NEW', 'FAILED', 'TESTED', 'EPERM', 'POSTPONED'},
           'commit': {'TESTED', 'EPERM'},
           'rm': {'NEW', 'FAILED', 'TESTED', 'EPERM', 'POSTPONED'},
           # running or queued: the page shows cancel instead of remove for these
           'cancel': {'AWAITING', 'PENDING', 'BUILDING', 'FAILING', 'POSTPONED'}}


# package checkouts PACKAGE_ROOT/CATEGORY/NAME: the running builds are attributed to NAME
PACKAGE_ROOT = f"{settings.path('PACKAGE_ROOT')}/" if settings.path('PACKAGE_ROOT') else None
# build tools -> stage shown on the page; the most specific running stage wins
STAGES = [('rpmgs', 'загрузка исходников'), ('rpmrb', 'обновление версии'), ('gear', 'подготовка srpm'),
          ('rpmbb', 'тестовая сборка'), ('rpmbsh', 'сборка'), ('hsh-rebuild', 'сборка в hasher'),
          ('loginhsh', 'проверка установки'), ('review-task.sh', 'проверки спека'),
          ('package-docker-test.sh', 'docker-тест'), ('gui-smoke-test.sh', 'GUI-тест'),
          ('service-container-test.sh', 'сервисный тест'),
          ('rpmbs', 'подпись и отправка в girar'), ('gpush', 'отправка в gitery')]
TOOLS = {tool: rank for rank, (tool, _) in enumerate(STAGES)}
HZ = os.sysconf('SC_CLK_TCK')


def local_work():
    """Packages being worked on right now, from the running build processes of this user."""
    uid, procs = os.getuid(), {}
    boot = time.time() - float(Path('/proc/uptime').read_text().split()[0])
    for pid in filter(str.isdigit, os.listdir('/proc')):
        try:
            if os.stat(f'/proc/{pid}').st_uid != uid:
                continue
            argv = Path(f'/proc/{pid}/cmdline').read_bytes().split(b'\0')
            stat = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
            procs[int(pid)] = {'argv': [a.decode(errors='replace') for a in argv if a], 'ppid': int(stat[1]),
                               'start': boot + int(stat[19]) / HZ, 'cwd': os.readlink(f'/proc/{pid}/cwd')}
        except (OSError, IndexError, ValueError):
            continue
    work = {}
    for pid, proc in procs.items():
        argv = proc['argv']
        tool = next((Path(a).name for a in argv[:3] if Path(a).name in TOOLS), None)
        if not tool:
            continue
        # package: the checkout this process (or its nearest ancestor) runs in
        package, cur = None, pid
        while cur in procs and not package:
            cwd = procs[cur]['cwd']
            if PACKAGE_ROOT and cwd.startswith(PACKAGE_ROOT):
                package = Path(cwd).relative_to(PACKAGE_ROOT).parts[1:2]
                package = package[0] if package else None
            cur = procs[cur]['ppid']
        if not package:
            rpm = next((a for a in argv if a.endswith('.rpm')), '')
            package = re.sub(r'-[^-]+-[^-]+\.[^.]+\.rpm$', '', Path(rpm).name) if rpm else None
        if not package:
            continue
        slot = next((m[1] for a in argv for m in [re.search(r'(hasher-[\w.-]+?)(?:/|$)', a)] if m), '')
        item = work.setdefault(package, {'package': package, 'rank': -1, 'start': proc['start'], 'log': None})
        item['start'] = min(item['start'], proc['start'])
        if TOOLS[tool] > item['rank']:
            item.update(rank=TOOLS[tool], stage=dict(STAGES)[tool])
        if slot and not item.get('slot'):
            item['slot'] = slot
        try:
            out = os.readlink(f'/proc/{pid}/fd/1')
            if out.startswith('/') and not out.startswith(('/dev/', '/proc/')) and os.path.isfile(out) \
                    and not item['log']:
                item['log'] = out
        except OSError:
            pass
    rows = []
    for item in work.values():
        if item['log']:
            try:
                with open(item['log'], 'rb') as f:
                    f.seek(max(0, os.path.getsize(item['log']) - 200000))
                    tail = f.read().decode(errors='replace')
                steps = re.findall(r'Executing\((%\w+)\)', tail)
                lines = [l.strip() for l in tail.splitlines() if l.strip()]
                item['rpm_stage'] = steps[-1] if steps else ''
                item['last'] = lines[-1][-160:] if lines else ''
            except OSError:
                pass
        item['minutes'] = int((time.time() - item.pop('start')) / 60)
        item.pop('rank')
        rows.append(item)
    return sorted(rows, key=lambda r: -r['minutes'])


def load_module(name, filename):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(filename))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


RDEPS = load_module('package_rdeps', 'package-rdeps.py')
EVENTS = load_module('board_events', 'board-events.py')
PACKAGE_QUEUE = load_module('package_queue', 'package-queue.py')
# python3-module-repology-client; without it only what distro_sources.py recorded is shown
REPOLOGY = importlib.import_module('repology') if importlib.util.find_spec('repology_client') else None
SYNC = load_module('queue_sync_tasks', 'queue-sync-tasks.py')
BRANCH = load_module('branch_watch', 'branch-watch.py')
BUGS = load_module('package_bugs', 'package-bugs.py')
REFRESH = load_module('queue_refresh', 'queue-refresh.py')
SYNC_EVERY = 600  # seconds between syncing review tasks into the queue manifest


def distro_url(distro, name):
    """Web page of the packaging of source package NAME in DISTRO (spec, PKGBUILD, debian/), '' when unknown."""
    if not name:
        return ''
    q = urllib.parse.quote(name, safe='')
    return {'fedora': f'https://src.fedoraproject.org/rpms/{q}/blob/rawhide/f/{q}.spec',
            'aur': f'https://aur.archlinux.org/cgit/aur.git/tree/PKGBUILD?h={q}',
            'arch': f'https://gitlab.archlinux.org/archlinux/packaging/packages/{q}/-/blob/main/PKGBUILD',
            'rosa': f'https://abf.io/import/{q}',
            'ubuntu': f'https://launchpad.net/ubuntu/+source/{q}',
            'debian': f'https://sources.debian.org/src/{q}/unstable/debian/'}.get(distro, '')


OPEN_BUG_STATES = ('NEW', 'ASSIGNED', 'REOPENED', 'UNCONFIRMED')
MAINTAINER_NICK = settings.nick()  # MAINTAINER of config.local.md, else %packager of ~/.rpmmacros
UPDATE_ALSO_FOR = settings.update_also_for()  # maintainers whose packages are updated too
ROOT = Path(__file__).resolve().parent.parent
OWN_REPOS = {ROOT, settings.agents_dir(), settings.stapel_dir()}  # never package checkouts


eget_text = cache.eget


def docker_test_description(name):
    """What the docker test of NAME checks: its description file (service/gui/smoke), else the generic checks."""
    return stapel_data.test_description(name)


REPO_PREFETCH = {'names': set(), 'running': False}


def repo_versions_quick(names):
    """{name: {branch: version-release}} from the RDB cache only (bin/cache.py 'rdb-versions', even stale);
    missing or stale names are fetched by one background thread, so a board refresh never waits for RDB."""
    from altrepo_sync import versions
    result, missing = {}, set()
    for name in names:
        has, data, fresh, failing = cache.status('rdb-versions', name)
        if has and data:
            result[name] = {v.get('branch', '').lower(): f"{v['version']}-{v['release']}" for v in data.get('versions', [])}
        if not fresh and not failing:
            missing.add(name)
    if missing:
        with PREFETCH_LOCK:
            REPO_PREFETCH['names'] |= missing
            start = not REPO_PREFETCH['running']
            REPO_PREFETCH['running'] = True
        if start:
            def fetch():
                while True:
                    with PREFETCH_LOCK:
                        batch, REPO_PREFETCH['names'] = REPO_PREFETCH['names'], set()
                        if not batch:
                            REPO_PREFETCH['running'] = False
                            return
                    try:
                        versions(sorted(batch))
                    except Exception:  # noqa: BLE001 - the next refresh asks again
                        pass
            threading.Thread(target=fetch, daemon=True).start()
    return result


RELEASE_SPECS = {}  # (package dir, name, tag) -> (tag ref stamp, spec text): Board.release_security_ids


@functools.lru_cache(maxsize=4096)
def _evr_cmp(left, right):
    try:
        out = subprocess.run(['rpmevrcmp', left, right], capture_output=True, text=True, timeout=10).stdout
        return int(out.strip())
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def repo_ahead(pairs, branch):
    """[{package, version, have, branch}] for (NAME, VERSION-RELEASE) whose BRANCH (sisyphus, p11...) already has
    the same or a newer release: the work is late or not needed (cached RDB, epochs not compared)."""
    branch = (branch or 'sisyphus').lower()
    known = repo_versions_quick([name for name, _ in pairs])
    ahead = []
    for name, evr in pairs:
        have = known.get(name, {}).get(branch)
        order = _evr_cmp(have, evr) if have and evr else None
        if order is not None and order >= 0:
            ahead.append({'package': name, 'version': evr, 'have': have, 'branch': branch})
    return ahead


def card_releases(item):
    """(NAME, NEW) of a card's "NAME OLD -> NEW [(branch)]" lines, or of a card-less task's "NAME.git=TAG"."""
    pairs = []
    for line in item.get('packages', []):
        match = re.match(r'(\S+)(?: \S+)? -> (\S+)', line) or re.fullmatch(r'(\S+?)(?:\.git)?=(\S+)', line)
        if match and re.match(r'\d', match[2]):
            pairs.append((match[1], match[2]))
    return pairs


def checkout_release(name):
    """VERSION-RELEASE of the local checkout's spec (plain Version:/Release: only), None otherwise."""
    directory = settings.package_dir(name)
    spec = directory and next(iter(directory.glob('*.spec')), None)
    if not spec:
        return None
    text = spec.read_text(errors='replace')
    version = re.search(r'^Version:\s*(\S+)', text, re.M)
    release = re.search(r'^Release:\s*(\S+)', text, re.M)
    if not version or not release or '%' in version[1] + release[1]:
        return None
    return f'{version[1]}-{release[1]}'


GIRAR_BUSY = ('AWAITING', 'PENDING', 'BUILDING', 'COMMITTING')  # NEW is not building: it waits for a run


def in_work_reason(item, busy=(), asked=()):
    """Why a card is not ready for review ('' = it is): its girar task is building right now, or a running job
    reworks its packages. These tasks also get summary cards in the review list. A card with an open question to the user always stays on review (the questions are
    answered there), and a requested rework nobody has taken stays too (the user, 2026-10-28)."""
    if int(item['task']) in asked:
        return ''
    rework = item.get('rework') or {}
    if rework.get('status') in ('requested', 'working') and set(card_packages(item)) & set(busy):
        return 'переделка'
    state = (item.get('live') or {}).get('state') or ''
    return state if state in GIRAR_BUSY else ''


def include_open_tasks(review, rows, committed, in_work, hidden, member_of):
    """Keep normal review actions exclusive to checked cards, but show every live task."""
    cards = {int(t['task']): t for t in review}
    sent = {int(t['task']): t for t in committed}
    for row in rows:
        task = row['task']
        if task in cards or row['state'] in FINAL:
            continue
        if task in hidden:
            reason = 'Отложена'
        elif task in member_of:
            reason = f'В составе групповой задачи #{member_of[task]}'
        elif in_work.get(task):
            reason = 'На переделке' if in_work[task] == 'переделка' else 'В работе'
        elif task in sent:
            reason = 'Отправлена на коммит'
        else:
            reason = 'Без карточки проверки'
        packages = [item['pkgname'] for item in row.get('items', []) if item.get('pkgname')]
        if not packages:
            packages = sent.get(task, {}).get('packages') or re.findall(r'(\S+?)(?:\.git)?=\S+', row.get('subtasks', ''))
        cards[task] = {'task': task, 'live': row, 'packages': packages,
                       'summary_only': reason, 'commit_blockers': [reason]}
    return [cards[n] for n in sorted(cards, reverse=True)]


def card_packages(item):
    """Source package names of a card: first word of each "NAME OLD -> NEW" entry."""
    return [p.split()[0] for p in item.get('packages', []) if p.split()]


def live_card_packages(item, live, error=None):
    """Project current membership without changing the stored card or its history."""
    if error or not live or not live.get('packages_complete'):
        return item
    names = list(dict.fromkeys(sub['pkgname'] for sub in live.get('items', []) if sub.get('pkgname')))
    if not names:
        return item
    saved = {line.split()[0]: line for line in item.get('packages', []) if line.split()}
    versions = {sub['pkgname']: sub.get('version') for sub in live.get('items', []) if sub.get('pkgname')}
    packages = []
    for name in names:
        line, version = saved.get(name, name), versions.get(name)
        if version:
            if re.search(r' -> \S+', line):
                line = re.sub(r'( -> )\S+', lambda match: match[1] + version, line, count=1)
            else:
                line = f'{name} -> {version}'
        packages.append(line)
    return {**item, 'packages': packages}


GITHUB_INDEX = Path.home() / '.cache/alt-packaging-agents/github-packages.json'
GITHUB_REPO = re.compile(r'github\.com[/:]([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?(?:[/#?\s]|$)')
_github_building = threading.Lock()


def github_packages():
    """{'owner/repo' (lower case): [Sisyphus source packages]} from Url/Source/Vcs lines of the specs in SPECS_DIR,
    so a PR to a project names our package; rebuilt in the background once a day (the scan takes ~15 s)."""
    try:
        data = json.loads(GITHUB_INDEX.read_text())
        fresh = time.time() - GITHUB_INDEX.stat().st_mtime < 86400
    except (OSError, ValueError):
        data, fresh = {}, False
    if not fresh and _github_building.acquire(blocking=False):
        def build():
            try:
                index, root = {}, settings.path('SPECS_DIR')
                for spec in (root.glob('*/*/*.spec') if root else ()):
                    name = spec.parent.name
                    try:
                        text = spec.read_text(errors='replace')
                    except OSError:
                        continue
                    for line in text.splitlines():
                        if re.match(r'\s*(#\s*)?(Url|Source\d*|Source-url|Vcs|VCS)\s*:', line, re.I):
                            for owner, repo in GITHUB_REPO.findall(line.replace('%name', name).replace('%{name}', name)):
                                if '%' in owner or '%' in repo:
                                    continue
                                packages = index.setdefault(f'{owner}/{repo}'.lower(), [])
                                if name not in packages:
                                    packages.append(name)
                GITHUB_INDEX.parent.mkdir(parents=True, exist_ok=True)
                GITHUB_INDEX.write_text(json.dumps(index, ensure_ascii=False))
            finally:
                _github_building.release()
        threading.Thread(target=build, daemon=True).start()
    return data


def branch_only(reason):
    """A package_busy reason made only of tasks in branches (p11, c11f1...), also through a group partner
    («группа G: P — задача #N EPERM (p11)»): branch tasks do not block a Sisyphus order."""
    parts = re.sub(r'^группа [^:]+: \S+ — ', '', reason).split('; ')
    return all(re.fullmatch(r'задача #\d+ \S+ \((?!sisyphus\))[^)]+\)', part) for part in parts)



def rebuilt_after(rework, live):
    """The task was rebuilt to TESTED after the rework request: the rework reached girar (an agent may forget
    rework-done), so Commit is not blocked any more (the user, 2026-10-20)."""
    return bool(rework.get('status') in ('requested', 'working') and live and live.get('state') == 'TESTED'
                and (live.get('build_time') or '')[:19] > (rework.get('asked') or rework.get('at') or '9')[:19])

def rework_answers(item, requests):
    """{request time: answer} of a card. Cards answered before `answers` existed keep only the last answer
    in `rework` (its `at` is the answer time): it belongs to the latest request made before it."""
    answers = dict(item.get('answers') or {})
    rework = item.get('rework') or {}
    if rework.get('note') and not rework.get('asked'):
        before = [e['at'] for e in requests if e['at'] <= rework.get('at', '')]
        if before and before[-1] not in answers:
            answers[before[-1]] = {'status': rework.get('status', 'done'), 'note': rework['note'], 'at': rework['at']}
    return answers


class Board:
    watchers = True  # periodic polls and background actions; off with --no-watchers (main)

    def __init__(self, directory):
        self.directory = directory
        self.sync_at = 0
        self.lock = threading.Lock()
        self.ls_at = 0
        self.ls_rows = []
        self.ls_error = None
        self.ls_refreshing = False
        self.cleaning = set()
        self.mentee_lock = threading.Lock()

    def rdeps(self, names):
        """Cached reverse dependencies; missing or stale ones are fetched in the background (bin/cache.py)."""
        result = {}
        for name in names:
            record = cache.refresh_later('rdb-rdeps', name, lambda name=name: RDEPS.fetch(name),
                                         path=self.directory / 'evidence/rdeps' / f'{name}.json')
            if record:
                result[name] = record
        return result

    def package_rdeps(self, name, branch):
        """On-demand dependency details, sharing the card/CLI cache and failure backoff."""
        branch = branch.lower()
        try:
            key, path = RDEPS.cache_location(self.directory, name, branch)
        except ValueError as error:
            return 400, {'error': str(error)}
        try:
            record = RDEPS.cached(self.directory, name, branch=branch)
        except cache.Unavailable as error:
            return 502, {'error': str(error)}
        _, _, fresh, _ = cache.status('rdb-rdeps', key, path=path)
        return 200, {**record, 'branch': branch, 'stale': not fresh}

    def ftbfs(self):
        """Sisyphus FTBFS list of beehive: {name: {'evr', 'weeks'}} - the ftbfs-joined of the FTBFS page
        (bin/cache.py 'beehive', refreshed in the background)."""
        path = self.FTBFS_CACHE / 'ftbfs-joined'
        cache.refresh_later('beehive', 'ftbfs-joined', lambda: eget_text(self.BEEHIVE_STATS + 'ftbfs-joined'),
                            path=path, text=True)
        try:
            mtime = path.stat().st_mtime
        except OSError:
            return {}
        if getattr(self, 'ftbfs_cache', (None,))[0] != mtime:
            table = {}
            for line in path.read_text(errors='replace').splitlines():
                fields = line.split()
                if len(fields) >= 3:
                    table[fields[0]] = {'evr': fields[1], 'weeks': int(fields[2]) if fields[2].isdigit() else fields[2]}
            self.ftbfs_cache = (mtime, table)
        return self.ftbfs_cache[1]

    def my_bugs(self):
        """Open ALT Bugzilla bugs on the maintainer's packages (RDB bugzilla_by_maintainer, by ACL),
        cached 1 h in evidence/my-bugs.json and refreshed in the background."""
        path = self.directory / 'evidence/my-bugs.json'

        def fetch():
            # the bugs of UPDATE_ALSO_FOR maintainers too («За другие», as in FTBFS): 'for' names whose they are,
            # a bug on a package shared with the maintainer stays his own
            bugs = {}
            for nick in [MAINTAINER_NICK, *UPDATE_ALSO_FOR]:
                data = rdb('get', '/bug/bugzilla_by_maintainer',
                           {'maintainer_nickname': nick, 'by_acl': 'by_nick'}, timeout=180) or {}
                for bug in data.get('bugs', []):
                    if bug.get('status') in OPEN_BUG_STATES and bug.get('id') not in bugs:
                        bugs[bug.get('id')] = {**{k: bug.get(k) for k in ('id', 'status', 'severity', 'component',
                                                                        'summary', 'last_changed', 'assignee',
                                                                        'reporter', 'product')},
                                               'for': None if nick == MAINTAINER_NICK else nick}
            bugs = sorted(bugs.values(), key=lambda bug: int(bug.get('id') or 0), reverse=True)  # newest first (the user)
            return {'maintainer': MAINTAINER_NICK, 'bugs': bugs}
        record = dict((cache.refresh_later('rdb-my-bugs', ' '.join([MAINTAINER_NICK, *UPDATE_ALSO_FOR]), fetch, path=path)
                       if MAINTAINER_NICK else None) or {'bugs': []})
        try:
            record['at'] = datetime.fromtimestamp(path.stat().st_mtime).strftime('%d.%m %H:%M')
        except OSError:
            pass
        record['maintainer'] = MAINTAINER_NICK
        record['also'] = UPDATE_ALSO_FOR
        record['requested'] = self.bug_requests()
        record['review'] = self.review_tasks_by_package()
        return record

    def review_tasks_by_package(self):
        """{package: task} for cards still on review (own Sisyphus test-only task in taskoteka)."""
        rows, _ = self.gita_ls()
        live = {row['task'] for row in rows if row['branch'] == 'sisyphus' and '[test-only]' in row['subtasks']}
        result = {}
        for item in self.review():
            if int(item['task']) in live:
                for name in card_packages(item):
                    result.setdefault(name, int(item['task']))
        return result

    def bug_requests(self):
        try:
            return json.loads((self.directory / 'evidence/bug-fix.json').read_text())
        except (OSError, ValueError):
            return {}

    def update_review_board(self, change):
        with locked(self.directory / 'review-board.json', {'tasks': []}) as board:
            return change(board)

    def upstream_patch(self, task, index):
        from board_patch_proposals import read_patch
        card = next((item for item in self.review() if int(item['task']) == task), None)
        if not card:
            return 404, 'Нет такой карточки.\n'
        try:
            return read_patch(card, index)
        except (OSError, ValueError, subprocess.SubprocessError):
            return 503, 'Патч временно недоступен.\n'

    def upstream_request(self, task, index, action, user):
        """«Отправить PR» / «Ссылку в баг» on a card's upstream fix: mark it and write an event for the agent."""
        def change(board):
            card = next((t for t in board.get('tasks', []) if int(t['task']) == task), None)
            fixes = (card or {}).get('upstream') or []
            if not 0 <= index < len(fixes):
                return None
            fix = fixes[index]
            # a second press (double click, another tab, a stale page) must not start a second PR or comment
            if action == 'pr' and (fix.get('pr') or fix.get('status') not in (None, 'proposed')):
                return {'busy': f"PR уже {'отправлен: ' + fix['pr'] if fix.get('pr') else 'готовится'}"}
            if action != 'pr' and fix.get('status') in ('link-requested', 'linked'):
                return {'busy': 'ссылка в баг уже отправляется или отправлена'}
            fix['status'] = 'pr-requested' if action == 'pr' else 'link-requested'
            return dict(fix)
        fix = self.update_review_board(change)
        if fix is None:
            return 404, {'error': 'нет такого исправления'}
        if 'busy' in fix:
            return 409, {'error': fix['busy']}
        return 200, self.event('upstream-pr' if action == 'pr' else 'upstream-pr-link', task, index=index,
                               project=fix.get('project'), title=fix.get('title'), pr=fix.get('pr'),
                               bugs=fix.get('bugs'), user=user,
                               instructions='docs/upstream-pr-task.md' if action == 'pr' else None)

    def acl(self, names, branch='sisyphus'):
        """{package: [ACL members] or None while unknown} of the branch (`ssh girar acl BRANCH NAME show`,
        cached a day, fetched in the background)."""
        def fetch(name):
            result = subprocess.run(['ssh', '-n', settings.girar_host(), 'acl', branch, name, 'show'],
                                    capture_output=True, text=True, timeout=60)
            if result.returncode:
                raise RuntimeError(result.stderr.strip()[-200:] or f'ssh exit {result.returncode}')
            words = result.stdout.split()
            return words[1:] if words and words[0] == name else words
        return {name: cache.refresh_later('girar-acl', f'{branch}-{name}-members', lambda name=name: fetch(name))
                for name in names[:12]}

    def group_events(self):
        """{group task: its successful group-commit event} from review-events.jsonl."""
        groups = {}
        try:
            for line in (self.directory / 'review-events.jsonl').read_text().splitlines():
                event = json.loads(line)
                if event.get('kind') == 'group-commit' and event.get('rc') == 0 and event.get('task'):
                    groups[int(event['task'])] = event
        except (OSError, ValueError):
            pass
        return groups

    def archived_tasks(self, rows, error, groups=None):
        """Card tasks that left girar's list (DONE or removed), {task: group task or None}; {} while
        the task list is unknown (no rows or an error): nothing may be taken for archived then."""
        if error or not rows:
            return {}
        live = {row['task'] for row in rows}
        groups = self.group_events() if groups is None else groups
        member_of = {int(task): new for new, event in groups.items() for task in event.get('tasks', [])}
        result = {}
        for item in self.review():
            task = int(item['task'])
            if task not in live and member_of.get(task) not in live:  # a member of a live group is on /tasks
                result[task] = member_of.get(task)
        return result

    def final_infos(self, tasks):
        """{task: {'state', 'date', 'branch'}} of archived tasks from the cache (taskoteka-final: DONE and DELETED
        never change); the missing ones are fetched one by one in a background thread, the page never waits."""
        result, missing = {}, []
        for task in tasks:
            has, value, _, failing = cache.status('taskoteka-final', f'info-{task}')
            if has:
                result[task] = value
            elif not failing:
                missing.append(task)
        with self.lock:
            start = bool(missing) and not getattr(self, 'final_fetching', False)
            if start:
                self.final_fetching = True
        if start:
            def work():
                try:
                    for task in missing:
                        try:
                            cache.cached('taskoteka-final', f'info-{task}', lambda task=task: self.final_info(task))
                        except Exception:  # not final yet or taskoteka down: the cache backs off, asked later
                            pass
                finally:
                    self.final_fetching = False
            threading.Thread(target=work, daemon=True).start()
        return result

    @staticmethod
    def final_info(task):
        data = dump(taskoteka('tasks', task_id=int(task))) or {}
        state = data.get('state') or 'DELETED'
        if state not in ('DONE', 'DELETED'):
            raise RuntimeError(f'#{task} is {state}: not final, not cached')
        return {'state': state, 'date': (data.get('build_time') or data.get('created') or '')[:16],
                'branch': data.get('repo') or ''}

    def unsent_upstream(self, rows=None, archived=None):
        """Upstream fixes of all cards (on review and archived) still without a PR and not settled
        (UPSTREAM_DONE): they must not get lost when the task leaves the board."""
        live = {row['task']: row for row in rows or []}
        archived = archived or {}
        questions = [d for d in self.review('decisions') if not d.get('answer')]
        result = []
        for card in self.review():
            task, names = int(card['task']), card_packages(card)
            for index, fix in enumerate(card.get('upstream') or []):
                if fix.get('pr') or fix.get('status') in UPSTREAM_DONE:
                    continue
                text = f"{fix.get('title', '')} {fix.get('project', '')}".lower()
                near = [d for d in questions if (d.get('task') and int(d['task']) == task)
                        or set(d.get('packages') or []) & set(names)]
                # several fixes on one card: the question about this one names its package in the title
                own = [d for d in near if any(p.lower().rsplit('-', 1)[-1] in text for p in d.get('packages') or [])]
                row = live.get(task)
                result.append({'task': task, 'index': index, 'packages': names, 'history': card.get('history', []),
                               'title': fix.get('title'), 'project': fix.get('project'), 'status': fix.get('status'),
                               'patch': fix.get('patch'),
                               'bugs': fix.get('bugs') or [], 'note': fix.get('note'),
                               'where': 'archive' if task in archived else
                                        'tasks' if row and '[test-only]' not in row.get('subtasks', '') else 'review',
                               'questions': [{'id': d['id'], 'title': d.get('title')} for d in own or near]})
        return sorted(result, key=lambda x: -x['task'])

    def unsent_full(self):
        """The unsent upstream fixes with the place of each task (live rows and archive), for /prs."""
        rows, error = self.gita_ls()
        return self.unsent_upstream(rows, self.archived_tasks(rows, error, self.group_events()))

    def archive(self):
        """/archive: cards no longer in girar's list, newest first, with their result, upstream fixes and closed bugs."""
        rows, error = self.gita_ls()
        groups = self.group_events()
        archived = self.archived_tasks(rows, error, groups)
        infos = self.final_infos(sorted(archived))
        memo = getattr(self, 'closes_memo', {})
        self.closes_memo = memo
        fixed = {}  # «Решить» bugs fixed in the task's build
        for bug, entry in self.bug_requests().items():
            if str(entry.get('task') or '').isdigit() and bug.isdigit():
                fixed.setdefault(int(entry['task']), set()).add(int(bug))
        cards = []
        for item in self.review():
            task = int(item['task'])
            if task not in archived:
                continue
            at, closes = memo.get(task, (0, None))
            if time.time() - at > 600:
                closes = self.closes(item, released=True)
                memo[task] = (time.time(), closes)
            cards.append({k: item.get(k) for k in ('task', 'packages', 'level', 'comment', 'history', 'upstream')}
                         | {'group': archived[task], 'final': infos.get(task), 'closes': sorted(set(closes) | fixed.get(task, set()))})
        cards.sort(key=lambda card: -int(card['task']))
        return {'cards': cards, 'error': error,
                'known': bool(rows) and not error, 'loading': getattr(self, 'final_fetching', False),
                'updated': datetime.fromtimestamp(self.ls_at).strftime('%H:%M:%S')}

    def bug_reply(self, name, bug, text, close, user, after=None):
        """«Ответить в баге»: the (edited) draft goes to the agent to post via lavtomate; «Ответить и закрыть»
        closes with the resolution the draft proposed (FIXED by default). AFTER: «Ответить после коммита» —
        the reply waits until girar task AFTER is DONE (due_bug_replies sends the event then)."""
        with locked(self.directory / 'evidence/bug-fix.json', {}) as requests:
            entry = requests.setdefault(str(bug), {'package': name})
            if bug_replies.posted(entry) or (entry.get('reply') or {}).get('status') in ('requested', 'after-commit'):
                return {'ok': False, 'error': 'Ответ уже отправлен или ожидает отправки; сначала подготовьте новый черновик'}
            if close:
                close = entry.get('resolution') or 'FIXED'
            if (entry.get('reply') or {}).get('status') == 'declined':
                entry.setdefault('replies', []).append(entry.pop('reply'))
            entry.update(reply={'text': text, 'close': close, 'status': 'after-commit' if after else 'requested',
                                'user': user, 'at': datetime.now(timezone.utc).isoformat(timespec='seconds')}
                         | ({'task': int(after)} if after else {}))
        with open(HISTORY / f'{name}.md', 'a') as stream:
            stream.write(f"- Ответ в баг #{bug}{' и закрыть ' + close if close else ''}"
                         f"{f' после коммита #{after}' if after else ''} (пользователь{' ' + user if user else ''}): "
                         f"{' '.join(text.split())}\n")
        if after:
            return {'ok': True, 'after': int(after)}
        return self.event('bug-reply', None, package=name, bug=bug, text=text, close=close, user=user)

    def bug_reply_decline(self, name, bug, user):
        """Record an explicit refusal without deleting the draft or claiming a post."""
        with locked(self.directory / 'evidence/bug-fix.json', {}) as requests:
            entry = requests.get(str(bug)) or {}
            reply = entry.get('reply') or {}
            if entry.get('package') != name or not entry.get('draft'):
                return {'ok': False, 'error': 'Черновик ответа для этого пакета не найден'}
            if bug_replies.posted(entry) or reply.get('status') == 'requested':
                return {'ok': False, 'error': 'Ответ уже отправлен или отправляется'}
            if reply.get('status') == 'declined':
                return {'ok': True}
            if reply:
                entry.setdefault('replies', []).append(dict(reply))
            entry['reply'] = {'status': 'declined', 'text': entry['draft'], 'user': user,
                              'at': datetime.now(timezone.utc).isoformat(timespec='seconds')}
        with open(HISTORY / f'{name}.md', 'a') as stream:
            stream.write(f"- Отказ от сообщения в баг #{bug} (пользователь{' ' + user if user else ''}); "
                         "черновик сохранён.\n")
        return {'ok': True}

    def due_bug_replies(self):
        """Replies waiting for «после коммита»: once their task is DONE, send the bug-reply event (once)."""
        path = self.directory / 'evidence/bug-fix.json'
        try:
            waiting = {b: e for b, e in json.loads(path.read_text()).items()
                       if (e.get('reply') or {}).get('status') == 'after-commit'}
        except (OSError, ValueError):
            return
        for bug, entry in waiting.items():
            reply = entry['reply']
            if (self.task_info(reply['task']) or {}).get('state') != 'DONE':
                continue
            with locked(path, {}) as requests:
                current = (requests.get(bug) or {}).get('reply') or {}
                if current.get('status') != 'after-commit':
                    continue
                current['status'] = 'requested'
            self.event('bug-reply', reply['task'], package=entry.get('package', ''), bug=int(bug), text=reply['text'],
                       close=reply.get('close'), user=reply.get('user'), after_commit=True)

    def bug_separate(self, name, bug, user, undo=False):
        """«Отдельной задачей»: the build of NAME goes without BUG (bugs-addressed.py takes it as decided), the bug
        stays open and keeps «Решить» for later; UNDO returns it to the bugs this build must address."""
        stamp = datetime.now(timezone.utc).isoformat(timespec='seconds')
        with locked(self.directory / 'evidence/bug-fix.json', {}) as requests:
            entry = requests.get(str(bug)) or {}
            if undo:
                if entry.get('status') != 'separate':
                    return {'ok': True}
                for key in ('status', 'at', 'user', 'task'):
                    entry.pop(key, None)
                if set(entry) <= {'package'}:
                    requests.pop(str(bug), None)
            else:
                if entry.get('status') in ('requested', 'working'):
                    return {'ok': False, 'error': f'Баг #{bug} уже решается'}
                requests[str(bug)] = {**entry, 'package': name, 'status': 'separate', 'user': user, 'at': stamp,
                                      'task': self.review_tasks_by_package().get(name)}
        with open(HISTORY / f'{name}.md', 'a') as stream:
            stream.write(f"- Баг #{bug}: {'снова в текущей сборке' if undo else 'отдельной задачей, не в текущей сборке'} "
                         f"(пользователь{' ' + user if user else ''}, {stamp[:16].replace('T', ' ')} UTC)\n")
        return {'ok': True}

    def bug_fix(self, name, ids, text, user):
        """"Решить": ask the agent to fix the bugs of a package (event bug-fix, history, evidence/bug-fix.json)."""
        stamp = datetime.now(timezone.utc).isoformat(timespec='seconds')
        task = self.review_tasks_by_package().get(name)  # fix it in the build already on review, not a new one
        with locked(self.directory / 'evidence/bug-fix.json', {}) as requests:
            for bug in ids:
                requests.setdefault(str(bug), {}).update(package=name, at=stamp, user=user, text=text,
                                                         status='requested', task=task)
        with open(HISTORY / f'{name}.md', 'a') as stream:
            stream.write(f"- Решить баги {', '.join('#' + str(b) for b in ids)} (пользователь{' ' + user if user else ''}, "
                         f"{stamp[:16].replace('T', ' ')} UTC)" + (f" - в текущей сборке, задача {task}" if task else '')
                         + (f": {' '.join(text.split())}" if text else '') + "\n")
        return self.event('bug-fix', task, package=name, bugs=ids, text=text, user=user)

    def bugs(self, item):
        """Open ALT Bugzilla bugs of the card's packages (RDB, cached 12 h in evidence/bugs/NAME.json,
        refreshed in the background) and the ids the new changelog entry closes."""
        result = {}
        for name in card_packages(item):
            record = cache.refresh_later('rdb-bugs', name, lambda name=name: {
                'checked_at': datetime.now(timezone.utc).isoformat(timespec='seconds'), 'bugs': BUGS.open_bugs(name)},
                path=self.directory / 'evidence/bugs' / f'{name}.json')
            if record is not None:
                result[name] = [{k: bug.get(k) for k in ('id', 'status', 'severity', 'summary', 'url', 'assignee', 'product')}
                                for bug in record.get('bugs', [])]
        ftbfs = self.ftbfs()
        return {'packages': result, 'closes': self.closes(item), 'handled': self.handled_bugs(item),
                'ftbfs': {name: ftbfs[name] for name in card_packages(item) if name in ftbfs}}

    def handled_bugs(self, item):
        """Bug replies and closures recorded for the card."""
        try:
            fixes = json.loads((self.directory / 'evidence/bug-fix.json').read_text())
        except (OSError, ValueError):
            fixes = {}
        names = set(card_packages(item))
        # a reply of another task belongs to that card; a closed bug without a task is history
        # (#57075 answered in #439164 showed on telegram-desktop #439797)
        return [{'id': int(bug), **{k: entry.get(k) for k in ('package', 'note', 'replied', 'closed', 'status')}}
                for bug, entry in fixes.items() if str(bug).isdigit() and entry.get('package') in names
                and (entry.get('replied') or entry.get('closed'))
                and (str(entry['task']) == str(item.get('task')) if entry.get('task') else not entry.get('closed'))]

    @staticmethod
    def closes(item, released=False):
        """Bug ids the card's changelog entries close: those newer than its old version ("NAME OLD -> NEW").
        RELEASED (an archived card): start at its NEW version, later releases of the package are not its own."""
        old = {m[1]: m[2] for m in (re.match(r'(\S+) (\S+) ->', line) for line in item.get('packages', [])) if m}
        new = {m[1]: m[2].split(':', 1)[-1] for m in (re.match(r'(\S+) .*?->\s*(\S+)', line)
                                                      for line in item.get('packages', [])) if m}
        closes = set()
        for directory in item.get('dirs', []):
            for spec in list(Path(directory).glob('*.spec')) + list(Path(directory).glob('.gear/*.spec')):
                try:
                    log = spec.read_text(errors='replace').split('\n%changelog\n', 1)[1]
                except (OSError, IndexError):
                    continue
                since, until = old.get(Path(directory).name), new.get(Path(directory).name)
                entries = log.split('\n* ')[:40 if released else 20]
                if released and until:
                    start = next((i for i, entry in enumerate(entries) if re.search(
                        rf'(^|[\s:]){re.escape(until)}(-alt|$)', entry.split('\n', 1)[0].strip())), 0)
                    entries = entries[start:start + 20]
                for entry in entries:
                    head = entry.split('\n', 1)[0]
                    if since and re.search(rf'(^|[\s:]){re.escape(since)}(-alt|$)', head):
                        break  # reached the version that is already in Sisyphus
                    closes |= set(bugrefs.ids(entry))
                    if not since:
                        break  # no old version known: only the newest entry
        return sorted(closes)

    def branch_copies(self, item):
        """Our branch tasks carrying packages of this card: their release and whether this card makes them stale."""
        names, result = set(card_packages(item)), []
        for record in getattr(self, 'branch_links', {}).values():
            for p in record['packages']:
                if p['name'] in names:
                    result.append({'task': record['task'], 'branch': record['branch'], 'state': record['state'],
                                   'name': p['name'], 'evr': p['evr'], 'behind': bool(p['newer']),
                                   'follow': bool(p['newer'] and str(p['newer']['task']) == str(item['task']))})
        return result

    def distros(self, item):
        """Other distributions per card package: what the agent fetched (evidence/distro-sources/NAME.json by
        scripts/distro_sources.py) and, when it did not, the versions alone through Repology (cached a day)."""
        result = {}
        for name in card_packages(item):
            try:
                record = json.loads((self.directory / 'evidence/distro-sources' / f'{name}.json').read_text())
            except (OSError, ValueError):
                record = None
            if not record and REPOLOGY:
                versions = cache.refresh_later('repology', f'names-{name}', lambda name=name: REPOLOGY.names(name)[1])
                record = {'versions': versions or {}, 'fetched': None} if versions is not None else None
            if record:  # a link to the packaging of each version (a copy: the record may be a shared cache value)
                record = {**record, 'versions': {d: {**e, 'url': distro_url(d, e.get('srcname'))}
                                                 for d, e in (record.get('versions') or {}).items()}}
            result[name] = record
        return {'watch': list(REPOLOGY.DISTROS) if REPOLOGY else [], 'packages': result}

    def docker_tests(self, item):
        """Results of STAPEL_DIR/bin/package-docker-test.sh per package of a card (None: no test)."""
        result = {}
        # what the task builds now: a card keeps titles, deletions and subtasks removed since
        # ("MediaWiki 1.46 batch", "NAME (delete)", dotnet 10.0 dropped from p11 #434292)
        subtasks = (item.get('live') or {}).get('subtasks') or ''
        built = set(re.findall(r'(\S+?)(?:\.git)?=\S+', subtasks)) | \
            set(re.findall(r'(\S+)-[^-\s]+-[^-\s]+\.src\.rpm', subtasks))
        # a card made before its srpm subtasks were built lists no packages: test what the task builds
        # (perl-libnet branch tasks went untested and Commit was not blocked)
        entries = item.get('packages') or sorted(re.findall(r'(\S+?(?:\.git)?=\S+)', subtasks))
        for entry in entries:
            words = entry.split()
            if not words or words[0] == 'rebuild':  # "rebuild A, B": rdeps rebuilt in the task, not tested
                continue
            if len(words) == 1 and (pair := re.fullmatch(r'(\S+?)(?:\.git)?=(\S+)', words[0])):
                words = [pair[1], pair[2]]  # a card-less task's "NAME.git=TAG"
            if '(delete)' in words or (built and words[0] not in built):
                continue
            try:
                branch = (((item.get('live') or {}).get('branch')) or 'sisyphus').lower()
                path = self.directory / 'evidence/docker-tests' / f'{words[0]}@{branch}.json'
                if not path.exists():
                    path = self.directory / 'evidence/docker-tests' / f'{words[0]}.json'
                record = json.loads(path.read_text())
            except (OSError, ValueError):
                record = None
            if record:
                # 'NAME OLD -> NEW', 'NAME -> NEW' (new package), 'NAME VER (new package)', 'NAME VER'
                target = words[words.index('->') + 1] if '->' in words[:-1] else words[1] if len(words) > 1 else ''
                # the target is VERSION or VERSION-RELEASE, maybe with an epoch the test record does not carry
                target = target.split(':', 1)[-1]
                record['stale'] = bool(target and record.get('version') and record['version'] != target and
                                       not record['version'].startswith(target + '-'))
            result[words[0]] = record
        return result

    @staticmethod
    def card_findings(item, findings):
        """Journal records of the card (STAPEL_DIR/bin/test-findings.py): its task, or its packages when a record has no task."""
        task, names = int(item.get('task') or 0), set(card_packages(item))
        return [{k: f.get(k) for k in ('id', 'kind', 'package', 'test_kind', 'bug')} for f in findings
                if (f.get('task') and int(f['task']) == task) or (not f.get('task') and f.get('package') in names)]

    def tests(self):
        """/tests: the journal of test findings with statistics, and the specific-test coverage of the current cards."""
        entries = stapel_data.findings()
        rows, error = self.gita_ls()
        live = {row['task']: row for row in rows}
        cards = {int(item['task']): item for item in self.review() if str(item.get('task', '')).isdigit()}
        for entry in entries:
            task = entry.get('task')
            entry['where'] = ('' if not task else 'review' if task in live and task in cards
                              else 'archive' if task in cards else 'girar')
        coverage, seen = [], set()
        for task, item in sorted(cards.items(), reverse=True):
            if task not in live:
                continue
            for name in card_packages(item):
                if name == 'rebuild' or name in seen:
                    continue
                seen.add(name)
                found = stapel_data.specific_test(name)
                try:
                    ran = json.loads((self.directory / 'evidence/docker-tests' / f'{name}.json').read_text()).get('kind')
                except (OSError, ValueError):
                    ran = None
                coverage.append({'package': name, 'task': task, 'state': live[task].get('state'),
                                 'kind': found[0] if found else None, 'test': found[1] if found else None, 'ran': ran})
        entries.sort(key=lambda e: e['id'], reverse=True)
        return {'entries': entries, 'stats': stapel_data.findings_stats(entries), 'coverage': coverage, 'kinds': stapel_data.KINDS,
                'error': error, 'updated': datetime.now().strftime('%H:%M:%S')}

    def review(self, key='tasks'):
        try:
            from board_store import read
            return read(self.directory / 'review-board.json').get(key, [])
        except (OSError, ValueError):
            return []

    def task_return_context(self):
        """One request-local snapshot for all task-return buttons; mutations recheck it."""
        requests, failed, busy = {}, set(), set()
        cards = self.review()
        try:
            path = self.directory / 'review-events.jsonl'
            for line in path.read_text().splitlines() if path.exists() else []:
                event = json.loads(line)
                if event.get('kind') == 'rework':
                    requests.setdefault(str(event.get('task')), []).append(event)
            with board_ledger.snapshot(self.directory) as view:
                for row in view.events():
                    if row['state'] in ('waiting-human', 'repair'):
                        failed.add(json.dumps(row['event'], sort_keys=True))
                busy.update(board_ledger.busy_packages(view))
                busy.update(p for row in board_ledger.queued(view) for p in row.get('packages', []))
        except (OSError, ValueError, TypeError):
            return {'error': True, 'cards': cards}
        return {'cards': cards, 'requests': requests, 'failed': failed, 'busy': busy,
                'hidden': {int(t if not isinstance(t, dict) else t['task']) for t in self.review('hidden')}}

    def task_return_options(self, row, context=None):
        """Offer only a bounded, idle package scope from a current girar task."""
        task = int(row['task'])
        names = sorted(set(re.findall(r'([A-Za-z0-9][A-Za-z0-9+_.-]*?)(?:\.git)?=\S+', row.get('subtasks', ''))))
        reason = ''
        if row.get('state') not in {'FAILED', 'TESTED', 'EPERM', 'CANCELLED', 'STOPPED'}:
            reason = 'Задача выполняется или уже завершена'
        elif not names:
            reason = 'В задаче нет пакета с исходниками gear'
        context = self.task_return_context() if context is None else context
        item = next((c for c in context['cards'] if int(c['task']) == task), {})
        if context.get('error'):
            reason = 'Не удалось проверить текущую обработку'
        else:
            # a held card: its last «Переделать» was the hold itself (the card was hidden), not a pending return
            requests = [] if task in context.get('hidden', ()) else context['requests'].get(str(task), [])
            if requests:
                request = requests[-1]
                answer = rework_answers(item, requests).get(request['at']) or item.get('rework', {})
                failed = json.dumps(request, sort_keys=True) in context['failed']
                if not failed and (answer.get('status') != 'done' or answer.get('at', '') < request['at']):
                    reason = 'Возврат в работу уже запрошен'
            if set(names).intersection(context['busy']):
                reason = 'Пакет уже находится в обработке или очереди'
        return {'packages': names, 'reason': reason}

    def task_return(self, task, package, text, user):
        # Serialize clicks independently of gita_ls's cache lock and board-card writers.
        with locked(self.directory / 'evidence/task-return.json', {}) as _guard:
            rows, error = self.gita_ls(force=True)
            if error:
                return 503, {'error': 'Не удалось проверить girar: ' + error}
            row = next((r for r in rows if int(r['task']) == task), None)
            if not row:
                return 404, {'error': 'Задачи больше нет в текущем списке girar'}
            options = self.task_return_options(row)
            if options['reason']:
                return 409, {'error': options['reason']}
            names = options['packages']
            package = package or (names[0] if len(names) == 1 else '')
            if package not in names:
                return 400, {'error': 'Выберите пакет из этой задачи', 'packages': names}
            text = text or 'Вернуть в работу: проверить состояние задачи, устранить причину остановки и довести до TESTED.'
            with locked(self.directory / 'review-board.json', {}) as data:
                cards = data.setdefault('tasks', [])
                item = next((c for c in cards if int(c['task']) == task), None)
                if not item:
                    hidden = data.setdefault('hidden', [])
                    hidden_item = next((c for c in hidden if int(c['task'] if isinstance(c, dict) else c) == task), None)
                    if hidden_item is not None:
                        hidden.remove(hidden_item)
                    item = hidden_item if isinstance(hidden_item, dict) else None
                    if not item:
                        item = {'task': task, 'packages': re.findall(r'\S+=\S+', row.get('subtasks', '')),
                                'history': names, 'level': 'rework', 'comment': text}
                    cards.append(item)
            event = self.event('rework', task, package=package, text=text, user=user or MAINTAINER_NICK,
                               source='tasks-return', at=datetime.now(timezone.utc).isoformat(timespec='microseconds'))
            self.note_history(task, text, user)
            return 200, {'ok': True, 'message': 'Задача возвращена в очередь обработки', 'event': event}

    def gita_ls(self, force=False, wait=True):
        """Own tasks as `taskoteka` lists them, from taskoteka (girar_tasks.task_rows), cached.
        wait=False (the page): a stale list is returned at once and refreshed in the background; every
        10 min the full records of ~140 tasks expire together and the page waited 2 min for them (2026-11-18)."""
        if not wait and not force and self.ls_at:
            if time.time() - self.ls_at > CACHE_SECONDS and not self.ls_refreshing:
                self.ls_refreshing = True
                threading.Thread(target=self.gita_ls_background, daemon=True, name='gita-ls').start()
            return self.ls_rows, self.ls_error
        with self.lock:
            if force or time.time() - self.ls_at > CACHE_SECONDS:
                try:
                    self.ls_rows, self.ls_error = task_rows(fresh=force), None
                except Exception as error:  # network, API: keep the last list
                    self.ls_error = str(error) or type(error).__name__
                self.ls_at = time.time()
            return self.ls_rows, self.ls_error

    def gita_ls_background(self):
        try:
            self.gita_ls()
        finally:
            self.ls_refreshing = False

    def subtask_ids(self, task, live=None):
        """Subtask numbers from the girar build directory for log links. A finished try (not AWAITING/BUILDING...)
        never changes its build directory: kept for good under task-try-iter (cache 'girar-build-ids'); the page
        listed it again for every card on every refresh (2026-11-12, ~1300 requests an hour)."""
        live = live or {}
        state, attempt, iteration = live.get('state'), live.get('try'), live.get('iter')
        if state and attempt and state not in RUNNING:
            try:
                return cache.cached('girar-build-ids', f'{task}-{attempt}-{iteration or 1}',
                                    lambda: build_subtasks(task) or None, ttl=None)
            except cache.Unavailable:
                return []
        return build_subtasks(task)

    RDEPS_TASK = ROOT / 'bin/rdeps-task.py'

    def rdeps_tasks(self):
        try:
            return json.loads((self.directory / 'evidence/rdeps-tasks.json').read_text())
        except (OSError, ValueError):
            return {}

    def test_rebuilds(self):
        """{test rebuild task: the main task it tests} (rdeps-task.py records): never to be committed."""
        return {int(rec['task']): int(main) for main, rec in self.rdeps_tasks().items()
                if isinstance(rec, dict) and str(rec.get('task') or '').isdigit()}

    def rdeps_task_start(self, task, force, user):
        """«Пересобрать зависимых»: a copy of TASK + rebuild of the consumers, test-only («test rebuild»)."""
        old = self.rdeps_tasks().get(str(task))
        if old and not old.get('removed'):
            return 409, {'error': f"тестовая пересборка уже есть: #{old['task']}"}
        command = [sys.executable, str(self.RDEPS_TASK), 'create', str(task), '--queue', str(self.directory)]
        result = subprocess.run(command + (['--force'] if force else []), capture_output=True, text=True, timeout=3600)
        output = (result.stdout + result.stderr).strip()
        self.event('rdeps-task', task, rc=result.returncode, user=user, output=output[-1500:])
        if result.returncode == 5:
            return 409, {'error': output.splitlines()[-1], 'too_many': True}
        return (200 if result.returncode == 0 else 500), {'rc': result.returncode, 'output': output[-1500:]}

    CHAIN_TRIES = 6  # a failed gita deps is tried again at the next round (10 min), as before, at most so often

    def chain_jobs(self):
        """A girar-deps command job for each tested branch task that should wait for our open Sisyphus task."""
        rows = self.gita_ls()[0]
        done, tries = {}, {}
        for item in EXTERNAL.overview(self.directory, hours=24 * 30):
            if item['action'] != 'girar-deps':
                continue
            pair = (str(item['task']), tuple(sorted(int(t) for t in item['params'].get('deps') or [])))
            tries[pair] = tries.get(pair, 0) + 1
            # waiting, running, succeeded or out of tries: not queued again (taskoteka lags behind girar)
            if item['state'] in ('queued', 'running') or (item['state'] == 'finished' and item['rc'] == 0):
                done.setdefault(pair[0], set()).update(pair[1])
        for pair, count in tries.items():
            if count >= self.CHAIN_TRIES:
                done.setdefault(pair[0], set()).update(pair[1])
        queued = []
        for task, sources, rc, log in BRANCH.chain(list(self.branch_links.values()), rows,
                                                   {t: sorted(d) for t, d in done.items()}, dry_run=True):
            if sources:
                job = self.external('girar-deps', task, deps=sorted(sources))
                print(f'branch chain #{task} -> {sources}: {job or "уже в очереди"}', flush=True)
                if job:
                    queued.append(task)
        return queued

    def rdeps_jobs(self):
        """Refresh the test rebuild tasks (status: girar read, local records) and queue a command job to remove
        those whose main task is DONE (rdeps-task.py cleanup --dry-run finds them); one such job at a time."""
        subprocess.run([sys.executable, str(self.RDEPS_TASK), 'status', '--queue', str(self.directory)],
                       capture_output=True, timeout=1800)
        try:
            due = json.loads(subprocess.run([sys.executable, str(self.RDEPS_TASK), 'cleanup', '--dry-run', '--json',
                                             '--queue', str(self.directory)], capture_output=True, text=True,
                                            timeout=1800).stdout or '[]')
        except (subprocess.TimeoutExpired, ValueError) as error:
            print(f'rdeps cleanup: {error}', flush=True)
            return None
        if due and not EXTERNAL.pending(self.directory, 'rdeps-cleanup'):
            return self.external('rdeps-cleanup', None, mains=sorted(int(d['main']) for d in due))
        return None

    def upstream_check(self):
        """Our upstream PRs on GitHub -> cards (found PR URL, open/merged/closed), every 10 min in the background."""
        if not self.watchers or time.time() - getattr(self, 'upstream_at', 0) < 600:
            return
        self.upstream_at = time.time()
        def run():
            try:
                upstream_prs.reconcile(self.directory)
            except Exception as error:  # GitHub API down or rate limited: next round
                print(f'upstream PRs: {error}', flush=True)
            try:  # branch copies vs Sisyphus for the cards and the branches page
                rows = self.gita_ls()[0]
                self.branch_links = {r['task']: r for r in BRANCH.links(rows)}
                # tested branch tasks wait for their open Sisyphus task (commit order), see branch-watch.py chain:
                # found here read-only (dry run), done by a command job each (girar-deps)
                self.chain_jobs()
            except Exception as error:
                print(f'branch links: {error}', flush=True)
            try:  # a mentee re-uploaded a reviewed task: review the new try by itself
                self.mentee_auto_review()
            except Exception as error:
                print(f'mentee auto review: {error}', flush=True)
            try:  # replies to our "[alt-pkg]" letters to maintainers -> history and «Требуется решение»
                subprocess.run([sys.executable, str(ROOT / 'bin/maintainer-mail.py'), 'poll'],
                               capture_output=True, timeout=300)
            except subprocess.TimeoutExpired:
                print('maintainer mail: poll timed out', flush=True)
            try:  # bugs waiting for their Bugzilla component (pending-bugs.py): due ones go to the session once
                due = json.loads(subprocess.run([sys.executable, str(ROOT / 'bin/pending-bugs.py'), 'due', '--json'],
                                                capture_output=True, text=True, timeout=60).stdout or '[]')
                sent = getattr(self, 'pending_bugs_sent', {})
                for item in due:
                    if sent.get(item['id']) != item['next_try']:
                        self.event('pending-bug-due', None, id=item['id'], package=item['package'],
                                   summary=item['summary'], tries=item.get('tries', 0))
                        sent[item['id']] = item['next_try']
                self.pending_bugs_sent = sent
            except (subprocess.TimeoutExpired, ValueError) as error:
                print(f'pending bugs: {error}', flush=True)
            try:  # branch bugs (branch-bugs.py) whose fix reached the branch: answer and close them, once
                due = json.loads(subprocess.run([sys.executable, str(ROOT / 'bin/branch-bugs.py'), 'due', '--json'],
                                                capture_output=True, text=True, timeout=120).stdout or '[]')
                sent = getattr(self, 'branch_bugs_sent', set())
                for item in due:
                    if item['id'] not in sent:
                        self.event('branch-bug-due', item.get('task'), id=item['id'], bug=item['bug'],
                                   branch=item['branch'], package=item['package'], version=item.get('version'),
                                   why=item['why'], text=item.get('text') or '')
                        sent.add(item['id'])
                self.branch_bugs_sent = sent
            except (subprocess.TimeoutExpired, ValueError) as error:
                print(f'branch bugs: {error}', flush=True)
            try:  # «Ждёт решения бага»: a resolved bug goes to the session once (bug_deps.py marks it)
                found = json.loads(subprocess.run([sys.executable, str(ROOT / 'bin/bug_deps.py'), 'poll', '--json',
                                                   '--queue', str(self.directory)],
                                                  capture_output=True, text=True, timeout=300).stdout or '[]')
                for item in found:
                    self.event('bug-dep-resolved', item['task'], bug=item['bug'], status=item['status'],
                               resolution=item['resolution'], summary=item['summary'])
            except (subprocess.TimeoutExpired, ValueError) as error:
                print(f'bug deps: {error}', flush=True)
            try:  # «Ответить после коммита»: the task is DONE now — the reply goes to the session
                self.due_bug_replies()
            except Exception as error:
                print(f'deferred bug replies: {error}', flush=True)
            # agents «в работе» with no sign of life: mark them and send agent-stale to the session
            subprocess.run([sys.executable, str(ROOT / 'bin/board-agents.py'), 'stale', '--report',
                            '--queue', str(self.directory)], capture_output=True, timeout=120)
            # work marked as in progress («PR готовится», «ответ отправляется», «решается»...) with no activity:
            # evidence/stuck.json and the event `stuck` for new items (bin/stuck-check.py)
            subprocess.run([sys.executable, str(ROOT / 'bin/stuck-check.py'), str(self.directory), '--report'],
                           capture_output=True, timeout=300)
            if self.rdeps_tasks():  # test rebuild tasks: refresh results; once the main task is DONE a job removes them
                self.rdeps_jobs()
        threading.Thread(target=run, daemon=True).start()

    STATE_SECONDS = 15

    def state(self, force=False, lite=False):
        """The review page's data. One build serves every tab and poll for STATE_SECONDS; requests arriving
        while it is being built wait for it instead of building their own (each build reads girar/taskoteka
        caches and the board files for every card: «Требуется решение» and «Задачи на проверку» waited on
        concurrent builds, 2026-11-12). FORCE (the user's «обновить») builds anew.
        LITE: review cards without their checks (lazy), the page loads them one by one (review_card)."""
        lock = self.__dict__.setdefault('_state_lock', threading.Lock())
        with lock:
            memo = self.__dict__.setdefault('_state_memos', {}).get(lite)
            if memo and not force and time.time() - memo[0] < self.STATE_SECONDS:
                return memo[1]
            result = self.build_state(force, lite)
            self._state_memos[lite] = (time.time(), result)
            return result

    def review_card(self, task):
        """One card of «Задачи на проверку» with all its checks, or None when it is not on review."""
        item = next((dict(i) for i in self.state(lite=True)['review'] if int(i['task']) == task), None)
        if item and item.pop('lazy', None):
            rows, _ = self.gita_ls(wait=False)
            live = {row['task']: row for row in rows}.get(task)
            self.card_checks(item, live, rows, stapel_data.findings(), stapel_data.screenshots(self.directory))
            item['commit_blockers'] = self.commit_blockers(item, item.get('live'))
        return item

    def card_checks(self, item, live, rows, findings, shot_records):
        """The slow part of a review card: rdeps, docker tests, findings, CVEs, bugs, ACL, branch copies."""
        item['subtask_ids'] = self.subtask_ids(int(item['task']), live)
        item['rdeps'] = self.rdeps(card_packages(item))
        item['rdeps_task'] = self.rdeps_tasks().get(str(item['task']))
        item['docker'] = self.docker_tests(item)
        item['findings'] = self.card_findings(item, findings)
        item['distros'] = self.distros(item)
        item['branch_copies'] = self.branch_copies(item)
        item['security_missing'] = self.security_missing(item, live, rows)
        item['cves'] = self.card_cves(item)
        item['security_absent'] = self.security_absent(item) if item['cves'] else []
        # a branch task's own card: its copies vs Sisyphus, «Обновить из Сизифа» when a newer release is there
        item['branch_link'] = getattr(self, 'branch_links', {}).get(int(item['task']))
        item['bugs'] = self.bugs(item)
        item['branch_bug_missing'] = self.branch_bugs_missing(item, live, rows)
        item['branch_bugs'] = self.branch_bugs(int(item['task']))
        # ACL only for Sisyphus: in branches packages usually have none of their own (the user, 2026-10-20)
        item['acl'] = self.acl(card_packages(item)) if ((live or {}).get('branch') or 'sisyphus') == 'sisyphus' else {}
        item['ahead'] = repo_ahead(card_releases(item), (live or {}).get('branch'))
        covered = {r['package'] for r in stapel_data.screenshot_pairs(shot_records) if r['task'] == int(item['task'])}
        item['screenshot_warnings'] = [w for w in item.get('screenshot_warnings', [])
                                       if w.split(':', 1)[0] not in covered]

    def build_state(self, force=False, lite=False):
        self.upstream_check()
        rows, error = self.gita_ls(force, wait=False)
        # lite: cards with an open question keep their checks, the question is answered on them
        decisions = [d for d in self.review('decisions') if not d.get('answer')]
        questioned = {int(d['task']) for d in decisions
                      if str(d.get('task') or '').isdigit()} if lite else set()
        by_task = {row['task']: row for row in rows}
        requests, asked, commits, groups, cleaned = {}, {}, {}, {}, set()
        try:
            for line in (self.directory / 'review-events.jsonl').read_text().splitlines():
                event = json.loads(line)
                if event.get('kind') == 'rework' and event.get('task'):  # package reworks have no task
                    requests[int(event['task'])] = event
                    asked.setdefault(int(event['task']), []).append(event)
                elif event.get('kind') in ('commit', 'gcommit') and event.get('rc') == 0 and event.get('task'):
                    commits[int(event['task'])] = event['at']
                elif event.get('kind') == 'group-commit' and event.get('rc') == 0 and event.get('task'):
                    groups[int(event['task'])] = event
                elif event.get('kind') == 'group-cleanup' and event.get('task'):
                    cleaned.add(int(event['task']))
                elif (event.get('kind') == EXTERNAL.KIND and event.get('action') == 'group-cleanup'
                      and str(event.get('task') or '').isdigit()):
                    cleaned.add(int(event['task']))  # its job is queued: once, as the board did it once itself
        except (OSError, ValueError):
            pass
        review, committed = [], []
        findings = stapel_data.findings()
        shot_records = stapel_data.screenshots(self.directory)
        # group commits: the new task replaces its members on the board while it is not FAILED
        group_state = {new: (by_task.get(new) or {}).get('state') or self.task_info(new).get('state', '')
                       for new in groups}
        member_of = {int(task): new for new, event in groups.items() for task in event.get('tasks', [])
                     if group_state[new] not in ('FAILED', 'EPERM')}
        cards = self.review()
        items = {int(item['task']): item for item in cards}
        for new, event in sorted(groups.items(), reverse=True):
            members = [items[int(task)] for task in event.get('tasks', []) if int(task) in items]
            live = by_task.get(new) or {'state': group_state[new] or 'DONE?', 'try': '', 'branch': '', 'subtasks': ''}
            if new not in by_task and rows and not error and group_state[new] == 'DONE' and new in cleaned:
                continue  # in Sisyphus and cleaned up long ago
            committed.append(live_card_packages({'task': new, 'group': True, 'live': live, 'members': event.get('tasks', []),
                              'packages': [p for m in members for p in m.get('packages', [])],
                              'history': [h for m in members for h in m.get('history', [])],
                              'level': next((m.get('level') for m in members if m.get('level') == 'rework'), None)
                              or next((m.get('level') for m in members), None),
                              'comment': f"Групповой commit из {', '.join('#' + str(t) for t in event.get('tasks', []))}"
                              + (f": {event['message']}" if event.get('message') else '')
                              + (f" ({event['user']})" if event.get('user') else '')}, live, error))
            if group_state[new] == 'DONE' and new not in cleaned:
                self.cleanup_group(new, [int(t) for t in event.get('tasks', [])], by_task)
        for item in cards:
            if int(item['task']) in member_of:
                continue  # shown inside its group commit
            request = requests.get(int(item['task']))
            answers = rework_answers(item, asked.get(int(item['task']), []))
            if request and answers.get(request['at']):
                item['rework'] = {'status': 'requested', 'text': request.get('text', ''),
                                  **answers[request['at']], 'asked': request['at']}
            elif request and (not item.get('rework') or item['rework'].get('at', '') < request['at']):
                item['rework'] = {'status': 'requested', 'at': request['at'], 'asked': request['at'],
                                  'text': request.get('text', '')}
            # earlier requests with their answers: the result is read on the card, not in the history (the user)
            item['rework_log'] = [{'at': e['at'], 'text': e.get('text', ''), **answers.get(e['at'], {})}
                                  for e in asked.get(int(item['task']), [])[:-1]][::-1]
            live = by_task.get(int(item['task']))
            item = live_card_packages(item, live, error)
            if not live and rows and not error:
                waits = self.branch_waits(int(item['task']))
                if waits:  # in Sisyphus, but its branch copies are not done yet: the card stays, dimmed (the user, 2026-10-20)
                    review.append({**item, 'branch_wait': waits, 'bugs': {'handled': self.handled_bugs(item)},
                                   'live': {'state': 'DONE', 'try': '', 'branch': 'sisyphus', 'subtasks': ''}})
                continue  # committed (DONE) or removed: no longer awaits review
            rework = item.get('rework') or {}
            if rebuilt_after(rework, live):
                # rebuilt to TESTED after the request: the rework reached girar, Commit is not blocked any more
                item['rework'] = {**rework, 'status': 'done',
                                  'note': rework.get('note') or f"задача пересобрана после запроса (try {live.get('try')}); "
                                                                "итог агент не записал — см. историю пакета"}
            # girar keeps [test-only] for a while after the commit: a later successful Commit counts too,
            # unless the task was run test-only again after it (build_time is UTC, like the event times)
            commit_at = commits.get(int(item['task']), '')
            recommitted = (commit_at > (request or {}).get('at', '')
                           and commit_at[:19] >= ((live or {}).get('build_time') or '')[:19])
            if (live and ('[test-only]' not in live.get('subtasks', '') or recommitted)
                    and not (request and request.get('source') == 'tasks-return'
                             and (item.get('rework') or {}).get('status') != 'done')):
                committed.append({**item, 'live': live, 'bugs': {'handled': self.handled_bugs(item)},
                                  'docker': self.docker_tests(item), 'cves': self.card_cves(item)})  # sent to commit: girar builds it for Sisyphus
                continue
            if lite and int(item['task']) not in questioned:
                item['lazy'] = True
            else:
                self.card_checks(item, live, rows, findings, shot_records)
            review.append({**item, 'live': live or {'state': 'DONE?', 'try': '', 'branch': '', 'subtasks': 'нет в taskoteka (закоммичена или удалена)'}})
        # own tasks of this round without a card: shown anyway, nothing gets lost (Sisyphus test-only ones;
        # branch tasks when they need attention: FAILED, or TESTED test-only; EPERM there is the usual wait for approval)
        hidden = {int(t) for t in self.review('hidden')}  # held tasks get summary cards only
        carded = set(items) | set(groups) | set(member_of) | hidden
        first = min(carded) if carded else 0
        test_rebuilds = self.test_rebuilds()
        for row in rows:
            test_only = '[test-only]' in row['subtasks']
            if row['branch'] == 'sisyphus':
                wanted = test_only and row['state'] in ('TESTED', 'FAILED', 'AWAITING', 'BUILDING', 'PENDING')
            else:
                wanted = row['state'] == 'FAILED' or (test_only and row['state'] == 'TESTED')
            test_of = test_rebuilds.get(row['task'])
            if row['task'] >= first and row['task'] not in carded and wanted:
                names = re.findall(r'(\S+?)(?:\.git)?=\S+', row['subtasks'])
                if test_of:  # «Пересобрать зависимых»: shown apart, never committed
                    review.append({'task': row['task'], 'test_rebuild': test_of, 'packages': re.findall(r'\S+=\S+', row['subtasks']),
                                   'level': '', 'comment': f'Тестовая пересборка зависимых для #{test_of} (rdeps-task.py): '
                                   'только проверка, не для коммита; удаляется сама после коммита основной задачи.',
                                   'history': [], 'live': row, 'subtask_ids': self.subtask_ids(row['task'], row)})
                    continue
                review.append({'task': row['task'], 'packages': re.findall(r'\S+=\S+', row['subtasks']), 'level': '',
                               'comment': ('Карточка не заведена (bin/board-card.py): описание и проверки неизвестны.'
                                           if row['branch'] == 'sisyphus' else
                                           f"Задача в {row['branch']} требует внимания ({row['state']}): смотрите логи."),
                               'history': names, 'live': row, 'subtask_ids': self.subtask_ids(row['task'], row),
                               'rdeps': self.rdeps(names), 'docker': self.docker_tests({'packages': names}),
                               'bugs': self.bugs({'packages': names})})
                # a CVE in the changelog decides the branches to send to, with or without a card
                review[-1]['cves'] = self.card_cves(review[-1])
                review[-1]['security_absent'] = self.security_absent(review[-1]) if review[-1]['cves'] else []
                review[-1]['security_missing'] = self.security_missing(review[-1], row, rows)
        executions = self.rework_executions()
        for item in review:
            if (item.get('rework') or {}).get('status') in ('requested', 'working'):
                item['rework']['execution'] = executions.get(int(item['task']))
            # a lazy card is never committable before its checks arrive (review_card)
            item['commit_blockers'] = (['карточка ещё загружается'] if item.get('lazy')
                                       else self.commit_blockers(item, item.get('live')))
            if item.get('bug_deps'):  # cached Bugzilla status; the board loop refreshes it (bug_deps.poll)
                item['bug_deps'] = [{**bug_deps.info(d['bug']), **d} for d in item['bug_deps']]
        review.sort(key=lambda item: int(item['task']), reverse=True)  # newest tasks first
        committed.sort(key=lambda item: int(item['task']), reverse=True)
        listed = {int(item['task']) for item in review + committed} | set(member_of)
        pending = [{**item, 'docker': self.docker_tests(item), 'bugs': self.bugs(item),
                    'ahead': repo_ahead(card_releases(item), 'sisyphus')} for item in self.review('pending')]
        pending.reverse()  # newest first (cards are appended as work goes)
        decisions = sorted((dict(d) for d in decisions),
                           key=lambda d: d.get('at') or '', reverse=True)  # newest questions first
        for d in decisions:  # the full review card or package checks for a standalone question
            card = next((item for item in review if d.get('task') and int(item['task']) == int(d['task'])), None)
            if not card:
                card = {'packages': d.get('packages', []), 'history': d.get('packages', []),
                        'rdeps': self.rdeps(d.get('packages', []))}
                card['docker'] = self.docker_tests(card)
                card['bugs'] = self.bugs(card)
            d['card'] = card
            # the repository the question is for: its task's branch (live, or from girar once the task is gone)
            live_branch = (card.get('live') or {}).get('branch')
            d['branch'] = live_branch or (d.get('task') and task_info(int(d['task'])).get('branch')) or d.get('branch') or 'sisyphus'
        archived = self.archived_tasks(rows, error, groups)
        running = getattr(self, 'group_running', None)
        if running:
            for item in review:
                if int(item['task']) in running['tasks']:
                    item['in_group'] = {'new': running.get('new'), 'step': running.get('step')}
        return_context = self.task_return_context()
        # still building in girar or being reworked: nothing to review yet (the user, 2026-10-28); shown under «В работе»
        try:
            with board_ledger.snapshot(self.directory) as view:
                busy = board_ledger.busy_packages(view)
        except (OSError, ValueError):
            busy = set()
        asked = {int(d['card']['task']) for d in decisions if (d.get('card') or {}).get('task')} \
            | {int(d['task']) for d in decisions if str(d.get('task') or '').isdigit()}
        why = {int(item['task']): in_work_reason(item, busy, asked) for item in review}
        in_work = [item for item in review if why[int(item['task'])]]
        review = [item for item in review if not why[int(item['task'])]]
        review = include_open_tasks(review, rows, committed, why, hidden, member_of)
        return {'review': review, 'in_work': [{'task': item['task'], 'packages': card_packages(item) or item.get('packages', []),
                                               'why': why[int(item['task'])]} for item in in_work],
                'committed': committed, 'pending': pending, 'decisions': decisions, 'other': [row for row in rows if row['task'] not in listed],
                'stands': stapel_data.stands(), 'archived': sorted(archived), 'hidden': sorted(hidden), 'unsent_upstream': len(self.unsent_upstream(rows, archived)),
                'task_returns': {str(row['task']): self.task_return_options(row, return_context) for row in rows},
                'allowed': {action: sorted(states) for action, states in ALLOWED.items()},
                'external': self.external_overview(),
                'error': error, 'updated': datetime.fromtimestamp(self.ls_at).strftime('%H:%M:%S'), 'build': BUILD}

    def ignore(self, name, text):
        """User: never check this package again (status ignored survives refreshes, no job takes it)."""
        with locked(self.directory / 'manual-overrides.json', {}) as overrides:
            row = overrides.setdefault(name, {})
            for key in ('execution', 'build', 'review', 'existing_task'):
                row.pop(key, None)
            row.update(status='ignored', user_hold=True,
                       reason='User: do not check' + (f': {text}' if text else ''))
        subprocess.Popen([sys.executable, str(Path(__file__).with_name('package-update-queue.py')), str(self.directory)],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def ignored(self):
        """Packages the update queue never checks («не проверять»: not ours or the user's decision)."""
        try:
            overrides = json.loads((self.directory / 'manual-overrides.json').read_text())
        except (OSError, ValueError):
            return []
        return sorted(({'package': name, 'reason': re.sub(r'^User: do not check:? ?', '', row.get('reason') or ''),
                        'target': row.get('target_version')}
                       for name, row in overrides.items() if isinstance(row, dict) and row.get('status') == 'ignored'),
                      key=lambda row: row['package'])

    def unignore(self, name):
        """«Вернуть»: the package is checked again by the update queue."""
        with locked(self.directory / 'manual-overrides.json', {}) as overrides:
            row = overrides.get(name)
            if not isinstance(row, dict) or row.get('status') != 'ignored':
                return False
            for key in ('status', 'user_hold', 'reason'):
                row.pop(key, None)
            if not row:
                overrides.pop(name)
        subprocess.Popen([sys.executable, str(Path(__file__).with_name('package-update-queue.py')), str(self.directory)],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True

    def watch_mismatch(self, name, version, url, reason, user):
        """«Ложная версия»: record the watcher candidate as false, re-render the queue without it."""
        record = watch_mismatches.add(name, version, reason, url=url, user=user or '')
        with open(HISTORY / f'{name}.md', 'a') as stream:
            stream.write(f"- Ложная версия watch {version} ({url or 'любой URL'}) отмечена{' ' + user if user else ''} "
                         f"в Packboat ({record['at']}): {' '.join(reason.split())} — bin/watch-mismatch.py\n")
        subprocess.Popen([sys.executable, str(Path(__file__).with_name('package-update-queue.py')), str(self.directory)],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return record

    def hold(self, name, text):
        """User hold from the board: the queue manifest keeps it across refreshes, pending card goes away."""
        with locked(self.directory / 'manual-overrides.json', {}) as overrides:
            row = overrides.setdefault(name, {})
            for key in ('status', 'execution', 'build', 'review', 'existing_task'):
                row.pop(key, None)
            row.update(status='held', user_hold=True, reason=f'User hold from the review board: {text}')
        with locked(self.directory / 'review-board.json', {'tasks': []}) as board:
            board['pending'] = [x for x in board.get('pending', [])
                                if ((x.get('history') or [''])[0] or x['packages'][0].split()[0]) != name]
        subprocess.Popen([sys.executable, str(Path(__file__).with_name('package-update-queue.py')), str(self.directory)],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    # operator actions done by the board itself: each goes to the history of the task's packages too
    OPERATOR_ACTIONS = {'commit': 'Commit', 'gcommit': 'Commit', 'run': 'Run', 'rm': 'Удалить', 'cancel': 'Отменить',
                        'ignore': 'Скрыть', 'hold': 'Отложить', 'rdeps-task': 'Пересобрать зависимых',
                        'group-commit': 'Commit группой', 'agent-bump': 'Приоритет задания', 'group-cleanup': 'Уборка группы', 'branch-send': 'Отправка в ветку',
                        'branch-resync': 'Обновить из Сизифа', 'package-hold': 'Отложить пакет',
                        'package-ignore': 'Игнорировать пакет'}

    def event(self, kind, task, **data):
        record = {'at': datetime.now(timezone.utc).isoformat(timespec='seconds'), 'kind': kind, 'task': task, **data}
        if kind == 'branch-bug-due':
            from board_event_identity import append_once
            return append_once(self.directory / 'review-events.jsonl', record)
        with open(self.directory / 'review-events.jsonl', 'a') as stream:
            stream.write(json.dumps(record, ensure_ascii=False) + '\n')
        if kind in self.OPERATOR_ACTIONS:
            try:
                self.action_history(kind, task, data)
            except Exception as error:  # the history line must never break the action itself
                print(f'action history: {type(error).__name__}: {error}', flush=True)
        return record

    def external(self, action, task=None, **params):
        """Queue automatic girar write ACTION as a command job (board_external_actions.py); None while the same
        action for TASK still waits or runs."""
        if EXTERNAL.pending(self.directory, action, task):
            return None
        record = self.event(EXTERNAL.KIND, task, **EXTERNAL.request(action, task, **params))
        return EXTERNAL.job_id(record)

    def external_overview(self):
        """Automatic actions waiting, running or finished within a day (the cards show them)."""
        try:
            return EXTERNAL.overview(self.directory)
        except (OSError, ValueError) as error:
            print(f'external actions: {type(error).__name__}: {error}', flush=True)
            return []

    def finish_results(self):
        """Finished command jobs, once each (ID.done): the history lines the board wrote when it ran them itself
        (group cleanup), and a fresh girar list."""
        changed = []
        for row in self.external_overview():
            if row['state'] not in ('finished', 'refused'):
                continue
            flag = EXTERNAL.marker_path(self.directory, row['request']).with_suffix('.done')
            if flag.exists():
                continue
            kind = EXTERNAL.ACTIONS[row['action']].result if row['action'] in EXTERNAL.ACTIONS else None
            if kind in self.OPERATOR_ACTIONS and row['state'] == 'finished':
                try:
                    self.action_history(kind, row['task'], {'user': 'автоматически', 'rc': row['rc'], 'output': row['output']})
                except Exception as error:  # the history line must never stop the others
                    print(f'action history: {type(error).__name__}: {error}', flush=True)
            changed.append(row['action'])
            flag.parent.mkdir(parents=True, exist_ok=True)
            flag.write_text(EXTERNAL.now() + '\n')
        if changed:
            self.branch_cache = None
            self.gita_ls(force=True)
        return changed

    GITERY_SCAN_HOURS = 24

    def gitery_file(self):
        return self.directory / 'evidence/gitery-cleanup.json'

    def gitery_status(self):
        """Last scan of removable gitery repos (gitery-cleanup.py) and the running action, for the quota table."""
        try:
            data = json.loads(self.gitery_file().read_text())
        except (OSError, ValueError):
            data = {}
        return {**data, 'busy': getattr(self, 'gitery_busy', '')}

    def gitery_scan(self, force=False):
        """Re-scan in the background when the last scan is older than a day (or FORCE): `gitery-cleanup.py --json`."""
        data = self.gitery_status()
        fresh = data.get('at') and time.time() - datetime.fromisoformat(data['at']).timestamp() < self.GITERY_SCAN_HOURS * 3600
        if getattr(self, 'gitery_busy', '') or (fresh and not force):
            return
        self.gitery_busy = 'scan'

        def work():
            try:
                out = subprocess.run([sys.executable, str(ROOT / 'bin/gitery-cleanup.py'), '--include-srpm', '--sizes',
                                      '--json'], capture_output=True, text=True, timeout=3600).stdout
                rows = json.loads(out or '[]')
                removable = sorted(({k: r.get(k) for k in ('name', 'tag', 'mb', 'why')} for r in rows
                                    if r.get('state') == 'published'), key=lambda r: -(r.get('mb') or 0))
                counts = {}
                for r in rows:
                    counts[r['state']] = counts.get(r['state'], 0) + 1
                with locked(self.gitery_file(), {}) as data:
                    data.clear()
                    data.update({'at': datetime.now(timezone.utc).isoformat(timespec='seconds'), 'counts': counts,
                                 'removable': removable, 'mb': round(sum(r.get('mb') or 0 for r in removable))})
            except Exception as error:
                print(f'gitery scan: {type(error).__name__}: {error}', flush=True)
            finally:
                self.gitery_busy = ''
        threading.Thread(target=work, daemon=True).start()

    def gitery_delete(self, names, user):
        """Remove the listed repos (they are re-checked: only still published ones go), then quota and a new scan."""
        if getattr(self, 'gitery_busy', ''):
            return 409, {'error': f'gitery: уже идёт {self.gitery_busy}'}
        known = {r['name'] for r in self.gitery_status().get('removable', [])}
        names = [n for n in names if n in known]
        if not names:
            return 400, {'error': 'нечего удалять: список устарел, обновите проверку'}
        self.gitery_busy = 'delete'

        def work():
            try:
                result = subprocess.run([sys.executable, str(ROOT / 'bin/gitery-cleanup.py'), '--include-srpm',
                                         '--delete', '--only', *names], capture_output=True, text=True, timeout=7200)
                removed = result.stdout.count(' REMOVED')
                self.event('gitery-cleanup', None, user=user, rc=result.returncode, removed=removed, asked=len(names),
                           output='\n'.join(result.stdout.strip().splitlines()[:1] + result.stdout.strip().splitlines()[-3:]))
                girar_quota.quotas(fresh=True)
            finally:
                self.gitery_busy = ''
                self.gitery_scan(force=True)
        threading.Thread(target=work, daemon=True).start()
        return 200, {'started': len(names)}

    def events_log(self, limit=300, status='all', *, compact=False):
        """The last LIMIT events of review-events.jsonl, newest first, with a one-line summary each; seen line."""
        from board_event_preview import get_previews
        from board_event_execution import projection, pending as execution_pending
        from board_event_status import category, CATEGORIES
        execution = projection(self.directory, include_usage=not compact)
        receipts = {r['sha256']: r for r in execution['records']}
        preview = {'enabled': False} if compact else get_previews(self.directory)
        previews = {r['line']: r for r in preview.get('records', [])}
        try:
            lines = (self.directory / 'review-events.jsonl').read_text().splitlines()
        except OSError:
            lines = []
        try:
            seen = json.loads((self.directory / 'evidence/events-watch.json').read_text()).get('seen', 0)
        except (OSError, ValueError):
            seen = 0
        result = []
        pending_total = matched_total = 0
        counts = dict.fromkeys(CATEGORIES, 0)
        limit = max(1, min(limit, 500))
        for number in range(len(lines), 0, -1):
            try:
                e = json.loads(lines[number - 1])
            except ValueError:
                continue
            if not isinstance(e, dict):
                continue
            pending = execution_pending(lines[number - 1], number, seen, receipts) and e.get('kind') not in EVENTS.DONE_BY_BOARD
            receipt = receipts.get(hashlib.sha256(lines[number - 1].encode()).hexdigest())
            event_status = category(e, number, seen, receipt, EVENTS.DONE_BY_BOARD)
            counts[event_status] += 1
            pending_total += int(pending)
            if status == 'pending' and not pending or status == 'processed' and pending:
                continue
            if status in CATEGORIES and event_status != status:
                continue
            matched_total += 1
            if len(result) >= limit:
                continue
            parts = [str(e[k]) for k in ('package', 'title', 'answer', 'text', 'message', 'branch') if e.get(k)]
            if e.get('packages') and not e.get('package'):
                parts.insert(0, ' '.join(map(str, e['packages']))[:200])
            if 'rc' in e:
                parts.append(f"rc {e['rc']}")
            output = str(e.get('output') or '')
            result.append({'line': number, 'at': e.get('at'), 'kind': e.get('kind'), 'task': e.get('task'),
                           'pending': pending, 'status': event_status,
                           'preview': previews.get(number),
                           'execution': receipts.get(hashlib.sha256(lines[number - 1].encode()).hexdigest()),
                           'user': e.get('user'), 'summary': ' · '.join(parts)[:600],
                           'output': '\n'.join(output.strip().splitlines()[-6:])[:800]})
        return {'events': result, 'seen': seen, 'total': len(lines), 'pending_total': pending_total, 'counts': counts,
                'matched_total': matched_total, 'limit': limit, 'preview_enabled': preview['enabled'],
                'preview_error': preview.get('error'), 'execution_enabled': execution['enabled'],
                'execution_error': execution.get('error')}

    def action_history(self, kind, task, data):
        """«- DATE UTC USER: ACTION #TASK (-m …): result» in history/PKG.md of every package the action touched."""
        names = list(data.get('packages') or data.get('repos') or [])
        if task and not names:
            item = next((i for i in self.review() if int(i['task']) == int(task)), None)
            names = list((item or {}).get('history') or [])
            if not names:
                row = next((r for r in (self.gita_ls()[0] or []) if r['task'] == int(task)), None)
                names = [i.get('pkgname') for i in (row or {}).get('items', []) if i.get('pkgname')]
        names = [n.split()[0].removeprefix('delete ').removeprefix('copy ') for n in names if n]
        names = list(dict.fromkeys(n.split('=')[0].removesuffix('.git') for n in names))
        if not names:
            return
        output = [line.strip() for line in str(data.get('output') or '').splitlines() if line.strip()]
        notable = [line for line in output if re.search(r'DENIED|error|FAILED|AWAITING|POSTPONED|removed|added #', line)]
        bad = [line for line in notable if re.search(r'DENIED|error|FAILED', line)]
        result = '; '.join(dict.fromkeys(([bad[0]] if bad else []) + notable[-1:])) if notable else (output[-1] if output else '')
        stamp = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
        what = self.OPERATOR_ACTIONS[kind] + (f' #{task}' if task else '') + \
            (f" в {data['branch']}" if data.get('branch') else '') + (f" (-m «{data['message']}»)" if data.get('message') else '')
        line = f"- {stamp} {data.get('user') or 'оператор'}: {what}" + (f" → rc {data['rc']}" if 'rc' in data else '') + \
            (f": {result[:200]}" if result else '') + '\n'
        for name in names:
            path = HISTORY / f'{name}.md'
            if path.parent.is_dir():
                with open(path, 'a') as stream:
                    stream.write(line)

    def note_history(self, task, text, user):
        """Append the user's rework comment to the history of every package of the task."""
        item = next((item for item in self.review() if int(item['task']) == task), {})
        stamp = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
        for name in item.get('history', []):
            with open(HISTORY / f'{name}.md', 'a') as stream:
                stream.write(f"- Комментарий пользователя{' ' + user if user else ''} («Переделать», задача {task}, {stamp}): {' '.join(text.split())}\n")

    SECURITY_BRANCHES = ('p11', 'c11f1', 'p10', 'c10f2', 'c9f2')

    # a fix for one branch goes to its certified twin in the same step (p11 -> c11f1, p10 -> c10f2)
    BRANCH_TWINS = {'p11': ('p11', 'c11f1'), 'c11f1': ('p11', 'c11f1'), 'p10': ('p10', 'c10f2'), 'c10f2': ('p10', 'c10f2'),
                    'p9': ('c9f2',), 'c9f2': ('c9f2',)}

    def security_missing(self, item, live, rows):
        """A Sisyphus card whose new changelog entry has security fixes: [{package, branch, have}] for each of
        p11/c11f1/c10f2 that has the package, an older release and no open task carrying it (the user,
        2026-10-20: security goes to all three branches at once). The session gets a security-branches event once."""
        return self.branches_missing(item, live, rows, lambda name, new: self.SECURITY_BRANCHES
                                     if self.release_is_security(name, new) else (),
                                     'security-branches', 'security-branches-sent.json')

    def card_cves(self, item):
        """CVE ids (or 'security') the card's releases fix, by their new changelog entries."""
        return list(dict.fromkeys(i for name, new in card_releases(item) for i in self.release_security_ids(name, new)))

    def security_absent(self, item):
        """[package@branch] of the security branches the card's packages are not in: nothing to send there."""
        try:
            from altrepo_sync import versions
            names = [name for name, _ in card_releases(item)]
            found = versions(names, 3600) or {}
        except Exception:
            return []
        return [f'{name}@{branch}' for name in names for branch in self.SECURITY_BRANCHES
                if branch not in {v['branch'] for v in (found.get(name) or {}).get('versions', [])}]

    def branch_bugs_missing(self, item, live, rows):
        """A Sisyphus card of a package with an open bug filed for a branch («Branch p11»: a request for the new
        version or a fix): the branch and its twin (p11 + c11f1, p10 + c10f2) need the new release too - [{package,
        branch, have, bugs}] where it is older and no open task carries it; event branch-bug-sends once (lav
        2026-10-20: «при наличии баги в p11 о новой версии ... задание в p11 с новой версией», «что в p11, то и в c11f1»)."""
        bugs = (item.get('bugs') or {}).get('packages') or {}

        def wanted(name, new):
            branches = []
            for bug in bugs.get(name) or []:
                m = re.match(r'Branch (\w+)', bug.get('product') or '')
                if m:
                    branches += [b for b in self.BRANCH_TWINS.get(m[1].lower(), (m[1].lower(),)) if b not in branches]
            return branches
        missing = self.branches_missing(item, live, rows, wanted, 'branch-bug-sends', 'branch-bug-sends-sent.json')
        for m in missing:
            m['bugs'] = [b['id'] for b in bugs.get(m['package']) or [] if (b.get('product') or '').startswith('Branch ')]
        return missing

    def branches_missing(self, item, live, rows, branches_for, event, sent_file):
        """[{package, branch, have}] for the branches branches_for(name, new) names: the package is there, older,
        and no open task carries it; EVENT once per new (package, branch) of the task (state in evidence/SENT_FILE)."""
        if ((live or {}).get('branch') or 'sisyphus') != 'sisyphus':
            return []
        missing = []
        try:
            from altrepo_sync import versions
            releases = dict(card_releases(item))
            found = versions(list(releases), 3600) or {}
        except Exception:
            return []
        for name, new in releases.items():
            branches = branches_for(name, new)
            if not branches:
                continue
            have = {v['branch']: f"{v['version']}-{v['release']}" for v in (found.get(name) or {}).get('versions', [])}
            for branch in branches:
                if branch not in have:
                    continue  # the package is not in that branch
                if subprocess.run(['rpmvercmp', have[branch].split('-alt')[0], new.split('-alt')[0]],
                                  capture_output=True, text=True).stdout.strip() in ('0', '1'):
                    continue  # the branch already has this version or newer
                carried = any(row['branch'] == branch and row['state'] not in ('DONE', 'DELETED')
                              and re.search(rf'(^|\s){re.escape(name)}(\.git)?=', row.get('subtasks', ''))
                              for row in rows)
                if not carried:
                    missing.append({'package': name, 'branch': branch, 'have': have[branch]})
        if missing:
            # one event per new (package, branch) of the task: kept in a file (board restarts), and the list
            # shrinking while an agent sends branch tasks is progress, not news
            path = self.directory / 'evidence' / sent_file
            try:
                sent = json.loads(path.read_text())
                sent = sent if isinstance(sent, dict) else {}
            except (OSError, ValueError):
                sent = {}
            task_key = str(int(item['task']))
            pairs = {f"{m['package']}@{m['branch']}" for m in missing}
            new = pairs - set(sent.get(task_key, []))
            if new:
                sent[task_key] = sorted(set(sent.get(task_key, [])) | pairs)
                path.write_text(json.dumps(sent, indent=1, sort_keys=True) + '\n')
                self.event(event, int(item['task']), missing=missing)
        return missing

    @staticmethod
    def release_is_security(name, new):
        """The %changelog entry of release NEW (tag in the local checkout) mentions security fixes or CVE ids."""
        return bool(Board.release_security_ids(name, new))

    @staticmethod
    def release_security_ids(name, new):
        """CVE ids of the %changelog entry of release NEW, or ['security'] for security fixes without ids."""
        directory = settings.package_dir(name)
        if not directory:
            return []
        # a build of the board ran `git show` 250 times for the same tags: kept while the tag ref is the same
        # (loose ref or packed-refs mtime: a retagged release reads afresh)
        refs = [Path(directory) / '.git/refs/tags' / new, Path(directory) / '.git/packed-refs']
        stamp = tuple(r.stat().st_mtime if r.exists() else None for r in refs)
        key = (str(directory), name, new)
        memo = RELEASE_SPECS.get(key)
        if memo and memo[0] == stamp:
            text = memo[1]
        else:
            spec = subprocess.run(['git', '-C', str(directory), 'show', f'{new}:{name}.spec'], capture_output=True, text=True)
            text = spec.stdout if spec.returncode == 0 else ''
            if len(RELEASE_SPECS) > 2000:  # releases long gone from the board
                RELEASE_SPECS.clear()
            RELEASE_SPECS[key] = (stamp, text)  # no such tag yet too: its ref appearing changes the stamp
        if not text:
            files = sorted(Path(directory).glob('*.spec'))
            text = files[0].read_text(errors='replace') if files else ''
        body = text.split('\n%changelog', 1)[1] if '\n%changelog' in text else ''
        first = re.split(r'\n(?=\* )', body.strip(), maxsplit=1)[0] if body.strip() else ''
        ids = list(dict.fromkeys(re.findall(r'CVE-\d{4}-\d+', first)))
        return ids or (['security'] if re.search(r'security', first, re.I) else [])

    def branch_bugs(self, task):
        """Branch bugs (bin/branch-bugs.py) waiting for this task to be DONE: answered and closed then."""
        try:
            items = json.loads((settings.state_dir() / 'manifests/branch-bugs.json').read_text())
        except (OSError, ValueError):
            return []
        return [{k: x.get(k) for k in ('id', 'bug', 'branch', 'status')} for x in items
                if x.get('task') == task and x.get('status') == 'waiting']

    def branch_waits(self, task):
        """Branch tasks (branch-watch links) carrying releases of Sisyphus TASK that are not DONE yet:
        [{task, branch, state}]."""
        return [{'task': record['task'], 'branch': record['branch'], 'state': record['state']}
                for record in getattr(self, 'branch_links', {}).values()
                if record.get('state') not in ('DONE', 'DELETED')
                and any(str(p.get('source')) == str(task) for p in record.get('packages', []))]

    def commit_blockers(self, item, live, fresh=False):
        """Task blockers shared by the API and UI; bug reply decisions are independent.
        FRESH: the Commit press - foreign tasks are asked again, not taken from the page's memo."""
        task = int(item['task'])
        reasons = []
        running = getattr(self, 'group_running', None) or {}
        if item.get('in_group') or task in running.get('tasks', []):
            reasons.append(f'задача {task} уже в групповом commit')
        test_of = item.get('test_rebuild') or self.test_rebuilds().get(task)
        if test_of:
            reasons.append(f'#{task} — тестовая пересборка зависимых для #{test_of}: не для коммита')
        if item.get('level') == 'test':
            reasons.append(f'#{task} — тестовая задача (проверка, что сломается): не для коммита')
        rework = item.get('rework') or {}
        if rework.get('status') in ('requested', 'working') and not rebuilt_after(rework, live):
            reasons.append(f'по задаче {task} идёт переделка ({rework.get("status")}): commit заблокирован')
        if not live or live['state'] != 'TESTED':
            reasons.append(f'задача {task} не в состоянии TESTED ({live["state"] if live else "нет в taskoteka"})')
        reasons.extend(self.branch_test_blockers(item, live))
        if live and not test_of and item.get('level') not in ('test', 'removal'):
            reasons.extend(self.foreign_task_blockers(item, live, fresh=fresh))
        return reasons

    def foreign_task_blockers(self, item, live, fresh=False):
        """Another maintainer's open task builds a package of ours in the same branch: committing ours would
        make their work useless (lav 2026-11-12: python3-module-playwright of kuzmaav #435628 was overtaken by
        our crawl4ai #439981). Allowed only by the user's decision: package_busy.py allow NAME --task N.
        Answers are kept 10 minutes for the page; the Commit press itself checks afresh (FRESH)."""
        subtasks = live.get('subtasks') or ''
        names = {name.rsplit('/', 1)[-1] for name in set(re.findall(r'(\S+?)(?:\.git)?=\S+', subtasks)) |
                 set(re.findall(r'(\S+)-[^-\s]+-[^-\s]+\.src\.rpm', subtasks))}
        branch = (live.get('branch') or 'sisyphus').lower()
        memo = self.__dict__.setdefault('_foreign_memo', {})
        reasons = []
        for name in sorted(names):
            key = (name, branch)
            when, found = memo.get(key, (0, None))
            if fresh or found is None or time.time() - when > 600:
                try:
                    found = [r for r in package_busy.foreign([name], branch).get(name, [])
                             if not r.startswith('чужие задачи не проверены')]
                except Exception as error:
                    print(f'foreign tasks of {name}: {type(error).__name__}: {error}', flush=True)
                    found = []
                memo[key] = (time.time(), found)
            reasons.extend(f'{name}: {reason} — не перебивать чужую работу: решение на доске, затем '
                           f'package_busy.py allow {name} --task N' for reason in found)
        return reasons

    def branch_test_blockers(self, item, live):
        """A task is committed only after a passed docker clean and upgrade test of its build in its branch
        (roundcube p10: apt removed the installed roundcube-apache2 on the upgrade; Sisyphus too: lav 2026-11-01,
        dotnet 10.0 #439048 went to commit with failed upgrade tests)."""
        branch = ((live or {}).get('branch') or 'sisyphus').lower()
        if item.get('test_rebuild') or item.get('level') in ('test', 'removal'):
            return []
        reasons = []
        # A package new in the branch has nothing to upgrade from: its clean run is the whole test
        # (wayswitch #439668: Commit was refused for a missing upgrade run of a new package)
        # the same forms as board-card.py new_package(): «NAME -> VER» (a new package card made
        # --from-task), «NAME new -> VER», «NAME (new) -> VER», «NAME VER (new package)»;
        # mermaid-rs-renderer #440747 and matrix-nio #440448 were refused Commit for a missing upgrade run
        new = {entry.split()[0] for entry in item.get('packages') or []
               if isinstance(entry, str) and len(entry.split()) > 1 and (
                   entry.split()[1] == 'new'
                   or re.match(r'\S+ (\((new|new package)\) |new |- )?-> ', entry)
                   or re.match(r'\S+ \S+ \(new package\)', entry))}
        for name, record in self.docker_tests({**item, 'live': live}).items():
            runs = {r.get('mode'): r.get('result') for r in (record or {}).get('runs', [])}
            run = f'BRANCH={branch} TASKS={item["task"]} {settings.stapel_dir()}/bin/package-docker-test.sh {name}'
            upgrade = ('passed', 'skipped', None) if name in new else ('passed', 'skipped')
            if not record or (record.get('branch') or '').lower() != branch or record.get('stale'):
                reasons.append(f'{name}: нет docker-теста обновления в {branch} ({run})')
            elif (record.get('result') != 'passed' or runs.get('upgrade') not in upgrade
                  or runs.get('clean') not in ('passed', 'skipped', None)
                  or (name in new and runs.get('clean') is None)):
                missing = ' — прогона upgrade нет' if 'upgrade' not in runs else ''
                reasons.append(f'{name}: docker-тест в {branch} не пройден{missing} '
                               f'({record.get("details") or record.get("result")}; {run})')
        return reasons

    @staticmethod
    def never_run(reason):
        """branch_test_blockers() reason of a test nobody ran for this build (not a failed one)."""
        return 'нет docker-теста' in reason or 'прогона upgrade нет' in reason

    def missing_docker_tests(self, states=('TESTED', 'EPERM')):
        """[{task, branch, state, package}]: docker tests our TESTED tasks miss for Commit and nobody ran for their
        build; stapel's periodic runner reads them (bin/stapel_data.py, evidence/docker-tests-missing.json)."""
        rows, _ = self.gita_ls()
        live = {row['task']: row for row in rows}
        tests = []
        for item in self.review():
            row = live.get(int(item['task']))
            if not row or row['state'] not in states:
                continue
            for reason in self.branch_test_blockers(item, row):
                if self.never_run(reason):
                    tests.append({'task': row['task'], 'branch': row['branch'].lower(), 'state': row['state'],
                                  'package': reason.split(':', 1)[0]})
        return tests

    def commit(self, task, user=None, message=''):
        listed = {int(item['task']): item for item in self.review()}
        rows, _ = self.gita_ls(force=True)
        live = next((row for row in rows if row['task'] == task), None)
        # our test-only task without a card is shown on the page with Commit too («Карточка не заведена»)
        if task not in listed and not (live and '[test-only]' in live['subtasks']):
            return 400, {'error': f'задачи {task} нет в списке на согласование'}
        item = listed.get(task) or {'task': task, 'packages': re.findall(r'(\S+?)(?:\.git)?=\S+', live['subtasks'])}
        reasons = self.commit_blockers(item, live, fresh=True)
        if reasons:
            return 409, {'error': '\n'.join(reasons), 'reasons': reasons}
        result = subprocess.run(['gita', 'commit', str(task)] + (['-m', message] if message else []),
                                capture_output=True, text=True, timeout=300)
        output = (result.stdout + result.stderr).strip()
        self.event('commit', task, user=user, message=message, rc=result.returncode, output=output[-2000:])
        self.refresh_after_change()
        return (200 if result.returncode == 0 else 500), {'rc': result.returncode, 'output': output}

    def approved_commits(self):
        """Our TESTED test-only task approved by someone else is committed (lav 2026-11-08: «если моё задание получило
        approve от кого-то, то мы его коммитим»; AUTO_COMMIT_APPROVED: no turns it off). Every blocker of the
        Commit button still holds; a blocked or failed try is reported once and not retried until it changes."""
        if not settings.flag('AUTO_COMMIT_APPROVED', True):
            return []
        rows, error = self.gita_ls()
        if error:
            return []
        listed = {int(item['task']): item for item in self.review()}
        tried = self.__dict__.setdefault('approval_tried', {})
        # a branch commit only reaches EPERM (@maint+@tester): for now only Sisyphus test-only tasks
        branches = set(settings.get_list('AUTO_COMMIT_APPROVED_BRANCHES') or ['sisyphus'])
        committed = []
        for row in rows:
            items = row.get('items') or []
            approvers = sorted({name for item in items for name in item.get('approved_by') or [] if name != USER})
            if (row['state'] != 'TESTED' or not row.get('test_only') or row['branch'] not in branches
                    or not approvers or any(item.get('disapproved_by') for item in items)):
                continue
            key = (row['task'], row['try'])
            item = listed.get(row['task']) or {'task': row['task'], 'packages': [i['pkgname'] for i in items]}
            reasons = self.commit_blockers(item, row)
            outcome = tuple(reasons) or 'commit'
            if tried.get(key) == outcome or tried.get(key) == 'failed':
                continue
            tried[key] = outcome
            if reasons:
                print(f'auto-commit #{row["task"]} (approved by {", ".join(approvers)}) blocked: '
                      + '; '.join(reasons), flush=True)
                continue
            code, result = self.commit(row['task'], user=f'auto-approve:{",".join(approvers)}',
                                       message=f'approved by {", ".join(approvers)}' if row['branch'] != 'sisyphus' else '')
            print(f'auto-commit #{row["task"]} (approved by {", ".join(approvers)}): {code} '
                  f'{(result.get("output") or result.get("error") or "")[-300:]}', flush=True)
            if code == 200:
                committed.append(row['task'])
            else:
                tried[key] = 'failed'
        return committed

    def group_commit(self, tasks, message, user=None):
        """Selected TESTED review tasks -> one new task with all their subtasks, committed at once:
        gita new BRANCH; gita merge NEW from TASK... (gear tags, src.rpm re-uploaded, del, copy); gita commit NEW.
        The checks answer at once; the work runs in the background and is shown in «В работе» (board-agents.py,
        kind commit) until it ends, the result goes to the event log and the cards."""
        tasks = sorted(set(tasks))
        if len(tasks) < 2:
            return 400, {'error': 'отметьте хотя бы две задачи'}
        listed = {int(item['task']): item for item in self.review()}
        rows, _ = self.gita_ls(force=True)
        by_task = {row['task']: row for row in rows}
        branches = set()
        reasons = []
        for task in tasks:
            if task not in listed:
                reasons.append(f'задачи {task} нет в списке на согласование')
                continue
            live = by_task.get(task)
            reasons.extend(f'#{task}: {reason}' for reason in self.commit_blockers(listed[task], live))
            if live:
                branches.add(live['branch'])
        if len(branches) > 1:
            reasons.append('задачи из разных веток: ' + ', '.join(sorted(branches)))
        if getattr(self, 'group_busy', None):
            reasons.append(f'уже идёт Commit одной задачей ({self.group_busy})')
        if reasons:
            return 409, {'error': '\n'.join(reasons), 'reasons': reasons}
        branch = branches.pop()
        packages = sorted({name for task in tasks for name in listed[task].get('packages') or []}) \
            or [f'#{task}' for task in tasks]
        ident = f"commit-{'-'.join(str(task) for task in tasks)}"[:80]
        self.group_busy = ', '.join(f'#{task}' for task in tasks)
        self.group_running = {'tasks': tasks, 'new': None, 'step': 'создаю задачу'}
        agents = [sys.executable, str(ROOT / 'bin/board-agents.py')]
        subprocess.run(agents + ['start', ident, '--kind', 'commit', '--force', '--description',
                                 f'Commit одной задачей: {self.group_busy}'] + sum((['--package', name] for name in packages), []),
                       capture_output=True, text=True, timeout=60)

        def work():
            log = []

            def step(command):
                result = subprocess.run(command, capture_output=True, text=True, timeout=1800)
                log.append('$ ' + ' '.join(command) + '\n' + (result.stdout + result.stderr).strip())
                return result

            new, rc = None, 1
            try:
                created = step(['gita', 'new', branch])
                match = re.search(r'^\s*(\d{5,})\s*$', created.stdout, re.M)
                if not created.returncode and match:
                    new = int(match[1])
                    self.group_running.update(new=new, step='переношу подзадачи')
                    subprocess.run(agents + ['note', ident, f'задача #{new}: переношу подзадачи'],
                                   capture_output=True, timeout=60)
                    rc = step(['gita', 'merge', str(new), 'from'] + [str(task) for task in tasks]).returncode
                    if not rc:
                        self.group_running.update(step='commit')
                        subprocess.run(agents + ['note', ident, f'задача #{new}: commit'], capture_output=True, timeout=60)
                        rc = step(['gita', 'commit', str(new)] + (['-m', message] if message else [])).returncode
            except Exception as error:
                log.append(f'{type(error).__name__}: {error}')
            finally:
                output = '\n\n'.join(log)
                self.event('group-commit', new, tasks=tasks, message=message, user=user, rc=rc, output=output[-3000:])
                subprocess.run(agents + ['done', ident], capture_output=True, timeout=60)
                self.group_busy = None
                self.group_running = None
                self.refresh_after_change()

        threading.Thread(target=work, daemon=True).start()
        return 202, {'started': True, 'tasks': tasks}

    def rework_executions(self):
        """{task: where its latest rework request is}: the card says «в очереди 12-я из 30» instead of a bare
        «запрошена» while the request waits for a worker (the user, 2026-10-28)."""
        result = {}
        try:
            with board_ledger.snapshot(self.directory) as view:
                queue = [r['id'] for r in board_ledger.queued(view)]
                jobs = {r['id']: r for r in view.jobs()}
                for row in sorted(view.events(), key=lambda r: r['line']):
                    event = row.get('event') or {}
                    if event.get('kind') != 'rework' or not str(event.get('task') or '').isdigit():
                        continue
                    job = row['jobs'][-1] if row.get('jobs') else None
                    info = {'state': row['state'], 'reason': row.get('reason'), 'job': job,
                            'decision': row.get('decision_id'), 'line': row['line']}
                    if job in queue:
                        info.update(position=queue.index(job) + 1, total=len(queue))
                    elif job and (jobs.get(job) or {}).get('state') in board_ledger.ACTIVE and row['state'] == 'running':
                        info['working'] = True
                    result[int(event['task'])] = info
        except (OSError, ValueError, KeyError):
            pass
        return result

    @staticmethod
    def waited_task(item):
        """(task, option) a question waits to be committed: --until-done, or an option «Закоммитил #N ...»."""
        if item.get('until_done'):
            return int(item['until_done']), item.get('done_option') or (item.get('options') or ['задача закоммичена'])[0]
        for option in item.get('options') or []:
            if match := re.match(r'\s*[Зз]акоммитил[аи]?\s+#?(\d{5,})', option):
                return int(match[1]), option
        return None

    def answer_done_waits(self, state=None):
        """Answer the open questions waiting for a girar task once it is DONE (every 2 minutes)."""
        state = state or (lambda task: (task_info(task) or {}).get('state'))
        try:
            decisions = json.loads((self.directory / 'review-board.json').read_text()).get('decisions', [])
        except (OSError, ValueError):
            return []
        answered = []
        for item in decisions:
            waited = not item.get('answer') and self.waited_task(item)
            if waited and state(waited[0]) == 'DONE':
                code, _ = self.answer_decision(item['id'], waited[1], f'задача #{waited[0]} закоммичена (DONE)',
                                               user='auto:task-done')
                if code == 200:
                    answered.append(item['id'])
        return answered

    def answer_decision(self, ident, answer, text, user=None):
        """User's answer to a "decision required" question: stored in review-board.json, logged as an event."""
        path = self.directory / 'review-board.json'
        with locked(path, {'tasks': []}) as board:
            item = next((d for d in board.get('decisions', []) if d.get('id') == ident), None)
            if not item:
                result = 404, {'error': f'вопроса {ident} нет'}
            elif item.get('answer'):
                result = 409, {'error': 'на вопрос уже ответили'}
            else:
                result = None
                stamp = datetime.now(timezone.utc).isoformat(timespec='seconds')
                item.update(answer=answer, answer_text=text, answered_by=user, answered_at=stamp)
        if result:
            return result
        for name in item.get('packages', []):
            with open(HISTORY / f'{name}.md', 'a') as stream:
                stream.write(f"- Решение пользователя{' ' + user if user else ''} ({stamp[:16].replace('T', ' ')} UTC) "
                             f"на «{item.get('title', ident)}»: {answer}" + (f" — {' '.join(text.split())}" if text else '') + "\n")
        return 200, self.event('decision', item.get('task'), id=ident, title=item.get('title'), answer=answer,
                               text=text, packages=item.get('packages', []), user=user)

    def branches(self, force=False):
        """Rows of the branches page (RDB, specs, taskoteka), refreshed in the background every 10 min."""
        cached = getattr(self, 'branch_cache', None)
        if force or not cached or time.time() - cached[0] > 600:
            if not getattr(self, 'branch_busy', False):
                self.branch_busy = True

                def stage(text):  # shown on the page while the data is collected
                    done = self.branch_stages[-1] if self.branch_stages else None
                    if done:
                        done['took'] = round(time.time() - done['at'], 1)
                    if text:
                        self.branch_stages.append({'text': text, 'at': time.time()})

                def work():
                    try:
                        host_env.refresh()  # gitery tags over ssh: a restarted service has no login agent yet
                        stage('задачи girar (taskoteka)')
                        rows, _ = self.gita_ls(force=True)
                        committed = self.committed_tasks(rows)
                        stage('отслеживаемые пакеты: версии Sisyphus и веток (RDB, списки веток), спеки, changelog')
                        self.branch_cache = (time.time(), BRANCH.rows(self.directory, rows, committed))
                        stage('задачи веток: какой релиз Сизифа несут (теги gitery)')
                        self.branch_links = {r['task']: r for r in BRANCH.links(rows)}  # copies vs Sisyphus
                        stage('пачки: многопакетные задачи Сизифа')
                        self.branch_batches = BRANCH.batches(self.directory, rows, committed)  # multi-package tasks
                        stage(None)
                    except Exception as error:  # keep the old table, show the error
                        self.branch_error = str(error)
                    finally:
                        self.branch_busy = False
                self.branch_stages = []
                thread = threading.Thread(target=work, daemon=True)
                thread.start()
                if not cached:
                    thread.join(timeout=3)  # the page polls and shows the stages meanwhile
        cached = getattr(self, 'branch_cache', None)
        rows_ls, _ = self.gita_ls()
        live = {row['task']: row for row in rows_ls}
        sent = []
        try:
            for line in (self.directory / 'review-events.jsonl').read_text().splitlines():
                event = json.loads(line)
                if event.get('kind') == 'branch-send' and event.get('task'):
                    row = live.get(int(event['task']))
                    state = row['state'] if row else (self.task_info(int(event['task'])).get('state') or '?')
                    sent.append({'task': event['task'], 'branch': event.get('branch'), 'packages': event.get('packages', []),
                                 'message': event.get('message'), 'at': event.get('at'), 'user': event.get('user'),
                                 'state': state, 'try': row['try'] if row else ''})
        except (OSError, ValueError):
            pass
        seen = {int(x['task']) for x in sent}
        for row in rows_ls:  # branch tasks created elsewhere (by hand, older rounds)
            if row['branch'] != 'sisyphus' and row['task'] not in seen:
                sent.append({'task': row['task'], 'branch': row['branch'],
                             'packages': [a or b or c for a, b, c in re.findall(
                                 r'(\S+?)(?:\.git)?=\S+|\((delete \S+)\)|(copy \S+)', row['subtasks'])],
                             'message': None, 'at': None, 'user': None, 'state': row['state'], 'try': row['try'],
                             'subtasks': row['subtasks']})
        links = getattr(self, 'branch_links', {})
        for x in sent:
            x['links'] = links.get(int(x['task']))
        sent.sort(key=lambda x: -int(x['task']))
        return {'rows': cached[1] if cached else [], 'sent': sent, 'allowed': {a: sorted(v) for a, v in ALLOWED.items()}, 'busy': getattr(self, 'branch_busy', False),
                'stages': [{'text': x['text'], 'took': x.get('took'), 'running': round(time.time() - x['at'], 1)}
                           for x in getattr(self, 'branch_stages', [])],
                'updated': datetime.fromtimestamp(cached[0]).strftime('%H:%M:%S') if cached else '',
                'error': getattr(self, 'branch_error', None), 'branches': BRANCH.BRANCHES,
                'batches': getattr(self, 'branch_batches', [])}

    def committed_tasks(self, rows):
        """Card tasks that went to Sisyphus: commit started (no [test-only]) or gone from taskoteka."""
        live = {row['task']: row for row in rows}
        return {int(card['task']) for card in self.review()
                if int(card['task']) not in live or '[test-only]' not in live[int(card['task'])]['subtasks']}

    def branch_check(self, branch, names):
        """Unmet build/runtime deps of NAMES in BRANCH (branch-watch.py check; cached there for 10 min)."""
        if branch not in BRANCH.BRANCHES or not names:
            return 400, {'error': 'нужны ветка и пакеты'}
        cached = getattr(self, 'branch_cache', None)
        data = {row['name']: row for row in cached[1]} if cached else None
        if data and any(name not in data for name in names):
            data = None
        rows = self.gita_ls()[0] if not data else []
        try:
            result = BRANCH.check(self.directory, branch, names, rows, self.committed_tasks(rows) if rows else set(), data)
        except Exception as error:
            return 500, {'error': f'{type(error).__name__}: {error}'}
        return 200, {**result, 'text': BRANCH.format_check(result)}

    def branch_send(self, branch, names, message, user=None, copies=(), deletes=(), allow_foreign=False):
        if branch not in BRANCH.BRANCHES or not names or not message:
            return 400, {'error': 'нужны ветка, пакеты и причина (-m)'}
        rows, _ = self.gita_ls(force=True)
        rc, new, log = BRANCH.send(self.directory, branch, names, message, rows, self.committed_tasks(rows),
                                   extra_copies=copies, commit=True, deletes=deletes, allow_foreign=allow_foreign)
        output = '\n\n'.join(log)
        self.event('branch-send', new, branch=branch, packages=list(copies) + names + [f'delete {d}' for d in deletes],
                   message=message, user=user, rc=rc, output=output[-3000:], copies=list(copies))
        for name in list(names) + list(deletes):
            with open(HISTORY / f'{name}.md', 'a') as stream:
                stream.write(f"- В ветку {branch}{' (' + user + ')' if user else ''}: "
                             f"{'задача ' + str(new) if new else 'ошибка'} rc={rc}, причина: {message}\n")
        self.refresh_after_change()
        self.branch_cache = None
        return (200 if not rc else 500), {'rc': rc, 'task': new, 'output': output}

    def branch_watch(self, name, action):
        path = self.directory / 'branch-watch.json'
        try:
            watch = json.loads(path.read_text())
        except (OSError, ValueError):
            watch = {}
        for key in ('packages', 'excluded'):
            watch.setdefault(key, [])
            if name in watch[key]:
                watch[key].remove(name)
        watch['packages' if action == 'add' else 'excluded'].append(name)
        path.write_text(json.dumps(watch, indent=2, ensure_ascii=False) + '\n')
        self.branch_cache = None
        return 200, {'ok': True}

    def cleanup_group(self, new, tasks, by_task):
        """The group task reached DONE: a command job removes its member test-only tasks still in taskoteka (once)."""
        if new in self.cleaning:
            return
        self.cleaning.add(new)
        members = [task for task in tasks if task in by_task and by_task[task]['state'] in ALLOWED['rm']]
        if members:
            self.external('group-cleanup', new, tasks=members)
        else:  # nothing left to remove: recorded as before, so it is not looked at again
            self.event('group-cleanup', new, tasks=tasks, output='')

    def refresh_after_change(self):
        """girar answers `task ls` from a cache for a moment after rm/commit/run: wait, then reread."""
        time.sleep(3)
        self.gita_ls(force=True)

    def action(self, task, action, message, user=None):
        """run / commit / rm / cancel for any own task from taskoteka (the second list)."""
        if action == 'commit' and task in self.test_rebuilds():
            return 400, {'error': f'#{task} — тестовая пересборка зависимых для #{self.test_rebuilds()[task]}: не для коммита'}
        if action == 'commit' and any(int(c['task']) == task and c.get('level') == 'test' for c in self.review()):
            return 400, {'error': f'#{task} — тестовая задача: не для коммита'}
        rows, _ = self.gita_ls(force=True)
        live = next((row for row in rows if row['task'] == task), None)
        if not live:
            return 400, {'error': f'задачи {task} нет в taskoteka'}
        if live['state'] not in ALLOWED[action]:
            return 409, {'error': f'{action} недоступен в состоянии {live["state"]}'}
        command = ['gita', action, str(task)] + (['-m', message] if message and action in ('run', 'commit') else [])
        result = subprocess.run(command, capture_output=True, text=True, timeout=300)
        output = (result.stdout + result.stderr).strip()
        self.event(action, task, user=user, message=message, rc=result.returncode, output=output[-2000:])
        self.refresh_after_change()
        return (200 if result.returncode == 0 else 500), {'rc': result.returncode, 'output': output}

    def task_info_quick(self, task):
        """task_info without waiting: what the cache has (even stale) now; missing or stale tasks are fetched by one
        background thread, so the queue of hundreds of tasks answers at once after a restart."""
        has, data, fresh, failing = cache.status('taskoteka-task', int(task))
        if not fresh and not failing:
            with PREFETCH_LOCK:
                self.prefetch_tasks = getattr(self, 'prefetch_tasks', set()) | {int(task)}
                start = not getattr(self, 'prefetching', False)
                self.prefetching = True
            if start:
                threading.Thread(target=self.prefetch_task_infos, daemon=True).start()
        if not has or not data:
            return {}
        return {'owner': data.get('owner'), 'state': data.get('state'), 'created': (data.get('created') or '')[:10],
                'updated': (data.get('build_time') or data.get('created') or '')[:10]}

    def prefetch_task_infos(self):
        while True:
            with PREFETCH_LOCK:
                if not self.prefetch_tasks:
                    self.prefetching = False
                    return
                task = self.prefetch_tasks.pop()
            task_info(task)  # girar_tasks: fetches and caches the record

    def task_info(self, task):
        """Owner, state and dates of a girar task (girar_tasks.task_info, cached a minute)."""
        data = task_info(task)
        # taskoteka 'updated' is its own indexing time; girar's task time is build_time (or created)
        return {'owner': data.get('owner'), 'state': data.get('state'), 'created': (data.get('created') or '')[:10],
                'updated': (data.get('build_time') or data.get('created') or '')[:10]} if data else {}

    @staticmethod
    def older(left, right):
        """True when version LEFT is older than RIGHT (rpmvercmp)."""
        if not left or not right or left == right:
            return False
        try:
            out = subprocess.run(['rpmvercmp', left, right], capture_output=True, text=True, timeout=10).stdout
            return int(out.strip()) < 0
        except (OSError, ValueError, subprocess.SubprocessError):
            return False

    def open_tasks(self, name, current, target):
        """All open Sisyphus tasks of the package with their version; stale = older than Sisyphus or the target."""
        try:
            data = json.loads((self.directory / 'evidence/tasks' / f'{name}.json').read_text())
        except (OSError, ValueError):
            return []
        result = []
        for task in data.get('tasks', []):
            if task.get('task_repo') != 'sisyphus' or task.get('task_state') in ('DONE', 'DELETED', 'CANCELLED'):
                continue
            for sub in task.get('subtasks', []):
                package = (sub.get('subtask_srpm_name') or sub.get('subtask_package') or
                           Path(sub.get('subtask_dir', '')).name.removesuffix('.git'))
                evr = sub.get('subtask_srpm_evr') or sub.get('subtask_tag_name') or ''
                if package != name or not evr:
                    continue
                version = evr.rsplit('-', 1)[0]
                stale = 'старее Sisyphus' if self.older(version, current) else 'старее цели' if self.older(version, target) else ''
                result.append({'task': task['task_id'], 'state': task.get('task_state'), 'owner': task.get('task_owner'),
                               'evr': evr, 'stale': stale})
        return result

    def refresh_manifest(self, force=False):
        """Daily manifest refresh after the nightly Sisyphus publication (queue-refresh.py)."""
        if getattr(self, 'refreshing', False):
            return
        state = REFRESH.load_state(self.directory)
        if not force and not REFRESH.due(state):
            return
        self.refreshing = True

        def work():
            try:
                rc = REFRESH.refresh(self.directory)
                print(f'manifest refresh: rc={rc}', flush=True)
            except Exception as error:
                print(f'manifest refresh: {error}', flush=True)
            finally:
                self.refreshing = False
        threading.Thread(target=work, daemon=True).start()

    def sync_queue(self):
        try:
            from board_store import archive_completed
            archive_completed(self.directory)
            changed = SYNC.sync(self.directory)
            if changed:  # SYNC.sync has re-rendered the inventory
                print('queue sync: ' + '; '.join(changed), flush=True)
        except Exception as error:
            print(f'queue sync: {error}', flush=True)

    def queue(self):
        """Update queue from the manifest inventory, grouped by status (left column)."""
        if self.watchers and time.time() - self.sync_at > SYNC_EVERY:  # record published/committed tasks in the queue
            self.sync_at = time.time()
            threading.Thread(target=self.sync_queue, daemon=True).start()
            self.refresh_manifest()
        try:
            rows = json.loads((self.directory / 'inventory.json').read_text())['packages']
        except (OSError, ValueError, KeyError):
            return {'groups': [], 'error': 'нет inventory.json'}
        execution = self.directory / 'evidence/execution'
        items = []
        ftbfs = self.ftbfs()
        for row in rows:
            if row.get('update_for') and not row.get('mentee_requested') and row.get('status') in ('held', 'ready'):
                continue  # mentees' packages wait on the «Подопечные» page until «Обновить»
            stage = None
            if row.get('status') == 'in-progress':
                try:
                    stage = json.loads((execution / f"{row['name']}.json").read_text()).get('stage')
                except (OSError, ValueError):
                    pass
            build = row.get('build') or {}
            items.append({'name': row['name'], 'status': row.get('status'), 'current': row.get('current_version'),
                          'target': row.get('target_version'), 'category': row.get('category'),
                          'task': row.get('existing_task') or build.get('task'), 'stage': stage,
                          'level': (row.get('execution') or {}).get('review_level') or build.get('review_level'),
                          'reason': row.get('reason') or row.get('current_error') if row.get('status') in ('held', 'blocked', 'needs-disambiguation', 'current-version-unavailable') else None,
                          'history': (HISTORY / f"{row['name']}.md").is_file(), 'newer': row.get('newer_upstream'),
                          'ftbfs': ftbfs.get(row['name']), 'for': row.get('update_for'),
                          # «Ложная версия»: a watcher target can be recorded as false (watch-mismatches)
                          'watch_url': (row.get('target_urls') or [''])[0] if row.get('target_source') == 'watcher' else None,
                          'mismatches': [{key: m.get(key) for key in ('version', 'candidate_url', 'source', 'reason', 'reported')}
                                         for m in row.get('mismatches') or []]})
            items[-1]['tasks'] = self.open_tasks(row['name'], row.get('current_version'), row.get('target_version'))
            if items[-1]['task']:
                try:
                    items[-1]['taskinfo'] = self.task_info_quick(int(items[-1]['task']))
                except ValueError:
                    pass
        # an open build order takes the package out of «готовы к сборке» etc. into «в работе» at once
        # (the queue itself changes only when the agent sends the task: queue-sync-tasks.py -> tested)
        orders = {}
        for entry in self.orders():
            if entry.get('status') in self.ORDER_OPEN + ('waiting', 'needs-user'):
                orders[entry['package']] = entry
        for item in items:
            entry = orders.get(item['name'])
            if entry and item['status'] not in ('tested', 'done', 'up-to-date'):
                item['order'] = {'id': entry['id'], 'status': entry['status'], 'note': entry.get('note')}
                # a waiting order (the agent stopped on an intervention) is still work in progress
                if entry['status'] in self.ORDER_OPEN + ('waiting',):
                    item['status'] = 'in-progress'
                    item['stage'] = item.get('stage') or f"заказ #{entry['id']}"
        order = ['in-progress', 'ready', 'built', 'needs-review', 'pending', 'tested', 'needs-disambiguation',
                 'current-version-unavailable', 'blocked', 'held', 'done', 'up-to-date', 'ignored']
        groups = {}
        for item in items:
            groups.setdefault(item['status'], []).append(item)
        def key(item):  # tasks: newest first (API 'updated' is the cache time, not the task's); rest by name
            return (-int((item.get('taskinfo') or {}).get('created', '').replace('-', '') or 0), item['name'])
        state = REFRESH.load_state(self.directory)
        # done: tasks of the last DONE_DAYS days, the newest DONE_SHOWN of them; older ones are only counted
        recent = (datetime.now() - timedelta(days=DONE_DAYS)).strftime('%Y-%m-%d')
        limit = lambda status, rows: [item for item in rows if ((item.get('taskinfo') or {}).get('updated') or '') >= recent
                                      ][:DONE_SHOWN] if status == 'done' else rows
        return {'groups': [{'status': status, 'items': limit(status, sorted(groups[status], key=key)),
                            'hidden': len(groups[status]) - len(limit(status, groups[status])),
                            'days': DONE_DAYS, 'max': DONE_SHOWN}
                           for status in sorted(groups, key=lambda st: order.index(st) if st in order else 99)],
                'refresh': {'last_success': state.get('last_success'), 'error': state.get('error'),
                            'skipped': state.get('skipped') or [],
                            'running': getattr(self, 'refreshing', False) or state.get('running', False)}}

    # top level only: bundled/vendored trees carry their own *.patch files
    # vendored dependencies (.gear/predownloaded-*: node_modules, composer vendor) are sources, not packaging
    # what the Diff shows: spec, patches and the gear control files; vendored trees (.gear/vendor, predownloaded)
    # and source imports are only listed
    PACKAGING_PATHS = [':(glob)*.spec', ':(glob)*.patch', ':(glob)*.diff', ':(glob)patches/**',
                       ':(glob).gear/rules', ':(glob).gear/tags/list', ':(glob).gear/upstream/*', ':(glob).gear/*hook*',
                       ':(glob).gear/*.patch', ':(glob).gear/*.diff', ':(glob).gear/*.spec']
    DIFF_MAX_LINES = 3000  # a bigger packaging change of one commit: --stat only
    # a source commit outside these is shown in full when small (a patch kept as a commit); an import is listed
    VENDORED = [':(exclude,glob).gear/predownloaded*/**', ':(exclude,glob)**/vendor/**', ':(exclude,glob)**/node_modules/**']
    # a new upstream tarball put in by the utils (rpmgs/rpmrb): an import however small, never a patch
    SOURCE_IMPORT = re.compile(r'just import .* with rpmgs script', re.I)

    def release_diff(self, directory, name, label, tag, since=None):
        """Parts for one package: the list of the release's commits (since the Sisyphus base, or since the tag
        SINCE - the release a branch has now), then the diff of every commit that changes packaging (spec,
        .gear, patches) or, in a small commit, the sources themselves; source imports are only listed."""
        def git(*args):
            result = subprocess.run(['git', '-C', directory, *args], capture_output=True, text=True,
                                    errors='replace', timeout=120)
            return result.stdout.strip() if not result.returncode else ''
        def changed_lines(*args):
            return sum(int(n) for n in re.findall(r'(\d+) (?:insertion|deletion)', git(args[0], '--shortstat', *args[1:])))
        head = git('rev-parse', tag + '^{commit}')
        if not head:
            return [f'### {name} {label}\nнет коммита {tag}']
        # base: the previous release tag (NAME-less EVR tag before this one), else the gear/sisyphus fork point
        previous = since if since and git('rev-parse', '-q', '--verify', since + '^{commit}') else \
            git('describe', '--tags', '--abbrev=0', '--match', '*-alt*', head + '^')
        base = git('rev-parse', previous + '^{commit}') if previous else ''
        if not base:
            base = git('merge-base', head, 'refs/remotes/gear/sisyphus')
            base = '' if base == head else base
        # first parent only: an upstream merge is one line, not its thousands of commits
        commits = git('log', '--first-parent', '--format=%H %h %an%x09%s', f'{base}..{head}' if base else '-1',
                      *([] if base else [head])).splitlines()
        rules = subprocess.run(['git', '-C', directory, 'show', f'{head}:.gear/rules'], capture_output=True,
                               text=True).stdout
        paths = self.PACKAGING_PATHS + re.findall(r'^spec:\s*(\S+)', rules, re.M)  # spec in a subdir (upstream git)
        listing, parts, upstream = [], [], ''
        for line in commits:
            full, short, rest = line.split(' ', 2)
            author, _, subject = rest.partition('\t')
            merge = len(git('rev-list', '--parents', '-n1', full).split()) > 2
            packaging = '' if merge else git('show', '--format=', '--name-only', full, '--', *paths)
            if not merge and not packaging:  # a change of the sources themselves (upstream git): that is the patch
                small = not self.SOURCE_IMPORT.match(subject) and \
                    changed_lines('show', '--format=', full, '--', '.', *self.VENDORED) <= self.DIFF_MAX_LINES
                show = small and git('show', '--stat', '--patch', '--format=%h %an %ad%n%n%B', full, '--', '.', *self.VENDORED)
                small = show and show.count('\n') <= self.DIFF_MAX_LINES
                listing.append(f"{short} {subject} ({author})" + ('  [исходники, diff ниже]' if small else
                               f"  [импорт исходников или вендоринг ({git('show', '--format=', '--shortstat', full)}), diff не показан]"))
                if small:
                    parts.append(f'### {name}: {short} {subject}\n{show}')
                continue
            if merge and not upstream:  # the upstream release merged in: what ALT keeps on top of it is shown below
                upstream = git('describe', '--tags', '--exact-match', full + '^2')
            listing.append(f"{short} {subject} ({author})" + ('' if packaging else '  [слияние upstream, diff не показан]'))
            if packaging:
                show = git('show', '--first-parent', '--stat', '--patch', '--format=%h %an %ad%n%n%B', full, '--', *paths)
                if show.count('\n') > self.DIFF_MAX_LINES:
                    show = git('show', '--first-parent', '--stat', '--format=%h %an %ad%n%n%B', full, '--', *paths) \
                        + f'\n\n[изменения больше {self.DIFF_MAX_LINES} строк: показана только статистика]'
                parts.append(f'### {name}: {short} {subject}\n{show}')
        # sources archived from another ref (`tar: @version@:.`): the branch keeps only spec and patches,
        # the merged upstream tag is just history and a tree diff against it is no patch at all
        from_ref = re.search(r'^(?:tar|zip)[.\w]*:\s*(?!\.:)[^\s:]+:', rules, re.M)
        if upstream and not from_ref:  # all patches of the package: the sources at the release against the merged upstream tag
            others = [':(exclude)' + x[len(':(glob)'):] if x.startswith(':(glob)') else ':(exclude)' + x for x in paths]
            others += [':(exclude).gear-rules', ':(exclude,glob).gear/**']
            spec = (upstream, head, '--', '.', *others, *self.VENDORED)
            # size first: a package dropping bundled data deletes millions of lines, a full patch would time out
            size = changed_lines('diff', *spec)
            delta = git('diff', '--stat', '--patch', *spec) if size <= self.DIFF_MAX_LINES else ''
            if size > self.DIFF_MAX_LINES or delta.count('\n') > self.DIFF_MAX_LINES:
                delta = git('diff', '--stat', *spec) \
                    + f'\n\n[изменения больше {self.DIFF_MAX_LINES} строк: показана только статистика]'
            if delta:
                parts.insert(0, f'### {name}: все изменения ALT относительно {upstream} (без spec и .gear)\n{delta}')
        title = (f'### {name} {label}\nКоммиты релиза' + (f' после {previous or base[:9]}' if base else '')
                 + f' · {len(commits)}:\n')
        return [title + '\n'.join(listing)] + parts[::-1]  # diffs oldest first, like the release was made

    # FTBFS comes from beehive (git.altlinux.org); the cache only keeps what was fetched
    BEEHIVE_STATS = 'https://git.altlinux.org/beehive/stats/Sisyphus-x86_64/'
    BEEHIVE_LOGS = 'https://git.altlinux.org/beehive/logs/Sisyphus/{arch}/latest/error/'
    FTBFS_ARCHES = ('x86_64', 'i586')
    FTBFS_CACHE = Path.home() / '.cache/alt-packaging-agents/beehive'

    def ftbfs_requests(self):
        try:
            return json.loads((self.directory / 'evidence/ftbfs-fix.json').read_text())
        except (OSError, ValueError):
            return {}

    # FTBFS excerpt: the first specific errors, not the last generic «make: *** Error 1» / «Bad exit status»
    LOG_SPECIFIC = re.compile(r'(?i)\berror\b\s*[:\]]|fatal error|undefined reference|no such file|not found|\bFAILED\b|'
                              r'^\s*\w*(Error|Exception):|unpackaged|installed \(but|unmet|conflicts|but it is not|cannot|'
                              r'\bfail(ed|ure)?\b|time limit|timed out|\bkilled\b|out of memory|bad checksum')
    LOG_GENERIC = re.compile(r'(?i)^\s*(g?make(\[\d+\])?: \*\*\*|ninja: build stopped|error: bad exit status|bad exit status)|'
                             r'^\s*(=+|!+) |^warning:|^-- |license not found|rpmi: |prerequisite .* not found|'
                             r'elapsed|pagefaults|maxresident|^\s*$')

    @staticmethod
    def log_reason(path):
        """The informative part of a beehive error log: the first specific error lines (compiler/linker
        «error:», failed tests, missing files, unpackaged) before 'hsh-rebuild ... failed', then the
        failed stage (%build/%check/%install)."""
        try:
            with open(path, 'rb') as stream:
                stream.seek(0, 2)
                stream.seek(max(0, stream.tell() - 262144))
                lines = stream.read().decode(errors='replace').splitlines()
        except OSError:
            return ''
        end = next((i for i in range(len(lines) - 1, -1, -1) if 'hsh-rebuild' in lines[i] and 'failed' in lines[i]), len(lines))
        window = lines[max(0, end - 3000):end]
        picked, seen = [], set()
        for line in window:
            if Board.LOG_SPECIFIC.search(line) and not Board.LOG_GENERIC.search(line):
                short = line[:300] + ('…' if len(line) > 300 else '')
                if short not in seen:
                    seen.add(short)
                    picked.append(short)
        stage = next((line.strip() for line in reversed(window) if 'Bad exit status' in line), '')
        if not picked:
            picked = [line[:300] for line in window if not Board.LOG_GENERIC.search(line)][-15:]
        picked = picked[:12]
        return '\n'.join(picked + ([stage] if stage and not any(stage in line for line in picked) else []))[:3000]

    def cached_get(self, url, path, namespace='beehive', force=False):
        """URL into PATH through bin/cache.py (NAMESPACE TTL, failure backoff); the path or None."""
        try:
            cache.cached(namespace, url, lambda: eget_text(url), path=path, text=True, refresh=force)
        except cache.Unavailable as error:
            print(f'beehive: {error}', flush=True)
        return path if path.exists() else None

    def ftbfs_fetch(self, force=False):
        """Refresh stats and error-log listings from beehive (at most hourly unless forced)."""
        for name in ('ftbfs-joined', 'ftbfs-since'):
            self.cached_get(self.BEEHIVE_STATS + name, self.FTBFS_CACHE / name, force=force)
        for arch in self.FTBFS_ARCHES:
            self.cached_get(self.BEEHIVE_LOGS.format(arch=arch), self.FTBFS_CACHE / f'error-{arch}.html', force=force)

    def ftbfs_background(self, force=False):
        if getattr(self, 'ftbfs_refreshing', False):
            return
        self.ftbfs_refreshing = True
        def run():
            try:
                self.ftbfs_fetch(force)
                data = self.ftbfs_page(fetch=False)
                for row in data.get('rows', []):  # prefetch logs of the packages that are ours
                    if row['mine']:
                        for arch in row['logs']:
                            self.ftbfs_log_path(arch, row['logs'][arch]['file'])
            finally:
                self.ftbfs_refreshing = False
        threading.Thread(target=run, daemon=True).start()

    def ftbfs_log_path(self, arch, name):
        """A beehive error log (fetched once into the cache: NAME-EVR logs do not change)."""
        if arch not in self.FTBFS_ARCHES or '/' in name or name.startswith('.'):
            return None
        return self.cached_get(self.BEEHIVE_LOGS.format(arch=arch) + urllib.parse.quote(name),
                               self.FTBFS_CACHE / 'logs' / arch / name, 'beehive-log')

    def ftbfs_reason(self, arch, name):
        path = self.ftbfs_log_path(arch, name)
        return self.log_reason(path) if path else ''

    def ftbfs_questions(self):
        """{package: the board question about it}: an open one first, else the latest answer - the FTBFS row
        links to that very question, not to the whole «Требуется решение» (lav 2026-11-13, perl-B-C)."""
        try:
            decisions = json.loads((self.directory / 'review-board.json').read_text()).get('decisions', [])
        except (OSError, ValueError):
            return {}
        result = {}
        for d in decisions:
            item = {'id': d.get('id'), 'title': d.get('title', ''), 'answer': d.get('answer') or '',
                    'answered_at': d.get('answered_at') or '', 'at': d.get('at') or ''}
            for name in d.get('packages') or []:
                known = result.get(name)
                if not known or (known['answer'] and (not item['answer'] or item['answered_at'] > known['answered_at'])):
                    result[name] = item
        return result

    def ftbfs_page(self, fetch=True):
        """Sisyphus FTBFS from beehive (cached locally), with error logs per arch."""
        base = self.FTBFS_CACHE
        if fetch:
            # the stats AND the error-log listings: scripts/ftbfs-list.sh keeps the stats fresh on its own, and
            # checking only them left the listings a day old (new failures shown without logs)
            states = [cache.status('beehive', url, path=path, text=True) for url, path in
                      [(self.BEEHIVE_STATS + n, base / n) for n in ('ftbfs-joined', 'ftbfs-since')] +
                      [(self.BEEHIVE_LOGS.format(arch=a), base / f'error-{a}.html') for a in self.FTBFS_ARCHES]]
            if not states[0][0] and not states[0][3]:
                self.ftbfs_fetch()
                self.ftbfs_background()  # prefetch our logs
            elif any(not fresh and not failing for _, _, fresh, failing in states):
                self.ftbfs_background()
        try:
            joined = (base / 'ftbfs-joined').read_text(errors='replace').splitlines()
        except OSError as error:
            return {'error': f'нет данных beehive: {error}', 'rows': []}
        since = {}
        try:
            for line in (base / 'ftbfs-since').read_text().splitlines():
                name, _, stamp = line.partition('\t')
                since[name] = datetime.fromtimestamp(int(stamp)).strftime('%Y-%m-%d') if stamp.strip().isdigit() else ''
        except OSError:
            pass
        listed = {}
        for arch in self.FTBFS_ARCHES:
            try:
                html = (base / f'error-{arch}.html').read_text(errors='replace')
            except OSError:
                html = ''
            listed[arch] = {urllib.parse.unquote(href) for href in re.findall(r'href="([^"/?]+)"', html)}
        mine = {MAINTAINER_NICK} | set(UPDATE_ALSO_FOR)
        requests = self.ftbfs_requests()
        questions = self.ftbfs_questions()
        rows_ls, _ = self.gita_ls()
        rows = []
        for line in joined:
            fields = line.split('\t')
            if len(fields) < 4:
                continue
            name, evr, weeks, acl = fields[0], fields[1], fields[2], fields[3].split(',')
            logs = {arch: {'file': f'{name}-{evr}', 'cached': (base / 'logs' / arch / f'{name}-{evr}').exists()}
                    for arch in self.FTBFS_ARCHES if f'{name}-{evr}' in listed[arch]}
            if not logs:  # the stats are x86_64 ones: its log is there even when our copy of the listing is older
                logs = {'x86_64': {'file': f'{name}-{evr}', 'cached': (base / 'logs/x86_64' / f'{name}-{evr}').exists()}}
            reason = ''
            for arch, log in logs.items():
                if log['cached']:
                    path = base / 'logs' / arch / log['file']
                    key = (str(path), path.stat().st_mtime)
                    reasons = self.__dict__.setdefault('reason_cache', {})
                    if key not in reasons:
                        reasons[key] = self.log_reason(path)
                    reason = reasons[key]
                    break
            who = next((nick for nick in acl if nick in mine), None)
            tasks = [{'task': row['task'], 'state': row['state'], 'branch': row['branch']} for row in rows_ls
                     if re.search(rf'(^|\s){re.escape(name)}(\.git)?=', row['subtasks'])]
            rows.append({'name': name, 'evr': evr, 'weeks': int(weeks) if weeks.isdigit() else weeks, 'acl': acl,
                         'reason': reason, 'since': since.get(name, ''), 'logs': logs, 'mine': who,
                         'tasks': tasks, 'request': requests.get(name), 'question': questions.get(name)})
        rows.sort(key=lambda row: (-(row['weeks'] if isinstance(row['weeks'], int) else 0), row['name']))
        stamp = (base / 'ftbfs-joined').stat().st_mtime
        return {'rows': rows, 'branch': 'sisyphus', 'me': MAINTAINER_NICK, 'also': UPDATE_ALSO_FOR, 'asks': self.ftbfs_asks()[::-1][:30],
                'updated': datetime.fromtimestamp(stamp).strftime('%Y-%m-%d %H:%M'),
                'refreshing': getattr(self, 'ftbfs_refreshing', False)}

    def ftbfs_asks(self):
        try:
            return json.loads((self.directory / 'evidence/ftbfs-asks.json').read_text())
        except (OSError, ValueError):
            return []

    def ftbfs_ask(self, text, packages, user):
        """A question to the agent about FTBFS (analysis, common causes): stored, answered by the main session."""
        with locked(self.directory / 'evidence/ftbfs-asks.json', []) as asks:
            ask = {'id': max([a['id'] for a in asks] or [0]) + 1, 'text': text, 'packages': packages[:400],
                   'user': user, 'at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
                   'status': 'requested', 'answer': None}
            asks.append(ask)
        return self.event('ftbfs-ask', None, ask=ask['id'], text=text, packages=len(packages), user=user)

    def ftbfs_fix(self, name, evr, text, user):
        """«Исправить»: send an FTBFS package to the normal update/fix path (event ftbfs-fix)."""
        # the worker has no network to beehive: the failing build logs go with the request, from the local cache
        logs = {arch: str(path) for arch in self.FTBFS_ARCHES
                if (path := self.ftbfs_log_path(arch, f'{name}-{evr}')) and Path(path).is_file()}
        with locked(self.directory / 'evidence/ftbfs-fix.json', {}) as requests:
            requests[name] = {'evr': evr, 'status': 'requested', 'text': text, 'user': user, 'logs': logs,
                              'at': datetime.now(timezone.utc).isoformat(timespec='seconds')}
        with open(HISTORY / f'{name}.md', 'a') as stream:
            stream.write(f"- Исправить FTBFS {evr} (пользователь{' ' + user if user else ''}, "
                         f"{requests[name]['at'][:16].replace('T', ' ')} UTC)" + (f": {' '.join(text.split())}" if text else '') + '\n')
        return self.event('ftbfs-fix', None, package=name, evr=evr, text=text, user=user, logs=logs)

    MENTEES = settings.mentees_file()

    def mentees(self):
        try:
            return json.loads(self.MENTEES.read_text()).get('mentees', [])
        except (OSError, ValueError):
            return []

    def set_mentee(self, nick, action):
        names = self.mentees()
        names = sorted(set(names) | {nick}) if action == 'add' else [n for n in names if n != nick]
        self.MENTEES.parent.mkdir(parents=True, exist_ok=True)
        self.MENTEES.write_text(json.dumps({'mentees': names}, indent=2, ensure_ascii=False) + '\n')
        self.mentee_cache = None
        return names

    def mentee_review(self, task):
        try:
            return json.loads((self.directory / 'evidence/mentee-reviews' / f'{task}.json').read_text())
        except (OSError, ValueError):
            return None

    def mentee_tasks(self, force=False):
        """Tasks of the mentees (taskoteka, girar_tasks.full_tasks), cached 60 s, as cards."""
        cache = getattr(self, 'mentee_cache', None)
        if not force and cache and time.time() - cache[0] < CACHE_SECONDS:
            return cache[1]
        # Concurrent browser polls (including force) share the refresh already in flight.
        with self.mentee_lock:
            current = getattr(self, 'mentee_cache', None)
            if current and (current is not cache or (not force and time.time() - current[0] < CACHE_SECONDS)):
                return current[1]
            return self._mentee_tasks()

    def _mentee_tasks(self):
        mentees = self.mentees()
        cards, errors = [], []
        # Each full_tasks call already fetches task details concurrently. Do not add
        # the network latency (or timeout) of every maintainer to the page load.
        with ThreadPoolExecutor(max_workers=6) as pool:
            pending = [(nick, pool.submit(full_tasks, nick)) for nick in mentees]
            results = []
            for nick, future in pending:
                try:
                    results.extend(future.result())
                except Exception as error:  # network, API
                    errors.append(f'{nick}: {error or type(error).__name__}')
        for task in results:
            if task.get('state') == 'DONE':
                continue
            subtasks = []
            for number, sub in sorted((task.get('subtasks') or {}).items(), key=lambda kv: int(kv[0])):
                name = sub.get('pkgname') or Path(sub.get('dir') or '').name.removesuffix('.git') or sub.get('package') or ''
                subtasks.append({'id': int(number), 'package': name, 'type': sub.get('type'),
                                 'tag': sub.get('tag_name') or sub.get('srpm') or '', 'dir': sub.get('dir') or '',
                                 'tag_id': sub.get('tag_id') or sub.get('srpm') or sub.get('package') or '',
                                 'approved': sub.get('approved_by') or [], 'disapproved': sub.get('disapproved_by') or []})
            names = [x['package'] for x in subtasks if x['package']]
            # taskoteka 'updated' is its own indexing time; girar's task time is build_time (or created)
            updated = (task.get('build_time') or task.get('created') or '').replace('T', ' ')[:16]
            cards.append({'task': task['taskid'], 'owner': task.get('owner'), 'repo': task.get('repo'),
                          'updated': updated, 'build_time': (task.get('build_time') or '').replace('T', ' ')[:16],
                          'state': task.get('state'), 'try': task.get('try'), 'test_only': task.get('test_only'),
                          'message': (task.get('message') or '').replace('_', ' '), 'subtasks': subtasks,
                          'packages': names, 'rdeps': self.rdeps(names), 'bugs': self.bugs({'packages': names}),
                          'review': (review := self.mentee_review(task['taskid'])),
                          'since_review': self.mentee_since_review(review, task.get('try'), subtasks)})
        cards.sort(key=lambda card: -card['task'])
        result = {'mentees': mentees, 'me': MAINTAINER_NICK, 'tasks': cards, 'errors': errors,
                  'updates': self.mentee_updates(),
                  'updated': datetime.now().strftime('%H:%M:%S')}
        self.mentee_cache = (time.time(), result)
        return result

    @staticmethod
    def mentee_since_review(review, current_try, subtasks):
        """What the mentee re-uploaded after the review: a newer try and the subtasks whose tag changed
        (tags are known for reviews requested since 2026-11-06; older ones compare the try only), else None."""
        if not review or review.get('try') in (None, '') or current_try in (None, ''):
            return None
        tags = review.get('tags') or {}
        now = {str(x['id']): x for x in subtasks}
        changed = [x['package'] or x['tag'] for key, x in now.items() if tags and tags.get(key) != x['tag_id']]
        removed = [key for key in tags if key not in now]
        if int(current_try) == int(review['try']) and not changed and not removed:
            return None
        return {'try_from': review['try'], 'try_to': current_try, 'changed': changed, 'removed': removed,
                'tags_known': bool(tags)}

    def mentee_updates(self):
        """Queue packages updated for other maintainers (update_for): newer upstream, waiting for «Обновить»."""
        try:
            rows = json.loads((self.directory / 'inventory.json').read_text())['packages']
        except (OSError, ValueError, KeyError):
            return []
        return [{'name': row['name'], 'for': row['update_for'], 'current': row.get('current_version'),
                 'target': row.get('target_version'), 'status': row.get('status'), 'reason': row.get('reason'),
                 'task': row.get('existing_task') or (row.get('build') or {}).get('task'),
                 'requested': bool(row.get('mentee_requested'))}
                for row in rows if row.get('update_for') and row.get('target_version')
                and row.get('status') not in ('done', 'up-to-date', 'ignored')]

    def mentee_update(self, name, user):
        """«Обновить»: release the package from the mentee hold (manual override) and re-render the queue."""
        with locked(self.directory / 'manual-overrides.json', {}) as data:
            rows = data.get('packages', data) if isinstance(data, dict) else {}
            if isinstance(rows, dict):
                rows.setdefault(name, {})['mentee_requested'] = True
        subprocess.run([sys.executable, str(ROOT / 'bin/package-update-queue.py'), str(self.directory)],
                       capture_output=True, timeout=600)
        with open(HISTORY / f'{name}.md', 'a') as stream:
            stream.write(f"- Обновить пакет подопечного (пользователь{' ' + user if user else ''}, "
                         f"{datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC)\n")
        self.mentee_cache = None
        return self.event('mentee-update', None, package=name, user=user)

    # build orders: «package + comment» from the Заказы page, the queue («В сборку») or POST /api/orders
    ORDERS = settings.orders_file()
    ORDER_OPEN = ('requested', 'working', 'attached')

    def orders(self):
        try:
            return json.loads(self.ORDERS.read_text())
        except (OSError, ValueError):
            return []

    ORDER_MEANING = {'requested': 'принят, ждёт агента', 'attached': 'добавлен к уже идущей работе над пакетом',
                     'working': 'агент работает', 'sent': 'собран и отправлен в girar (задача task)',
                     'done': 'выполнен (в репозитории или ответ дан)', 'needs-user': 'нужен ответ заказчика (note)',
                     'waiting': 'ждёт внешнего условия — чужой задачи, публикации (note); не брошен',
                     'rejected': 'отклонён (note)', 'planned': 'перенесён в «План на сборку» (plan), работа снята'}

    def order_status(self, order, full=False):
        """An order with the state of its girar task and, once built, where to take the packages."""
        order = dict(order, meaning=self.ORDER_MEANING.get(order.get('status'), ''))
        task = order.get('task')
        if not task:
            return order
        info = task_info(int(task)) or {}
        url = f'https://git.altlinux.org/tasks/{task}/'
        order['girar'] = {'task': int(task), 'state': info.get('state') or 'DONE?', 'try': info.get('try'),
                          'branch': info.get('repo') or info.get('branch'), 'url': url,
                          'subtasks': info.get('subtasks') if isinstance(info.get('subtasks'), str) else ''}
        state = order['girar']['state']
        if state in ('DONE', 'DONE?'):
            order['artifacts'] = {'note': f"в репозитории {order['girar']['branch'] or 'Sisyphus'}: "
                                          f"epm install {order['package']} (после ближайшей выкладки)"}
        elif full or state in ('TESTED', 'EPERM', 'POSTPONED', 'FAILED', 'COMMITTING'):
            rpms = listing(f'{url}build/repo/x86_64/RPMS.task/', r'href="([^"/?]+\.rpm)"')
            if rpms:
                order['artifacts'] = {
                    'install': f'epm install {task}',
                    'apt_repo': f'epm repo add {task}',
                    'repo': f'{url}build/repo/',
                    'rpms': [f'{url}build/repo/x86_64/RPMS.task/{r}' for r in rpms if '-debuginfo-' not in r],
                    'note': 'пакеты задачи до коммита в репозиторий (x86_64 и noarch; другие архитектуры — '
                            'build/repo/ARCH/RPMS.task/)'}
        return order

    def close_built_orders(self):
        """Sent orders whose girar task is DONE become done (board-record.py, history included); the ids."""
        from girar_tasks import task_full
        closed = []
        for order in self.orders():
            task = order.get('task')
            if order.get('status') == 'sent' and task and task_full(int(task)).get('state') == 'DONE':
                result = subprocess.run([sys.executable, str(Path(__file__).with_name('board-record.py')), '--queue',
                                         str(self.directory), 'order', str(order['id']), '--status', 'done',
                                         '--task', str(task), '--note', f'задача #{task} в репозитории (DONE)'],
                                        capture_output=True, text=True)
                if not result.returncode:
                    closed.append(order['id'])
        return closed

    ORPHAN_GRACE = timedelta(minutes=30)  # a fresh order may not have its event or job yet

    def orphaned_orders(self):
        """Open orders nobody works on: no live ledger event of the order, no queued or running job of its package,
        no unanswered question about it. Each is reported once (event order-orphaned for the main session)."""
        live = ('open', 'running', 'waiting-human', 'waiting-gpg', 'repair', 'session')
        with board_ledger.snapshot(self.directory) as view:
            events = {(row['event'].get('id')) for row in view.events()
                      if row['state'] in live and (row['event'].get('kind') or '').endswith('order')}
            busy = set(board_ledger.busy_packages(view)) | {p for r in board_ledger.queued(view) for p in r.get('packages', [])}
        asked = {p for d in self.review('decisions') if not d.get('answer') for p in d.get('packages') or []}
        import package_groups  # a group is built by one job reserved on one member (matrix-synapse for MAS)
        worked = busy | asked
        old = (datetime.now(timezone.utc) - self.ORPHAN_GRACE).isoformat(timespec='seconds')
        found = []
        with locked(self.ORDERS, []) as orders:
            for order in orders:
                if (order.get('status') in self.ORDER_OPEN and not order.get('orphaned')
                        and (order.get('updated') or order.get('at', '')) < old and order['id'] not in events
                        and order['package'] not in worked
                        and not package_groups.partners(order['package'], required=False) & worked):
                    order['orphaned'] = datetime.now(timezone.utc).isoformat(timespec='seconds')
                    found.append(dict(order))
        for order in found:
            self.event('order-orphaned', order.get('task'), id=order['id'], package=order['package'],
                       status=order['status'], note=order.get('note', ''))
        return [o['id'] for o in found]

    def add_order(self, name, text, user, source, attach=False, kind="build-order", separate=False):
        """A new build order: stored, written to the package history and sent to the main session as build-order.
        A busy package (our Sisyphus task, an agent at work, the queue, an open order; branch tasks don't count)
        is refused with the reasons, unless attach: then the order is an addition to that work, or separate:
        then it is an own order that goes after that work (lav 2026-12-07: «а если я хочу продолжить отдельно?»)."""
        if kind not in ('build-order', 'check-order') or (kind == 'check-order' and not text.strip()):
            return 400, {'error': 'нужен тип заказа и вопрос для проверки'}
        found = ([] if kind == 'check-order' else
                 package_busy.busy([name], self.directory, rows=self.gita_ls()[0]).get(name, []))
        blocking = [r for r in found if not branch_only(r)]
        if blocking and separate:
            after, blocking = blocking, []
        else:
            after = []
        if blocking and not attach:
            return 409, {'error': f'{name} уже в работе: ' + '; '.join(blocking), 'busy': blocking}
        # open tasks of other users with the package: not refused, the worker asks on the board first
        others = [] if blocking or kind == 'check-order' else package_busy.foreign([name]).get(name, [])
        stamp = datetime.now(timezone.utc).isoformat(timespec='seconds')
        with locked(self.ORDERS, []) as orders:
            order = {'id': max((o['id'] for o in orders), default=0) + 1, 'package': name, 'text': text,
                     'kind': kind, 'status': 'attached' if blocking else 'requested', 'source': source, 'user': user, 'at': stamp}
            if blocking:
                order['attached_to'] = blocking
            elif after:
                order['after'] = after
            elif others:
                order['foreign'] = others
            orders.append(order)
        HISTORY.mkdir(parents=True, exist_ok=True)
        with open(HISTORY / f'{name}.md', 'a') as stream:
            stream.write(f"- {'Дополнение к текущей работе' if blocking else 'Отдельный заказ после текущей работы' if after else 'Заказ на проверку' if kind == 'check-order' else 'Заказ на сборку'} #{order['id']} ({source}, пользователь{' ' + user if user else ''}, "
                         f"{stamp[:16].replace('T', ' ')} UTC)" + (f": {' '.join(text.split())}" if text else '') + "\n"
                         + ''.join(f'  - {reason}\n' for reason in others + after))
        self.event(kind, None, id=order['id'], package=name, text=text, source=source, user=user,
                   **({'attach': True, 'busy': blocking} if blocking else {'after': after} if after else
                      {'foreign': others} if others else {}))
        return 200, order

    # build plan: notes «build this some day»; nothing is started until «Собрать» turns an item into an order
    PLAN = settings.build_plan_file()

    def plan(self):
        try:
            return json.loads(self.PLAN.read_text())
        except (OSError, ValueError):
            return []

    def plan_change(self, action, user, ident=None, name='', text='', order=None):
        stamp = datetime.now(timezone.utc).isoformat(timespec='seconds')
        with locked(self.PLAN, []) as plan:
            if action == 'add':
                item = {'id': max((p['id'] for p in plan), default=0) + 1, 'package': name, 'text': text,
                        'status': 'planned', 'user': user, 'at': stamp}
                plan.append(item)
            else:
                item = next((p for p in plan if p['id'] == ident), None)
                if not item:
                    return 404, {'error': f'нет пункта плана #{ident}'}
                if action == 'remove':
                    plan.remove(item)
                elif action == 'comment':  # «Прокомментировать»: a note to the item, the order made of it gets it too
                    item.setdefault('comments', []).append({'text': text, 'user': user, 'at': stamp})
                else:  # ordered: «Собрать» made build order ORDER of it
                    item.update(status='ordered', order=order, ordered_at=stamp)
        HISTORY.mkdir(parents=True, exist_ok=True)
        with open(HISTORY / f"{item['package']}.md", 'a') as stream:
            what = {'add': 'В план на сборку', 'remove': 'Убран из плана на сборку', 'comment': 'Комментарий к пункту плана',
                    'ordered': f'Из плана на сборку — заказ #{order}'}[action]
            note = item['text'] if action == 'add' else text if action == 'comment' else ''
            stream.write(f"- {what} #{item['id']} (пользователь{' ' + user if user else ''}, "
                         f"{stamp[:16].replace('T', ' ')} UTC)" + (f": {' '.join(note.split())}" if note else '') + "\n")
        return 200, item

    PR_ARCHIVE = settings.state_dir() / 'manifests/pr-archive.json'

    def pr_archive(self, url=None, archive=True, user=None):
        """{url: {at, user}} of PRs put away on /prs («В архив»); with URL — add or remove it."""
        if url is None:
            try:
                return json.loads(self.PR_ARCHIVE.read_text())
            except (OSError, ValueError):
                return {}
        with locked(self.PR_ARCHIVE, {}) as data:
            if archive:
                data[url] = {'at': datetime.now(timezone.utc).isoformat(timespec='seconds'), 'user': user}
            else:
                data.pop(url, None)
            return dict(data)

    def order_comment(self, ident, text, user):
        """«Прокомментировать» an order: stored with it, written to the package history; an order still in work
        (or sent: the task is on review) goes to the main session as order-comment — it passes the text on
        (to the working agent, or as a rework of the task in the same release)."""
        stamp = datetime.now(timezone.utc).isoformat(timespec='seconds')
        with locked(self.ORDERS, []) as orders:
            order = next((o for o in orders if o['id'] == ident), None)
            if not order:
                return 404, {'error': f'нет заказа #{ident}'}
            order.setdefault('comments', []).append({'text': text, 'user': user, 'at': stamp})
            order = dict(order)
        HISTORY.mkdir(parents=True, exist_ok=True)
        with open(HISTORY / f"{order['package']}.md", 'a') as stream:
            stream.write(f"- Комментарий к заказу #{ident} (пользователь{' ' + user if user else ''}, "
                         f"{stamp[:16].replace('T', ' ')} UTC): {' '.join(text.split())}\n")
        if order.get('status') not in ('done', 'rejected', 'planned'):
            self.event('order-comment', order.get('task'), id=ident, package=order['package'], text=text,
                       status=order.get('status'), user=user)
        return 200, order

    def order_to_plan(self, ident, user):
        """«В план» on an order not finished yet: the order is closed as planned, the plan gets an item with its
        text, and the main session gets order-planned (stop the agent or drop the queued job)."""
        stamp = datetime.now(timezone.utc).isoformat(timespec='seconds')
        with locked(self.ORDERS, []) as orders:
            order = next((o for o in orders if o['id'] == ident), None)
            if not order:
                return 404, {'error': f'нет заказа #{ident}'}
            if order.get('kind') == 'check-order':
                return 409, {'error': 'Проверка не является заказом на сборку'}
            if order.get('status') not in self.ORDER_PLANNABLE:
                return 409, {'error': f"заказ #{ident} уже {order.get('status')}: в план не переносится"}
            previous = order['status']
            order.update(status='planned', updated=stamp)
        code, item = self.plan_change('add', user, name=order['package'], text=order.get('text', ''))
        item = dict(item, from_order=ident)
        with locked(self.PLAN, []) as plan:
            for p in plan:
                if p['id'] == item['id']:
                    p['from_order'] = ident
        with locked(self.ORDERS, []) as orders:
            for o in orders:
                if o['id'] == ident:
                    o['plan'] = item['id']
        self.event('order-planned', None, id=ident, package=order['package'], plan=item['id'], was=previous,
                   task=order.get('task'), user=user)
        return 200, item

    ORDER_PLANNABLE = ('requested', 'attached', 'working', 'needs-user', 'waiting')

    def mentee_card(self, task):
        return next((card for card in self.mentee_tasks()['tasks'] if card['task'] == task), None)

    def mentee_approve(self, task, message, user):
        """gita approve every subtask of a mentee task that is not yet approved by me."""
        card = self.mentee_card(task)
        if not card:
            return 404, {'error': 'задачи нет среди задач подопечных'}
        log, rc = [], 0
        for sub in card['subtasks']:
            if MAINTAINER_NICK in sub['approved'] or not (sub['package'] or sub['dir'] or sub['tag']):
                continue  # already approved, or an empty leftover subtask (girar: "subtask not found")
            result = subprocess.run(['gita', 'approve', str(task), str(sub['id']), '-m', message],
                                    capture_output=True, text=True, timeout=300)
            rc = rc or result.returncode
            log.append(f"approve {task} {sub['id']} ({sub['package']}): rc={result.returncode} "
                       + (result.stdout + result.stderr).strip()[-300:])
        output = '\n'.join(log) or 'всё уже одобрено'
        self.event('mentee-approve', task, owner=card['owner'], message=message, user=user, rc=rc, output=output[-2000:])
        time.sleep(3)
        self.mentee_cache = None
        return (200 if rc == 0 else 500), {'rc': rc, 'output': output}

    def mentee_review_request(self, task, user, card=None, reason=''):
        """«Проверить» (or the automatic re-review, user 'auto'): the review record becomes «requested» with the
        try and subtask tags of now; the last verdict stays as «previous»; the event goes to the session."""
        card = card or self.mentee_card(task)
        if not card:
            return 404, {'error': 'задачи нет среди задач подопечных'}
        with locked(self.directory / 'evidence/mentee-reviews' / f'{task}.json', {}) as review:
            previous = {k: review[k] for k in ('try', 'verdict', 'at', 'sent') if review.get(k)} \
                if review.get('status') == 'done' else review.get('previous')
            review.clear()
            review.update({'status': 'requested', 'try': card['try'], 'user': user,
                           'tags': {str(x['id']): x.get('tag_id', '') for x in card['subtasks']},
                           'at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
                           **({'previous': previous} if previous else {}),
                           **({'auto': True, 'reason': reason} if user == 'auto' else {})})
        self.mentee_cache = None
        return 200, self.event('mentee-review', task, owner=card['owner'], packages=card['packages'],
                               try_=card['try'], user=user, **({'auto': True, 'reason': reason} if user == 'auto' else {}))

    MENTEE_REVIEWABLE = ('TESTED', 'EPERM', 'FAILED')

    def mentee_auto_review(self):
        """A mentee re-uploaded (or re-ran) a reviewed task: once its build is finished, request the review of
        the new try by itself (every 10 min with upstream_check); a running build waits for the next round."""
        for card in self.mentee_tasks(force=True)['tasks']:
            since, review = card.get('since_review'), card.get('review') or {}
            if not since or review.get('status') != 'done' or card.get('state') not in self.MENTEE_REVIEWABLE:
                continue
            parts = [f"try {since['try_from']} → {since['try_to']}"] + \
                ([f"новые теги: {', '.join(since['changed'])}"] if since['changed'] else [])
            print(f"mentee auto review #{card['task']}: {'; '.join(parts)}", flush=True)
            self.mentee_review_request(card['task'], 'auto', card, 'перезалито после ревью: ' + '; '.join(parts))

    def mentee_review_send(self, task, text, user):
        """«Отправить сопровождающему»: the review text (edited by the user) goes to the task owner — the session
        puts it into a mail draft (lav@altlinux.ru → OWNER@altlinux.org); the review record keeps what was sent."""
        card = self.mentee_card(task)
        if not card:
            return 404, {'error': 'задачи нет среди задач подопечных'}
        with locked(self.directory / 'evidence/mentee-reviews' / f'{task}.json', {}) as review:
            if review.get('status') != 'done':
                return 409, {'error': 'ревью ещё не готово'}
            review['sent'] = {'text': text, 'user': user, 'at': datetime.now(timezone.utc).isoformat(timespec='seconds')}
        self.mentee_cache = None
        return 200, self.event('mentee-review-send', task, owner=card['owner'], packages=card['packages'],
                               try_=card['try'], text=text, user=user)

    def mentee_diff(self, card):
        """Release diff of a mentee task: the task's gear repo per subtask, Sisyphus gear for the base."""
        parts = []
        for sub in card['subtasks']:
            if sub['type'] != 'repo' or not sub['tag']:
                parts.append(f"### {sub['package']} {sub['tag'] or sub['type']}\nподзадача {sub['id']}: {sub['type']}, diff не строится")
                continue
            work = settings.tmp_dir() / 'mentee-git' / f"{card['task']}-{sub['id']}"
            git = lambda *args: subprocess.run(['git', '-C', str(work), *args], capture_output=True, text=True, timeout=600)
            if not work.exists():
                work.mkdir(parents=True)
                git('init', '-q')
            git('fetch', '-q', '--tags', f"https://git.altlinux.org/tasks/{card['task']}/gears/{sub['id']}/git",
                f"+refs/tags/{sub['tag']}:refs/tags/{sub['tag']}")
            gear = re.match(r'/gears/(.)/(.+?)(\.git)?$', sub['dir'])
            if gear:  # Sisyphus history and its release tags: the base
                git('fetch', '-q', '--tags', f'https://git.altlinux.org/gears/{gear[1]}/{gear[2]}.git',
                    '+refs/heads/sisyphus:refs/remotes/gear/sisyphus')
            parts.extend(self.release_diff(str(work), sub['package'], sub['tag'], sub['tag']))
        return 200, '\n'.join(parts)

    def diff(self, task):
        """git show of the tagged (spec) commit of each package in the task."""
        item = next((item for item in self.review() if int(item['task']) == task), None)
        if not item:
            card = self.mentee_card(task)
            if card:
                return self.mentee_diff(card)
        if not item:  # a task without a card (branch task, taskoteka only): its subtasks' packages
            row = next((row for row in self.gita_ls()[0] if row['task'] == task), None)
            names = re.findall(r'(\S+?)(?:\.git)?=\S+', row['subtasks']) if row else []
            item = {'task': task, 'packages': names} if names else None
        if item and not item.get('dirs'):  # card without dirs: find the checkouts of its packages
            item = dict(item, dirs=[str(d) for d in (settings.package_dir(line.split()[0])
                                                     for line in item.get('packages', [])) if d])
        if not item or not item.get('dirs'):
            return 404, 'нет локальных каталогов пакетов задачи'
        rows, _ = self.gita_ls()
        live = next((row for row in rows if row['task'] == task), {})
        tags = dict(re.findall(r'(\S+?)(?:\.git)?=(\S+)', live.get('subtasks', '')))
        branch = live.get('branch') or 'sisyphus'
        have = {}
        if branch != 'sisyphus':  # a branch task: show what the branch gets on top of its current release
            try:
                from altrepo_sync import versions
                found = versions([Path(d).name for d in item['dirs']], 3600)
                have = {n: next((f"{v['version']}-{v['release']}" for v in (r or {}).get('versions', []) if v['branch'] == branch), None)
                        for n, r in found.items()}
            except Exception as error:
                print(f'diff: {branch} versions: {error}', flush=True)
        parts = []
        for directory in item['dirs']:
            if Path(directory).resolve() in OWN_REPOS:  # a repo of the board or its agents slipped onto an old card: not a package
                continue
            name = Path(directory).name
            tag = tags.get(name)
            if not tag:
                found = subprocess.run(['git', '-C', directory, 'describe', '--tags', '--exact-match', 'HEAD'],
                                       capture_output=True, text=True).stdout.strip()
                tag = found or 'HEAD'
            if tag != 'HEAD' and subprocess.run(['git', '-C', directory, 'rev-parse', '-q', '--verify', tag + '^{commit}'],
                                                capture_output=True).returncode:
                # sent as src.rpm (rpmbs -S): no tag, the release commit is named after it
                found = subprocess.run(['git', '-C', directory, 'log', '-1', '--format=%H', '--fixed-strings',
                                        '--grep', tag], capture_output=True, text=True).stdout.strip()
                if not found:
                    found = self.local_release_commit(directory, tag)
                label, tag = (f'{tag} (src.rpm, без тега)', found) if found else (tag, tag)
            else:
                label = tag
            parts.extend(self.release_diff(directory, name, label + (f' (в {branch} сейчас {have[name]})' if have.get(name) else ''),
                                           tag, have.get(name)))
        return 200, '\n'.join(parts)

    @staticmethod
    def local_release_commit(directory, evr):
        """Find a local spec commit for an untagged src.rpm release, never assume HEAD."""
        version, separator, release = evr.rpartition('-')
        if not separator:
            return ''
        def git(*args):
            result = subprocess.run(['git', '-C', directory, *args], capture_output=True, text=True, timeout=30)
            return result.stdout if not result.returncode else ''
        for commit in git('log', '-50', '--format=%H', '--', '*.spec').splitlines():
            specs = [path for path in git('ls-tree', '-r', '--name-only', commit).splitlines()
                     if path.endswith('.spec')]
            for spec in specs:
                text = git('show', f'{commit}:{spec}')
                fields = {key.lower(): value.strip() for key, value in
                          re.findall(r'^(Version|Release):\s*(.+)$', text, re.M | re.I)}
                if fields.get('version') == version and fields.get('release') == release:
                    return commit
        return ''


BOARD_CCACHE = 'MEMORY:review-board'
BUILD = str(int(os.path.getmtime(__file__)))  # the page reloads itself when the board code changes


def private_ccache():
    """Keep gssproxy's service credentials out of the user's ticket cache.

    The gssproxy interposer stores the proxied HTTP/ credentials in the default ccache; for the board that
    was the user's KEYRING:persistent collection, where the HTTP/ cache became the primary one and the
    user's own ticket was lost. The board itself gets a MEMORY cache; child processes (lavtomate_api and
    others that need the user's ticket) still get the user's cache."""
    user = os.environ.get('KRB5CCNAME')
    os.environ['KRB5CCNAME'] = BOARD_CCACHE
    init = subprocess.Popen.__init__

    def popen(self, *args, env=None, **kwargs):
        env = dict(os.environ if env is None else env)
        if env.get('KRB5CCNAME') == BOARD_CCACHE:
            if user:
                env['KRB5CCNAME'] = user
            else:
                env.pop('KRB5CCNAME')
        init(self, *args, env=env, **kwargs)
    subprocess.Popen.__init__ = popen


class Kerberos:
    """SPNEGO acceptor through gssproxy: returns the client principal or None.

    The HTTP/ keys stay with gssproxy (GSS_USE_PROXY=yes, a [service/...] section for this user in
    /etc/gssproxy); the board never holds a keytab (Etersoft #19686). Accepting puts gssproxy's service
    credentials into the process ccache, so the board keeps them in a private MEMORY cache and the
    user's TGT stays as it is (private_ccache)."""
    RETRY = 60  # seconds between attempts while gssproxy has no section for us

    def __init__(self, principals):
        import gssapi  # python3-module-gssapi; only needed when enabled
        self.gssapi = gssapi
        os.environ['GSS_USE_PROXY'] = 'yes'
        private_ccache()
        self.credentials, self.error, self.tried = None, None, 0
        self.acquire()
        self.principals = set(principals)  # extra allowed principals (REVIEW_BOARD_PRINCIPALS)
        self.owner = pwd.getpwuid(os.getuid()).pw_name  # the user the board runs as

    def acquire(self):
        """Accepting credentials from gssproxy; retried later instead of staying read-only for good,
        so a section added to gssproxy after the start works without a restart."""
        self.tried = time.time()
        try:
            self.credentials = self.gssapi.Credentials(usage='accept')
            self.error = None
        except self.gssapi.exceptions.GSSError as error:
            self.credentials, self.error = None, str(error)
        return self.credentials

    def accept(self, header):
        if not header or not header.startswith('Negotiate '):
            return None, None
        if self.credentials is None and (time.time() - self.tried < self.RETRY or not self.acquire()):
            return None, None
        try:
            context = self.gssapi.SecurityContext(creds=self.credentials, usage='accept')
            token = context.step(base64.b64decode(header.split(None, 1)[1]))
        except (self.gssapi.exceptions.GSSError, ValueError):
            return None, None
        if not context.complete:
            return None, token
        return str(context.initiator_name), token

    def allowed(self, principal):
        """Write access: the user the board runs as (principal owner@ANY.REALM), plus explicit extras."""
        name = (principal or '').rpartition('@')[0]
        return name.lower() == self.owner.lower() or principal in self.principals


def agent_identity(agent):
    """Describe only recorded executor/agent/type and model metadata."""
    if agent.get('executor') == 'runtime-preflight-script':
        return 'Проверка скриптом · среда пакетного исполнителя'
    name = 'Codex CLI' if agent.get('executor') == 'codex-cli' else agent.get('agent') or agent.get('type')
    return ' · '.join(value.strip()[:120] for value in (name, agent.get('model'))
                      if isinstance(value, str) and value.strip())


def cli_task_preview(directory, agent):
    """Only the task text, never the assembled prompt with instructions/snapshots."""
    if agent.get('executor') != 'codex-cli' or agent.get('waiting') or agent.get('done'):
        return ''
    job_id = agent.get('id')
    if not isinstance(job_id, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,95}', job_id):
        return ''
    try:
        base = (Path(directory) / 'evidence/cli-jobs').resolve()
        path = (base / job_id / 'job.json').resolve()
        if not path.is_relative_to(base) or not path.is_file():
            return ''
        with path.open() as stream:
            raw = stream.read(1048577)
        if len(raw) > 1048576:
            return ''
        job = json.loads(raw)
        contract = job.get('contract') if isinstance(job, dict) else None
        if isinstance(contract, dict) and (contract.get('runtime_preflight') or job_id.startswith(('event-repair-', 'event-diagnose-'))):
            project_internal_task(agent, contract)
            return ''
        prompt = contract.get('prompt') if isinstance(contract, dict) else None
        if not isinstance(prompt, str):
            return ''
        preview = ' '.join(prompt.split())
        return preview[:319] + '…' if len(preview) > 320 else preview
    except (OSError, ValueError, RuntimeError):
        return ''


def project_internal_task(row, contract):
    """Presentation of current and legacy jobs; evidence is never execution authority."""
    ident = row.get('id', '')
    if not contract.get('runtime_preflight') and not ident.startswith(('event-repair-', 'event-diagnose-')):
        return
    packages = contract.get('packages') or []
    if not packages:
        try:
            context = json.loads(contract.get('prompt', '').split('\n', 1)[1])
            package = context.get('event', {}).get('package')
            packages = [package] if isinstance(package, str) and package else []
        except (ValueError, IndexError, AttributeError):
            pass
    action = ('проверка доступа в среде сборки' if contract.get('runtime_preflight') else
              'исправление автоматизации' if ident.startswith('event-repair-') else 'проверка причины блокировки')
    row.update(packages=packages, description=f'{", ".join(packages) or "Событие"}: {action}',
               model=contract.get('model'), executor='runtime-preflight-script' if contract.get('runtime_preflight') else 'codex-cli')


class Handler(BaseHTTPRequestHandler):
    board = None
    kerberos = None
    fqdn = None
    user = None

    def log_message(self, *args):
        pass

    def send(self, code, body, kind='application/json; charset=utf-8'):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        if kind.startswith('text/html'):
            data = data.replace(b'</head>', b'<script src="/screenshot-ui.js"></script></head>', 1)
        if self.command == 'POST':  # every action and its outcome, to diagnose "the button does nothing"
            print(f"{datetime.now():%H:%M:%S} POST {self.path} -> {code} {getattr(self, 'user', None) or '-'}"
                  f" {data[:200].decode(errors='replace') if code >= 400 else ''}", flush=True)
        self.send_response(code)
        self.send_header('Content-Type', kind)
        # /api/branches is ~4 MB of changelog text, polled while it refreshes: ~13x smaller compressed
        if len(data) > 64 * 1024 and 'gzip' in self.headers.get('Accept-Encoding', ''):
            data = gzip.compress(data, compresslevel=5)
            self.send_header('Content-Encoding', 'gzip')
            self.send_header('Vary', 'Accept-Encoding')
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(data)

    def authenticate(self):
        """Privileged requests: True when allowed; otherwise a 401/403 has been sent."""
        if not self.kerberos:
            return True
        principal, token = self.kerberos.accept(self.headers.get('Authorization'))
        self.reply_token = token
        if principal and self.kerberos.allowed(principal):
            self.user = principal
            return True
        if principal:
            self.send(403, {'error': f'{principal}: нет доступа'})
        else:
            self.send(401, {'error': 'нужна аутентификация Kerberos (Negotiate)'})
        return False

    def send_response(self, code, message=None):
        super().send_response(code, message)
        if self.kerberos:
            token = getattr(self, 'reply_token', None)
            if code == 401:
                self.send_header('WWW-Authenticate', 'Negotiate')
            elif token:
                self.send_header('WWW-Authenticate', 'Negotiate ' + base64.b64encode(token).decode())

    def auth_help(self):
        """Values for the sign-in hint of the page: kinit principal, browser trusted domain, the FQDN."""
        realm = settings.get('REVIEW_BOARD_REALM')
        return {'principal': f'{self.kerberos.owner}@{realm}' if realm else '',
                'domain': '.' + self.fqdn.split('.', 1)[1] if self.fqdn and '.' in self.fqdn else (self.fqdn or ''),
                'fqdn': self.fqdn or ''}

    def redirect_to_fqdn(self):
        """Kerberos needs the FQDN: send short host names there (like wine-rebased webui)."""
        if not self.fqdn:
            return False
        host = (self.headers.get('Host') or '').split(':')[0]
        # 127.0.0.1/localhost too: SPNEGO has no HTTP/127.0.0.1 principal, actions would get 401
        if host and host != self.fqdn and (self.kerberos or not (host.startswith('127.') or host == 'localhost')):
            self.send_response(302)
            self.send_header('Location', f'http://{self.fqdn}:{self.server.server_address[1]}{self.path}')
            self.send_header('Content-Length', '0')
            self.end_headers()
            return True
        return False

    def do_GET(self):
        if self.redirect_to_fqdn():
            return
        route = urllib.parse.urlsplit(self.path)
        if not route.path.startswith(('/api/', '/static/')) or 'force=1' in route.query:
            poll_backoff.activity()  # a page opened or refreshed by the user (not the page's own polling)
        if route.path in ('/api/agent-log', '/agent-logs', '/api/agent-activity'):
            if not self.authenticate():
                return
            if route.path == '/api/agent-activity':
                from board_activity import activity
                query = urllib.parse.parse_qs(route.query)
                return self.send(200, activity(self.board.directory, query.get('job', [''])[0], detailed=True))
            if route.path == '/api/agent-log':
                from board_agent_logs import serve
                return serve(self, urllib.parse.parse_qs(route.query))
            return self.send(200, (STATIC_DIR / 'agent-logs.html').read_bytes(), 'text/html; charset=utf-8')
        if route.path == '/agent-logs.js':
            return self.send(200, (STATIC_DIR / 'agent-logs.js').read_bytes(), 'text/javascript; charset=utf-8')
        if route.path == '/api/agent-journal':
            query = urllib.parse.parse_qs(route.query)
            try:
                offset = int(query.get('offset', ['0'])[0])
                limit = int(query.get('limit', ['50'])[0])
                if offset < 0 or not 1 <= limit <= 100:
                    raise ValueError()
            except ValueError:
                return self.send(400, {'error': 'Неверные параметры страницы'})
            try:
                from board_dispatcher_service import get_agent_history
                history = get_agent_history(self.board.directory, offset=offset, limit=limit)
            except Exception:
                return self.send(503, {'error': 'Журнал агентов недоступен'})
            return self.send(200, history)
        if route.path == '/agent-journal.js':
            return self.send(200, (STATIC_DIR / 'agent-journal.js').read_bytes(),
                             'text/javascript; charset=utf-8')
        if route.path == '/api/upstream-patch':
            query = urllib.parse.parse_qs(route.query)
            try:
                task, index = int(query.get('task', [''])[0]), int(query.get('index', [''])[0])
                if task <= 0 or index < 0:
                    raise ValueError()
            except ValueError:
                return self.send(400, b'Invalid task or patch index', 'text/plain; charset=utf-8')
            code, text = self.board.upstream_patch(task, index)
            return self.send(code, text.encode(), 'text/plain; charset=utf-8')
        if route.path == '/api/dispatcher':
            # Viewing follows the existing read-only board policy; never start a worker here.
            try:
                from board_dispatcher_service import get_dashboard
                dashboard = get_dashboard(self.board.directory)
            except Exception:
                # Exceptions can contain paths or input: expose only a fixed public error.
                return self.send(503, {'status': 'error', 'error': 'Состояние диспетчера недоступно'})
            return self.send(200, dashboard)
        if route.path == '/dispatcher-ui.js':
            return self.send(200, (STATIC_DIR / 'dispatcher.js').read_bytes(), 'text/javascript; charset=utf-8')
        if route.path == '/api/package-rdeps':
            query = urllib.parse.parse_qs(route.query)
            return self.send(*self.board.package_rdeps(query.get('name', [''])[0],
                                                       query.get('branch', ['sisyphus'])[0]))
        if route.path == '/screenshot-ui.js':
            return self.send(200, (STATIC_DIR / 'screenshots.js').read_bytes(), 'text/javascript; charset=utf-8')
        if route.path.startswith('/screenshots/'):
            try:
                path = stapel_data.screenshot_path(self.board.directory, urllib.parse.unquote(route.path[len('/screenshots/'):]))
                return self.send(200, path.read_bytes(), 'image/png')
            except (OSError, ValueError):
                return self.send(404, {'error': 'нет скриншота'})
        if route.path == '/api/screenshots':
            query = urllib.parse.parse_qs(route.query)
            filters = {k: v[0] for k, v in query.items() if k in ('task', 'bug', 'pr', 'upstream') and v[0]}
            rows = [r for r in stapel_data.screenshots(self.board.directory)
                    if filters and all(str(r.get(k) or '') == v for k, v in filters.items())]
            return self.send(200, {'html': stapel_data.screenshot_gallery(rows), 'screenshots': rows})
        if self.path in ('/favicon.ico', '/favicon.png') or self.path.startswith('/static/'):
            # the board's own images (logo, icons): fixed names from web only
            name = 'icon-32.png' if self.path.startswith('/favicon') else self.path[len('/static/'):]
            if name not in STATIC_FILES:
                return self.send(404, {'error': 'нет такого файла'})
            return self.send(200, (STATIC_DIR / name).read_bytes(),
                             'image/svg+xml' if name.endswith('.svg') else 'image/png')
        if self.path.startswith('/api/whoami'):
            # The page calls this to make the browser negotiate; viewing stays open.
            if not self.kerberos:
                return self.send(200, {'user': None, 'kerberos': False, 'authenticated': False, 'allowed': True})
            principal, token = self.kerberos.accept(self.headers.get('Authorization'))
            self.reply_token = token
            if not principal:
                return self.send(401, {'kerberos': True, 'authenticated': False, 'allowed': False,
                                       'help': self.auth_help()})
            return self.send(200, {'user': principal, 'kerberos': True, 'authenticated': True,
                                   'allowed': self.kerberos.allowed(principal), 'help': self.auth_help()})
        if self.path == '/':
            self.send(200, PAGE.encode(), 'text/html; charset=utf-8')
        elif self.path == '/updates':
            self.send(200, UPDATES_PAGE.encode(), 'text/html; charset=utf-8')
        elif self.path == '/bugs':
            self.send(200, BUGS_PAGE.encode(), 'text/html; charset=utf-8')
        elif self.path == '/review':
            self.send(200, REVIEW_PAGE.encode(), 'text/html; charset=utf-8')
        elif self.path == '/tasks':
            self.send(200, TASKS_PAGE.encode(), 'text/html; charset=utf-8')
        elif self.path == '/queue':
            self.send(200, QUEUE_PAGE.encode(), 'text/html; charset=utf-8')
        elif self.path == '/events':
            self.send(200, EVENTS_PAGE.encode(), 'text/html; charset=utf-8')
        elif self.path.startswith('/api/events'):
            limit = int((re.search(r'limit=(\d+)', self.path) or [0, 300])[1])
            query = urllib.parse.parse_qs(route.query)
            status = query.get('status', ['all'])[0]
            statuses = ('pending', 'processed', 'unprocessed', 'queued', 'reserved', 'running', 'linked', 'failed', 'blocked')
            self.send(200, self.board.events_log(limit, status if status in statuses else 'all',
                                                 compact=query.get('compact') == ['1']))
        elif self.path == '/api/girar-queue':
            try:
                self.send(200, girar_queue.queue())
            except Exception as error:
                self.send(200, {'repos': [], 'at': '', 'error': f'{type(error).__name__}: {error}'})
        elif self.path.startswith('/api/package-queue?'):  # girar tasks of all users and our work for a package
            query = urllib.parse.parse_qs(route.query)
            name = query.get('name', [''])[0].strip()
            if not re.fullmatch(r'[\w.+-]+', name):
                return self.send(400, {'error': 'нужно имя пакета'})
            try:
                self.send(200, PACKAGE_QUEUE.lookup([name], query.get('all', [''])[0] == '1', directory=self.board.directory)[name])
            except Exception as error:
                self.send(200, {'girar': [], 'board': [], 'queued_jobs': [], 'error': f'{type(error).__name__}: {error}'})
        elif self.path == '/api/girar-queue-stats':
            self.send(200, girar_queue.stats())
        elif self.path == '/ftbfs':
            self.send(200, FTBFS_PAGE.encode(), 'text/html; charset=utf-8')
        elif self.path == '/ignored':
            self.send(200, IGNORED_PAGE.encode(), 'text/html; charset=utf-8')
        elif self.path == '/api/ignored':
            self.send(200, {'packages': self.board.ignored()})
        elif self.path == '/api/ftbfs' or self.path.startswith('/api/ftbfs?'):
            self.send(200, self.board.ftbfs_page())
        elif self.path.startswith('/ftbfs-log/') or self.path.startswith('/api/ftbfs-reason/'):
            prefix = '/ftbfs-log/' if self.path.startswith('/ftbfs-log/') else '/api/ftbfs-reason/'
            arch, _, name = urllib.parse.unquote(self.path[len(prefix):]).partition('/')
            if prefix == '/api/ftbfs-reason/':
                return self.send(200, {'reason': self.board.ftbfs_reason(arch, name)})
            path = self.board.ftbfs_log_path(arch, name)
            if not path:
                return self.send(404, {'error': 'нет лога'})
            self.send(200, path.read_bytes(), 'text/plain; charset=utf-8')
        elif self.path.startswith('/docker-log/') or self.path.startswith('/docker-test/'):
            name = urllib.parse.unquote(self.path.split('/', 2)[2].split('?')[0])
            if not re.fullmatch(r'[\w.+-]+', name):
                return self.send(404, {'error': 'нет такого пакета'})
            if self.path.startswith('/docker-log/'):
                path = self.board.directory / 'evidence/docker-tests' / f'{name}.log'
                if not path.exists():
                    return self.send(404, {'error': 'нет лога'})
                text = path.read_text(errors='replace')
                if 'full=1' not in self.path:  # the steps and results; the full log by ?full=1
                    keep = re.compile(r'^(=====|== |PASS:|FAIL:|WARN:|  ok: |    \| |# |@@summary|SKIP)')
                    text = (f'Шаги и результаты docker-теста {name} (полный лог: /docker-log/{name}?full=1)\n\n'
                            + '\n'.join(line for line in text.splitlines() if keep.match(line)) + '\n')
                return self.send(200, text.encode(), 'text/plain; charset=utf-8')
            return self.send(200, docker_test_description(name).encode(), 'text/plain; charset=utf-8')
        elif self.path == '/mentees':
            self.send(200, MENTEE_PAGE.encode(), 'text/html; charset=utf-8')
        elif self.path.startswith('/api/mentees'):
            self.send(200, self.board.mentee_tasks(force='force=1' in self.path))
        elif self.path == '/orders':
            self.send(200, ORDERS_PAGE.encode(), 'text/html; charset=utf-8')
        elif self.path == '/deferred':
            self.send(200, DEFERRED_PAGE.encode(), 'text/html; charset=utf-8')
        elif self.path == '/api/deferred':
            self.send(200, {'jobs': board_deferred.overview(), 'meaning': board_deferred.MEANING})
        elif self.path == '/api/orders':
            rows = {r['task']: r for r in self.board.gita_ls()[0]}
            cards = {int(c['task']) for c in self.board.review()}
            open_ = [d for d in self.board.review('decisions') if not d.get('answer')]
            def questions(o):  # open board questions of the order: its package, or "#ID" / "order ID" in the id/title
                mark = re.compile(rf"(#|order[-_ ]?|заказ[а-я]* ?#?){o['id']}\b", re.I)
                return [{k: d.get(k) for k in ('id', 'title', 'text', 'options', 'at')} for d in open_
                        if o['package'] in (d.get('packages') or []) or mark.search(d.get('id', '') + ' ' + d.get('title', ''))]
            self.send(200, {'orders': [dict(o, meaning=self.board.ORDER_MEANING.get(o.get('status'), ''),
                                            task_state=(rows.get(int(o['task'])) or {}).get('state') if o.get('task') else None,
                                            card=bool(o.get('task')) and int(o['task']) in cards, questions=questions(o))
                                       for o in self.board.orders()]})
        elif self.path == '/api/plan':
            self.send(200, {'plan': self.board.plan()})
        elif re.fullmatch(r'/api/orders/\d+', self.path):  # one order: status, girar task, where the packages are
            ident = int(self.path.rsplit('/', 1)[1])
            order = next((o for o in self.board.orders() if o['id'] == ident), None)
            if not order:
                return self.send(404, {'error': f'нет заказа #{ident}'})
            self.send(200, self.board.order_status(order, full=True))
        elif self.path == '/prs':
            self.send(200, PRS_PAGE.encode(), 'text/html; charset=utf-8')
        elif self.path.startswith('/api/prs'):
            archived, by_repo = self.board.pr_archive(), github_packages()
            try:
                reworks = json.loads((self.board.directory / 'evidence/pr-reworks.json').read_text())
            except (OSError, ValueError):
                reworks = {}
            prs = [{**p, 'archived': archived.get(p.get('url')), 'rework': reworks.get(p.get('url')),
                    'packages': p.get('packages') or by_repo.get(str(p.get('repo', '')).lower(), [])}
                   for p in upstream_prs.pr_list(self.board.directory, force='force=1' in self.path)]
            self.send(200, {'prs': prs,
                            'cache': upstream_prs.cache_info(),
                            'user': upstream_prs.GITHUB_USER, 'unsent': self.board.unsent_full()})
        elif self.path == '/tests':
            self.send(200, TESTS_PAGE.encode(), 'text/html; charset=utf-8')
        elif self.path == '/agents':
            self.send(200, AGENTS_PAGE.encode(), 'text/html; charset=utf-8')
        elif self.path.startswith('/api/tests'):
            self.send(200, self.board.tests())
        elif self.path == '/archive':
            self.send(200, ARCHIVE_PAGE.encode(), 'text/html; charset=utf-8')
        elif self.path.startswith('/api/archive'):
            self.send(200, self.board.archive())
        elif self.path == '/branches':
            self.send(200, BRANCH_PAGE.encode(), 'text/html; charset=utf-8')
        elif self.path == '/branch-tasks':
            self.send(200, BRANCH_TASKS_PAGE.encode(), 'text/html; charset=utf-8')
        elif self.path.startswith('/api/branches'):
            self.send(200, self.board.branches('force=1' in self.path))
        elif self.path.startswith('/api/state'):
            self.send(200, self.board.state(force='force=1' in self.path, lite='lite=1' in self.path))
        elif self.path.startswith('/api/review-card?'):  # one lazy card of /api/state?lite=1 with its checks
            task = urllib.parse.parse_qs(route.query).get('task', [''])[0]
            card = self.board.review_card(int(task)) if task.isdigit() else None
            self.send(200, card) if card else self.send(404, {'error': f'#{task} is not on review'})
        elif self.path.startswith('/api/card-ids'):  # tasks having a board card: history links go to /review#card-N
            self.send(200, {'tasks': [t['task'] for t in self.board.review() if isinstance(t, dict) and str(t.get('task', '')).isdigit()]})
        elif self.path.startswith('/api/girar-task-sizes'):  # «10 самых больших задач» in the quota table
            try:
                self.send(200, {'tasks': girar_quota.biggest_tasks(top=10)})
            except Exception as error:
                self.send(200, {'tasks': [], 'error': f'{type(error).__name__}: {error}'})
        elif self.path.startswith('/api/quota'):  # gitery/gyle disk quota, polled every 30 min (girar_quota.py)
            self.send(200, {'quotas': girar_quota.quotas(cached_only=True), 'gitery': self.board.gitery_status(),
                            'tmpdir': tmp_status()})
        elif self.path.startswith('/api/watch'):  # events not taken by the main session, is it watching
            summary = EVENTS.summary(self.board.directory)
            try:
                from board_dispatcher_service import get_service_status
                summary['dispatcher'] = get_service_status(self.board.directory)
            except Exception:
                summary['dispatcher'] = {'status': 'unknown', 'heartbeat_fresh': False}
            try:  # works waiting for the signing passphrase (gpg_cache.py): one line on the main page
                summary['gpg'] = gpg_cache.banner(self.board.directory)
            except (OSError, ValueError, TypeError, KeyError):
                summary['gpg'] = {'show': False}
            self.send(200, summary)
        elif route.path == '/api/work-activity':
            from board_activity import snapshot
            self.send(200, snapshot(self.board.directory, background=True))
        elif self.path.startswith('/api/agents'):
            try:
                agents = board_ledger.agent_rows(self.board.directory)
                queued = board_ledger.queue_rows(self.board.directory)
            except (OSError, ValueError):
                agents, queued = [], []
            limit = int(settings.get('AGENT_CONCURRENCY') or 4)
            rows = ([a for a in agents if not a.get('done')]
                    + [{k: q.get(k) for k in ('id', 'description', 'packages', 'kind', 'model', 'queued', 'decision', 'executor')} | {'waiting': True,
                       'limit': limit} for q in queued])
            # newest first: working agents, then the queue
            rows.sort(key=lambda row: (not row.get('waiting'), row.get('queued') or row.get('started') or ''), reverse=True)
            for row in rows:  # the checkout's release is already in Sisyphus (or older than there): late or needless
                queued_contract = next((q.get('contract', {}) for q in queued if q.get('id') == row.get('id')), {})
                if queued_contract:
                    row['prerequisite_task'] = queued_contract.get('prerequisite_task')
                    project_internal_task(row, queued_contract)
                preview = cli_task_preview(self.board.directory, row)
                row['agent_identity'] = agent_identity(row)
                if preview:
                    row['task_preview'] = preview
                row['ahead'] = repo_ahead([(name, checkout_release(name)) for name in row.get('packages') or []], 'sisyphus')
            self.send(200, rows)
        elif self.path.startswith('/api/work'):
            work = sorted(local_work(), key=lambda item: item.get('start') or 0, reverse=True)  # newest first
            for item in work:  # a build of a release Sisyphus already has (or newer): late or needless
                item['ahead'] = repo_ahead([(item['package'], checkout_release(item['package']))], 'sisyphus')
            self.send(200, {'work': work, 'at': datetime.now().strftime('%H:%M:%S')})
        elif self.path.startswith('/api/my-bugs'):
            self.send(200, self.board.my_bugs())
        elif self.path.startswith('/api/queue'):
            self.send(200, self.board.queue())
        elif self.path.startswith('/api/diff'):
            match = re.search(r'task=(\d+)', self.path)
            code, text = self.board.diff(int(match[1])) if match else (400, 'bad request')
            self.send(code, text.encode(), 'text/plain; charset=utf-8')
        elif self.path.startswith('/history/'):
            name = Path(self.path[len('/history/'):]).name
            path = HISTORY / f'{name}.md'
            if path.is_file():
                self.send(200, path.read_bytes(), 'text/plain; charset=utf-8')
            else:
                self.send(404, {'error': 'нет истории'})
        else:
            self.send(404, {'error': 'not found'})

    def same_origin(self):
        """CSRF guard: JSON only (cross-site needs a CORS preflight we never allow) and matching Origin."""
        if (self.headers.get('Content-Type') or '').split(';')[0].strip() != 'application/json':
            return False
        origin = self.headers.get('Origin')
        if origin:
            host = self.headers.get('Host') or ''
            return origin.split('://', 1)[-1] == host
        return True

    def do_POST(self):
        if not self.same_origin():
            return self.send(403, {'error': 'cross-origin request rejected'})
        if not self.authenticate():
            return
        poll_backoff.activity()  # a button, an answer - or the page reporting a click / the tab shown again
        if self.path == '/api/activity':
            return self.send(200, poll_backoff.status())
        host_env.refresh()  # buttons run gita/rpmbs over ssh; the service has no login agent
        try:
            body = json.loads(self.rfile.read(int(self.headers.get('Content-Length', 0))) or b'{}')
        except ValueError:
            return self.send(400, {'error': 'bad request'})
        if self.path == '/api/ftbfs-refresh':
            self.board.ftbfs_background(force=True)
            return self.send(200, {'refreshing': True})
        if self.path == '/api/ftbfs-ask':
            text = str(body.get('text', '')).strip()
            packages = [str(p) for p in body.get('packages', []) if re.fullmatch(r'[\w.+-]+', str(p))]
            if not text:
                return self.send(400, {'error': 'пустой вопрос'})
            return self.send(200, self.board.ftbfs_ask(text, packages, self.user))
        if self.path == '/api/ftbfs-fix':
            name, evr, text = str(body.get('package', '')), str(body.get('evr', '')), str(body.get('text', '')).strip()
            if not re.fullmatch(r'[\w.+-]+', name):
                return self.send(400, {'error': 'нужен пакет'})
            return self.send(200, self.board.ftbfs_fix(name, evr, text, self.user))
        if self.path == '/api/mentee':
            nick, action = str(body.get('nick', '')).strip(), str(body.get('action', ''))
            if not re.fullmatch(r'[a-z0-9_.-]+', nick) or action not in ('add', 'remove'):
                return self.send(400, {'error': 'нужен ник и действие'})
            return self.send(200, {'mentees': self.board.set_mentee(nick, action)})
        if self.path == '/api/deferred':
            action = str(body.get('action', 'add'))
            if action == 'cancel':
                try:
                    job = board_deferred.cancel(int(body.get('id')), self.user)
                except (TypeError, ValueError):
                    return self.send(400, {'error': 'нужен id'})
                return self.send(200, job) if job else self.send(404, {'error': 'нет такого ждущего задания'})
            if action != 'add':
                return self.send(400, {'error': 'action: add или cancel'})
            try:
                job = board_deferred.add(body.get('due'), str(body.get('kind', '')), body.get('title'), body.get('text'),
                                         user=self.user, source=str(body.get('source') or 'api')[:20],
                                         package=body.get('package'), kind=str(body.get('order_kind') or ''),
                                         options=body.get('options') or [])
            except ValueError as error:
                return self.send(400, {'error': str(error)})
            self.board.event('deferred-add', None, id=job['id'], due=job['due'], action=job['action'],
                             title=job['title'], user=self.user)
            return self.send(200, job)
        if self.path == '/api/orders':
            name, text = str(body.get('package', '')).strip(), str(body.get('text', '')).strip()
            source = str(body.get('source', 'api'))
            source = source if source in ('form', 'queue', 'plan', 'api') else 'api'
            if not re.fullmatch(r'[\w.+-]+', name):
                return self.send(400, {'error': 'нужно название пакета (буквы, цифры, . + - _)'})
            # an external client gets a busy package attached to the work going on (409 only with "attach": false);
            # the page asks the user first
            return self.send(*self.board.add_order(name, text[:4000], self.user, source,
                                                   attach=bool(body.get('attach', source == 'api')),
                                                   kind=body.get('kind', 'build-order'),
                                                   separate=bool(body.get('separate'))))
        if self.path == '/api/plan':  # «План на сборку»: add / remove / ordered (after «Собрать» made an order)
            action = str(body.get('action', 'add'))
            if action == 'add':
                name, text = str(body.get('package', '')).strip(), str(body.get('text', '')).strip()
                if not re.fullmatch(r'[\w.+-]+', name):
                    return self.send(400, {'error': 'нужно название пакета (буквы, цифры, . + - _)'})
                return self.send(*self.board.plan_change('add', self.user, name=name, text=text[:4000]))
            try:
                ident = int(body.get('id'))
                order = int(body['order']) if action == 'ordered' else None
            except (TypeError, ValueError, KeyError):
                return self.send(400, {'error': 'нужен номер пункта (и заказа)'})
            if action not in ('remove', 'ordered', 'comment'):
                return self.send(400, {'error': 'действие: add, remove, comment или ordered'})
            text = str(body.get('text', '')).strip()[:4000]
            if action == 'comment' and not text:
                return self.send(400, {'error': 'нужен текст комментария'})
            return self.send(*self.board.plan_change(action, self.user, ident=ident, text=text, order=order))
        if self.path == '/api/order-comment':
            try:
                ident = int(body.get('id'))
            except (TypeError, ValueError):
                return self.send(400, {'error': 'нужен номер заказа'})
            text = str(body.get('text', '')).strip()[:4000]
            if not text:
                return self.send(400, {'error': 'нужен текст комментария'})
            return self.send(*self.board.order_comment(ident, text, self.user))
        if self.path == '/api/order-to-plan':
            try:
                ident = int(body.get('id'))
            except (TypeError, ValueError):
                return self.send(400, {'error': 'нужен номер заказа'})
            return self.send(*self.board.order_to_plan(ident, self.user))
        if self.path == '/api/watch-mismatch':  # queue «Ложная версия»: the watcher candidate is not our package's
            name, version = str(body.get('package', '')), str(body.get('version', '')).strip()
            url, reason = str(body.get('url', '') or '').strip(), str(body.get('reason', '')).strip()
            if not re.fullmatch(r'[\w.+-]+', name) or not re.fullmatch(r'[\w.+~*?-]+', version) or not reason:
                return self.send(400, {'error': 'нужны пакет, версия и причина'})
            return self.send(200, self.board.watch_mismatch(name, version, url[:1000], reason[:2000], self.user))
        if self.path == '/api/mentee-update':
            name = str(body.get('package', ''))
            if not re.fullmatch(r'[\w.+-]+', name):
                return self.send(400, {'error': 'нужен пакет'})
            return self.send(200, self.board.mentee_update(name, self.user))
        if self.path == '/api/mentee-review-send':
            try:
                task = int(body.get('task'))
            except (TypeError, ValueError):
                return self.send(400, {'error': 'bad request'})
            text = str(body.get('text', '')).strip()
            if not text:
                return self.send(400, {'error': 'нужен текст для сопровождающего'})
            return self.send(*self.board.mentee_review_send(task, text[:8000], self.user))
        if self.path in ('/api/mentee-approve', '/api/mentee-review'):
            try:
                task = int(body.get('task'))
            except (TypeError, ValueError):
                return self.send(400, {'error': 'bad request'})
            if self.path == '/api/mentee-approve':
                message = str(body.get('message', '')).strip()
                if not message:
                    return self.send(400, {'error': 'нужен текст одобрения (-m)'})
                code, result = self.board.mentee_approve(task, message, self.user)
            else:
                code, result = self.board.mentee_review_request(task, self.user)
            return self.send(code, result)
        if self.path == '/api/rdeps-task':
            try:
                task = int(body.get('task'))
            except (TypeError, ValueError):
                return self.send(400, {'error': 'нужен номер задачи'})
            return self.send(*self.board.rdeps_task_start(task, bool(body.get('force')), self.user))
        if self.path == '/api/pr-rework':  # /prs «Переделать»: the session's agent reworks the PR
            url, text = upstream_prs.pr_url(str(body.get('url', ''))), str(body.get('text', '')).strip()
            if not url or not text:
                return self.send(400, {'error': 'нужны PR и комментарий'})
            pr = next((p for p in upstream_prs.pr_list(self.board.directory) if p['url'] == url), {})
            stamp = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
            for name in pr.get('packages', []):
                with open(HISTORY / f'{name}.md', 'a') as stream:
                    stream.write(f"- Комментарий пользователя{' ' + self.user if self.user else ''} («Переделать» PR {url}, "
                                 f"{stamp}): {' '.join(text.split())}\n")
            with locked(self.board.directory / 'evidence/pr-reworks.json', {}) as reworks:  # the answer comes here
                reworks[url] = {'status': 'requested', 'text': text, 'user': self.user,
                                'at': datetime.now(timezone.utc).isoformat(timespec='seconds')}
            return self.send(200, self.board.event('pr-rework', None, url=url, repo=pr.get('repo'), title=pr.get('title'),
                                                   packages=pr.get('packages', []), tasks=pr.get('tasks', []),
                                                   depends_on=[d['url'] for d in pr.get('depends_on', [])],
                                                   text=text, user=self.user))
        if self.path == '/api/gitery-cleanup':  # «Убрать опубликованные» in the quota table: gitery-cleanup.py --delete
            if body.get('rescan'):
                self.board.gitery_scan(force=True)
                return self.send(200, {'scanning': True})
            code, answer = self.board.gitery_delete([str(n) for n in body.get('names', []) if re.fullmatch(r'[\w.+-]+', str(n))],
                                                    self.user)
            return self.send(code, answer)
        if self.path == '/api/pr-archive':  # /prs «В архив» / «Из архива»: hidden from the other categories
            url = upstream_prs.pr_url(str(body.get('url', '')))
            if not url:
                return self.send(400, {'error': 'нужна ссылка на PR'})
            return self.send(200, {'archived': self.board.pr_archive(url, bool(body.get('archive', True)), self.user)})
        if self.path == '/api/pr-dep':  # this PR needs that one first (or drop the link)
            try:
                record = upstream_prs.set_dep(str(body.get('url', '')), str(body.get('on', '')),
                                              bool(body.get('remove')))
            except ValueError as error:
                return self.send(400, {'error': str(error)})
            return self.send(200, record)
        if self.path == '/api/agent-bump':  # «Поднять приоритет»: the waiting agent job goes first in the queue
            ident = str(body.get('id', ''))
            if not re.fullmatch(r'[\w.+-]+', ident):
                return self.send(400, {'error': 'bad id'})
            result = subprocess.run([sys.executable, str(ROOT / 'bin/board-agents.py'), 'bump', ident],
                                    capture_output=True, text=True, timeout=60)
            self.board.event('agent-bump', None, id=ident, user=self.user, rc=result.returncode,
                             output=(result.stdout + result.stderr).strip()[-500:])
            return self.send(200 if result.returncode == 0 else 409,
                             {'ok': result.returncode == 0, 'error': result.stderr.strip()[-300:]})
        if self.path == '/api/upstream-pr':
            # card upstream fix: action "pr" (prepare and send the PR) or "link" (post the PR link to the bugs)
            try:
                task, index = int(body.get('task')), int(body.get('index'))
            except (TypeError, ValueError):
                return self.send(400, {'error': 'bad request'})
            action = str(body.get('action', 'pr'))
            if action not in ('pr', 'link'):
                return self.send(400, {'error': 'bad action'})
            code, result = self.board.upstream_request(task, index, action, self.user)
            return self.send(code, result)
        if self.path == '/api/bug-reply-decline':
            name = str(body.get('package', ''))
            try:
                bug = int(body.get('bug'))
            except (TypeError, ValueError):
                bug = 0
            if not re.fullmatch(r'[\w.+-]+', name) or bug <= 0:
                return self.send(400, {'error': 'нужны пакет и номер бага'})
            result = self.board.bug_reply_decline(name, bug, self.user)
            return self.send(409 if result.get('ok') is False else 200, result)
        if self.path == '/api/bug-reply':
            name, text = str(body.get('package', '')), str(body.get('text', '')).strip()
            try:
                bug = int(body.get('bug'))
            except (TypeError, ValueError):
                bug = 0
            if not re.fullmatch(r'[\w.+-]+', name) or not bug or not text:
                return self.send(400, {'error': 'нужны пакет, баг и текст'})
            after = body.get('after')
            after = int(after) if str(after or '').isdigit() else None
            result = self.board.bug_reply(name, bug, text, bool(body.get('close')), self.user, after)
            return self.send(409 if result.get('ok') is False else 200, result)
        if self.path == '/api/bug-separate':
            name = str(body.get('package', ''))
            try:
                bug = int(body.get('bug'))
            except (TypeError, ValueError):
                bug = 0
            if not re.fullmatch(r'[\w.+-]+', name) or not bug:
                return self.send(400, {'error': 'нужны пакет и баг'})
            result = self.board.bug_separate(name, bug, self.user, bool(body.get('undo')))
            return self.send(409 if result.get('ok') is False else 200, result)
        if self.path == '/api/bug-fix':
            name, text = str(body.get('package', '')), str(body.get('text', '')).strip()
            try:
                ids = sorted({int(bug) for bug in body.get('bugs', [])})
            except (TypeError, ValueError):
                ids = []
            if not re.fullmatch(r'[\w.+-]+', name) or not ids:
                return self.send(400, {'error': 'нужны пакет и номера багов'})
            return self.send(200, self.board.bug_fix(name, ids, text, self.user))
        if self.path == '/api/package-ignore':
            name, text = str(body.get('package', '')), str(body.get('text', '')).strip()
            if not re.fullmatch(r'[\w.+-]+', name):
                return self.send(400, {'error': 'нужен пакет'})
            stamp = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
            with open(HISTORY / f'{name}.md', 'a') as stream:
                stream.write(f"- Не проверять (пользователь{' ' + self.user if self.user else ''}, {stamp})"
                             + (f": {' '.join(text.split())}" if text else '') + "\n")
            self.board.ignore(name, text)
            return self.send(200, self.board.event('ignore', None, package=name, text=text, user=self.user))
        if self.path == '/api/package-unignore':  # «Вернуть» on /ignored: the queue checks the package again
            name = str(body.get('package', ''))
            if not re.fullmatch(r'[\w.+-]+', name):
                return self.send(400, {'error': 'нужен пакет'})
            if not self.board.unignore(name):
                return self.send(404, {'error': f'{name} нет в списке «Не проверять»'})
            stamp = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
            with open(HISTORY / f'{name}.md', 'a') as stream:
                stream.write(f"- Снова проверять (пользователь{' ' + self.user if self.user else ''}, {stamp})\n")
            return self.send(200, self.board.event('unignore', None, package=name, user=self.user))
        if self.path == '/api/package-hold':
            name, text = str(body.get('package', '')), str(body.get('text', '')).strip()
            if not re.fullmatch(r'[\w.+-]+', name) or not text:
                return self.send(400, {'error': 'нужны пакет и комментарий'})
            stamp = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
            with open(HISTORY / f'{name}.md', 'a') as stream:
                stream.write(f"- Отложено пользователем{' ' + self.user if self.user else ''} ({stamp}): {' '.join(text.split())}\n")
            self.board.hold(name, text)
            return self.send(200, self.board.event('hold', None, package=name, text=text, user=self.user))
        if self.path == '/api/package-rework':
            name, text = str(body.get('package', '')), str(body.get('text', '')).strip()
            if not re.fullmatch(r'[\w.+-]+', name) or not text:
                return self.send(400, {'error': 'нужны пакет и комментарий'})
            with open(HISTORY / f'{name}.md', 'a') as stream:
                stamp = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
                stream.write(f"- Комментарий пользователя{' ' + self.user if self.user else ''} («Переделать» в очереди, {stamp}): {' '.join(text.split())}\n")
            return self.send(200, self.board.event('rework', None, package=name, text=text, user=self.user))
        if self.path == '/api/queue-refresh':
            self.board.refresh_manifest(force=True)
            return self.send(200, {'started': True})
        if self.path == '/api/branch-resync':  # the branch copy follows the newer Sisyphus release
            try:
                task = int(body.get('task'))
            except (TypeError, ValueError):
                return self.send(400, {'error': 'bad task'})
            rows, _ = self.board.gita_ls(force=True)
            rc, log = BRANCH.resync(task, rows)
            self.board.event('branch-resync', task, rc=rc, output='\n'.join(log)[-3000:], user=self.user)
            self.board.branch_cache = None
            return self.send(200 if rc == 0 else 500, {'rc': rc, 'output': '\n'.join(log)})
        if self.path == '/api/branch-send':
            names = [str(n) for n in body.get('packages', []) if re.fullmatch(r'[\w.+-]+', str(n))]
            copies = [str(n) for n in body.get('copies', []) if re.fullmatch(r'[\w.+-]+', str(n))]
            deletes = [str(n) for n in body.get('deletes', []) if re.fullmatch(r'[\w.+-]+', str(n))]
            code, result = self.board.branch_send(str(body.get('branch', '')), names,
                                                  str(body.get('message', '')).strip(), self.user, copies, deletes,
                                                  body.get('foreign_ok') is True)
            return self.send(code, result)
        if self.path == '/api/branch-check':
            names = [str(n) for n in body.get('packages', []) if re.fullmatch(r'[\w.+-]+', str(n))]
            return self.send(*self.board.branch_check(str(body.get('branch', '')), names))
        if self.path == '/api/branch-watch':
            name = str(body.get('package', ''))
            if not re.fullmatch(r'[\w.+-]+', name) or body.get('action') not in ('add', 'exclude'):
                return self.send(400, {'error': 'bad request'})
            return self.send(*self.board.branch_watch(name, body['action']))
        if self.path == '/api/decision':
            ident, answer = str(body.get('id', '')), str(body.get('answer', '')).strip()
            text = str(body.get('text', '')).strip()
            if not ident or not (answer or text):
                return self.send(400, {'error': 'нужен вариант или комментарий'})
            code, result = self.board.answer_decision(ident, answer or 'свой ответ', text, self.user)
            return self.send(code, result)
        if self.path == '/api/group-commit':
            try:
                tasks = [int(task) for task in body.get('tasks', [])]
            except (ValueError, TypeError):
                return self.send(400, {'error': 'bad request'})
            code, result = self.board.group_commit(tasks, str(body.get('message', '')).strip(), self.user)
            return self.send(code, result)
        try:
            task = int(body['task'])
        except (ValueError, KeyError, TypeError):
            return self.send(400, {'error': 'bad request'})
        if self.path == '/api/commit':
            code, result = self.board.commit(task, self.user, str(body.get('message', '')).strip())
            self.send(code, result)
        elif self.path in ('/api/run', '/api/gcommit', '/api/rm', '/api/cancel'):
            action = {'/api/run': 'run', '/api/gcommit': 'commit', '/api/rm': 'rm', '/api/cancel': 'cancel'}[self.path]
            code, result = self.board.action(task, action, str(body.get('message', '')).strip(), self.user)
            self.send(code, result)
        elif self.path == '/api/task-return':
            code, result = self.board.task_return(task, str(body.get('package', '')).strip(),
                                                  str(body.get('text', '')).strip(), self.user)
            self.send(code, result)
        elif self.path == '/api/bug-dep':  # «Ждёт бага»: the task waits for an ALT Bugzilla bug (or drop it)
            try:
                deps = bug_deps.set_dep(self.board.directory, task, body.get('bug', ''),
                                        str(body.get('note', '')).strip(), self.user or '', bool(body.get('remove')))
            except ValueError as error:
                return self.send(400, {'error': str(error)})
            self.send(200, {'bug_deps': deps})
        elif self.path == '/api/rework':
            text = str(body.get('text', '')).strip()
            if not text:
                return self.send(400, {'error': 'пустой комментарий'})
            self.board.note_history(task, text, self.user)
            self.send(200, self.board.event('rework', task, text=text, user=self.user))
        else:
            self.send(404, {'error': 'not found'})


PAGE = r'''<!doctype html>
<html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><link rel="icon" type="image/svg+xml" href="/static/icon.svg"><link rel="icon" type="image/png" sizes="32x32" href="/static/icon-32.png">
<title>Задачи на проверку</title>
<script>
// The page's periodic loads run only while the tab is visible (a hidden tab asked the board, and through it
// git.altlinux.org / rdb.altlinux.org, every few seconds); user activity is reported so the board's own
// polls go back to their base intervals (poll_backoff.py). A tab shown again loads at its next tick.
(()=>{const si=window.setInterval.bind(window);
 window.setInterval=(f,ms,...a)=>si(()=>{if(!document.hidden)(typeof f==='function'?f(...a):(0,eval)(f))},ms);
 let last=0;const ping=()=>{const n=Date.now();if(n-last<30000)return;last=n;
  try{fetch('/api/activity',{method:'POST',keepalive:true,headers:{'Content-Type':'application/json'},body:'{}'})}catch(e){}};
 ['click','keydown'].forEach(e=>addEventListener(e,ping,true));addEventListener('focus',ping);
 document.addEventListener('visibilitychange',()=>{if(!document.hidden)ping()});})();
// Apply layout before the first paint; keep older navigation preferences usable.
(()=>{let prefs={mode:'left',size:'labels'};
 try{const saved=JSON.parse(localStorage.getItem('rbNavigation')||'{}');
  if(['overlay','left','right'].includes(saved?.mode))prefs.mode=saved.mode;
  else if(saved?.mode==='burger')prefs.mode='overlay';
  if(saved?.size==='icons')prefs.size='icons'}catch(e){}
 window.packboatNavigation=prefs;
 document.documentElement.dataset.navMode=prefs.mode;document.documentElement.dataset.navSize=prefs.size;
})();
</script>
<style>
:root{--btn:#eef1f6;--btnh:#e2e8f2;--bg:#f6f7f9;--card:#fff;--ink:#1d2330;--mute:#667085;--line:#e3e6eb;--accent:#2f6fde;--ok:#1f9d55;--warn:#c27c0e;--bad:#c4372f;--perm:#7a4fd0;
--l1:#e7f6ec;--l1i:#1f7a44;--l2:#fff4e0;--l2i:#9a6108;--l3:#fde8e7;--l3i:#a83229;--l4:#e6effc;--l4i:#1f4f9a}
@media (prefers-color-scheme:dark){:root{--btn:#2a303a;--btnh:#333b47;--bg:#14171c;--card:#1d2128;--ink:#e6e8ec;--mute:#98a2b3;--line:#2e333c;--accent:#6a9cff;--perm:#b393ff;
--l1:#173826;--l1i:#7fd6a2;--l2:#3a2d12;--l2i:#f0c06a;--l3:#3d1d1b;--l3i:#f39a93;--l4:#16263d;--l4i:#8fb8f0}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif}
:root{--nav-width:248px;--nav-left-offset:0px;--nav-right-offset:0px;--topbar-height:56px}
:root[data-nav-size=icons]{--nav-width:64px}
:root[data-nav-mode=left]{--nav-left-offset:var(--nav-width)}
:root[data-nav-mode=right]{--nav-right-offset:var(--nav-width)}
body{padding:var(--topbar-height) var(--nav-right-offset) 0 var(--nav-left-offset)}
main{max-width:1440px;margin:0 auto;padding:24px 16px 48px}
@media (max-width:768px){:root[data-nav-mode]{--nav-left-offset:0px;--nav-right-offset:0px}}
/* the two task tables of /tasks: same width and columns */table.tt{width:100%;table-layout:fixed}table.tt col.ct{width:165px}table.tt col.cs{width:240px}table.tt col.ca{width:200px}table.tt td{overflow-wrap:anywhere}table.tt td:first-child{white-space:nowrap;overflow-wrap:normal}.apr{color:var(--ok)}
:is([data-view=review],[data-view=tasks]) :is(.quotabox[data-compact],#stands){display:none}.pkt td.dk{white-space:nowrap;font-size:12px}.pkt td.sis{font-size:12px;white-space:nowrap}.qbar{display:inline-block;position:relative;width:120px;height:8px;background:var(--line,#ddd);border-radius:4px;vertical-align:middle;margin-left:6px}.qbar span{position:absolute;left:0;top:0;bottom:0;background:#c33;border-radius:4px}.qbar i{position:absolute;top:-3px;bottom:-3px;width:2px;background:#333}table.quota tr.alarm td{color:#b00}.quotacard{margin:0 0 12px;line-height:1.7}.quotacard .alarm{color:#b00}.quotacard .warn{color:#a60}.quotacard a{font-size:13px;margin-left:6px}table.quota tr.warn td{color:#a60}
.layout{display:block;min-width:0}
#queue,#mybugs,[data-view=main] #reviewsec,[data-view=main] #taskssec,[data-view=tasks] #reviewsec,[data-view=review] #taskssec{display:none}
:is([data-view=review],[data-view=tasks]) :is(#work,#decsec,#reviewlink,#taskslink),:is([data-view=updates],[data-view=bugs]) #center{display:none}
[data-view=updates] #queue,[data-view=bugs] #mybugs{display:block}
#reviewlink,#taskslink{margin:8px 0 10px;font-size:15px}#reviewlink a.big{font-weight:600}
#queue,#mybugs{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px 18px}
#queue h3{font-size:13px;margin:12px 0 4px;color:var(--mute);text-transform:uppercase;letter-spacing:.03em;cursor:pointer}
#queue h3:first-child{margin-top:0}
.qi{padding:5px 0;border-bottom:1px solid var(--line);font-size:13px}.qi:last-child{border-bottom:0}
.qi .n{font-weight:600}.qi .v{color:var(--mute);font-variant-numeric:tabular-nums}.qi .r{color:var(--mute);font-size:12px}
.qc{display:none}.qopen .qc{display:block}
header{display:flex;align-items:baseline;gap:16px;flex-wrap:wrap;margin:32px 0 14px}
h1,h2{font-size:22px;font-weight:700;margin:0}h2{margin:32px 0 14px}.mute{color:var(--mute);font-size:13px}
button{font:inherit;border-radius:8px;border:1px solid var(--line);background:var(--btn);color:var(--ink);padding:7px 14px;cursor:pointer}
button:hover{border-color:var(--accent);background:var(--btnh);box-shadow:0 0 0 1px var(--accent)}
button.primary:hover{background:var(--ok);border-color:var(--accent);box-shadow:0 0 0 2px var(--accent);filter:brightness(1.08)}
button:disabled:hover{box-shadow:none;border-color:var(--line);filter:none}button.primary{background:var(--ok);border-color:var(--ok);color:#fff}
button:disabled{opacity:.5;cursor:default}
.cards{display:grid;gap:14px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px 18px}
.top{display:flex;gap:12px;align-items:center;flex-wrap:wrap}
.task{font-weight:650;font-size:16px;font-variant-numeric:tabular-nums}
.pkgs{font-weight:600}
.badge{font-size:12px;padding:2px 9px;border-radius:999px;font-weight:600;white-space:nowrap}
.lv-version{background:var(--l1);color:var(--l1i)}.lv-spec{background:var(--l2);color:var(--l2i)}.lv-rework{background:var(--l3);color:var(--l3i)}.lv-new{background:var(--l4);color:var(--l4i)}.lv-removal{background:var(--bad);color:#fff;font-weight:700;text-transform:uppercase;letter-spacing:.03em}.pkdel{color:var(--bad);font-weight:700}.cveb{background:var(--bad);color:#fff;font-weight:700}.lv-test{background:transparent;color:var(--mute);border:1px dashed var(--mute)}
.st{font-size:12px;font-weight:600;color:var(--mute);border:1px solid var(--line);padding:1px 8px;border-radius:6px}
.st.TESTED{color:var(--ok);border-color:var(--ok)}.st.FAILED{color:var(--bad);border-color:var(--bad)}.st.EPERM{color:var(--perm);border-color:var(--perm)}
.st.BUILDING,.st.AWAITING,.st.PENDING,.st.COMMITTING{color:var(--warn);border-color:var(--warn)}
.comment{margin:10px 0 12px;white-space:pre-wrap}
.actions{display:flex;gap:8px;flex-wrap:wrap;align-items:center}.spacer{flex:1}
a{color:var(--accent)}
table{width:100%;border-collapse:collapse;background:var(--card);border:1px solid var(--line);border-radius:12px;overflow:hidden}
td,th{padding:8px 10px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top;font-size:14px}
th{color:var(--mute);font-weight:600;font-size:12px}tr:last-child td{border-bottom:0}
.sub{word-break:break-word}
dialog{border:1px solid var(--line);border-radius:12px;background:var(--card);color:var(--ink);width:min(560px,92vw);padding:18px}
dialog::backdrop{background:rgba(0,0,0,.35)}textarea{width:100%;min-height:140px;font:inherit;padding:10px;border-radius:8px;border:1px solid var(--line);background:var(--bg);color:var(--ink)}
pre{white-space:pre-wrap;font-size:13px;background:var(--bg);padding:10px;border-radius:8px;max-height:50vh;overflow:auto}
button.sm{padding:3px 9px;font-size:13px;margin:0 3px 3px 0}button.danger{color:var(--bad)}button.danger:hover{border-color:var(--bad)}
.acts{white-space:nowrap}td.acts>button{display:block;width:100%;margin:0 0 5px}td.acts>button:last-child{margin-bottom:0}.add{color:var(--ok)}.del{color:var(--bad)}.hunk{color:var(--accent)}.file{font-weight:700}
dialog#hist{width:min(1180px,96vw)}
.hmd{font-size:14px;line-height:1.5;overflow-wrap:anywhere;word-break:break-word}.hmd p{margin:4px 0}
.hbar{position:sticky;top:-18px;z-index:3;background:var(--card);padding:10px 0 8px;margin:-4px 0 8px;display:flex;gap:8px;align-items:center;flex-wrap:wrap;border-bottom:1px solid var(--line)}
.hbar input[type=search]{flex:1;min-width:160px;padding:5px 10px;border:1px solid var(--line);border-radius:8px;background:var(--bg);color:var(--ink);font:inherit}
.hbar button.sm{margin:0}.hnl{display:flex;gap:4px;align-items:center;white-space:nowrap;color:var(--mute);font-size:13px}
.hsec{border:1px solid var(--line);border-radius:10px;margin:0 0 10px}
.hsec>summary{cursor:pointer;padding:8px 12px;font-weight:600;list-style:none;display:flex;gap:10px;align-items:baseline;justify-content:space-between}
.hsec>summary::-webkit-details-marker{display:none}.hsec>summary .hst::before{content:"▸ ";color:var(--mute)}.hsec[open]>summary .hst::before{content:"▾ "}
.hsec[open]>summary{border-bottom:1px solid var(--line);background:var(--bg);border-radius:10px 10px 0 0}
.hcnt{color:var(--mute);font-weight:400;font-size:12px}.hbody{padding:6px 12px 10px}
.hh{margin:12px 0 4px;font-size:14px;color:var(--mute);text-transform:none}.hh1{font-size:16px;color:var(--ink)}
.hli{position:relative;margin:3px 0;padding-left:calc(14px + var(--l,0)*18px)}
.hli::before{content:"•";position:absolute;left:calc(2px + var(--l,0)*18px);color:var(--mute)}
.hli.l2::before,.hli.l4::before{content:"–"}.hnum{color:var(--mute);margin-left:-12px}
.hli .hli{margin-left:0}.hcont{padding-left:calc(14px + var(--l,1)*18px);color:var(--ink)}
.hdate{font:12px ui-monospace,SFMono-Regular,Menlo,monospace;color:var(--mute);margin-right:6px;white-space:nowrap}
.hdec{margin:6px 0 6px calc(var(--l,0)*18px);padding:7px 11px 7px 12px;border-left:4px solid var(--accent);background:color-mix(in srgb,var(--accent) 9%,var(--card));border-radius:0 8px 8px 0}
.hdec::before{display:none}.hdl{font-weight:700;color:var(--accent);font-size:12px;text-transform:uppercase;letter-spacing:.03em}
.hdq{margin:2px 0;color:var(--mute)}.hda{font-weight:600}
.hbadge{display:inline-block;font-size:12px;font-weight:600;padding:0 7px;border-radius:9px;border:1px solid var(--line)}
.hb-new{color:var(--ok);border-color:var(--ok)}.hb-del{color:var(--mute)}
.hs{font-size:12px;font-weight:700;padding:0 6px;border-radius:5px;border:1px solid currentColor;white-space:nowrap}
.hs-bad{color:var(--bad)}.hs-ok{color:var(--ok)}.hs-perm{color:var(--perm)}.hs-warn{color:var(--warn)}.hs-acc{color:var(--accent)}
.herr{color:var(--bad);background:color-mix(in srgb,var(--bad) 10%,transparent);border-radius:4px;padding:0 3px}
.hmd code{font:12.5px ui-monospace,SFMono-Regular,Menlo,monospace;background:var(--bg);border:1px solid var(--line);border-radius:4px;padding:0 4px}
.hmd code.hpath{color:var(--accent)}.hmd code.hhash{color:var(--mute)}
.hmd a.ht,.hmd a.hb,.hmd a.hu-link{text-decoration:none;font-weight:600}.hmd a.hg{font-size:11px;color:var(--mute);margin-left:1px;text-decoration:none}
.hmd a.hb{color:var(--warn)}.hmd a.hu-link{font-weight:400;text-decoration:underline;text-decoration-color:var(--line)}
.htw{overflow-x:auto;margin:6px 0}.ht-tab{border-collapse:collapse;width:100%;font-size:13px;border:0;background:transparent}
.ht-tab th,.ht-tab td{border:1px solid var(--line);padding:4px 8px;vertical-align:top;text-align:left}.ht-tab th{background:var(--bg);color:var(--mute)}
pre.hcode,pre.hraw{white-space:pre-wrap;word-break:break-word;max-height:none;margin:6px 0}
.hq{margin:4px 0;padding:2px 10px;border-left:3px solid var(--line);color:var(--mute)}
.spin{display:inline-block;width:14px;height:14px;border:2px solid var(--line);border-top-color:var(--accent);border-radius:50%;animation:sp .8s linear infinite;vertical-align:-2px;margin-right:6px}@keyframes sp{to{transform:rotate(360deg)}}
.rework{border-left:3px solid var(--warn);padding:6px 10px;margin:0 0 12px;background:var(--bg);border-radius:6px;font-size:14px}
.rework.rw-working{border-color:var(--accent)}.rework.rw-done{border-color:var(--ok)}.rework .rwans{white-space:pre-wrap;margin-top:4px}.rework>div{white-space:pre-wrap}.rwlog{font-size:14px;margin:-6px 0 12px}.rwlog summary{cursor:pointer;color:var(--mute)}.rwlog .rework{margin:6px 0 0}
button.filt{cursor:pointer;border:1px solid transparent;font:inherit;font-size:12px}button.filt.on{border-color:currentColor;box-shadow:0 0 0 1px currentColor}button.filt.busy{animation:filtblink 1.2s ease-in-out infinite;cursor:progress}@keyframes filtblink{50%{opacity:.35}}
.stale{opacity:.45;text-decoration:line-through}
.kids{margin:-6px 0 12px 28px;border-left:3px solid var(--line,#ccc);padding-left:10px}.card .fold{margin-left:6px;padding:0 6px;line-height:1.2}
.rework.ahead{border-left-color:var(--bad)}
.card.testrb{border:1px dashed var(--accent);background:var(--bg)}.badge.trb{background:var(--accent);color:#fff;margin-right:6px}.badge.trb a{color:#fff}
.brb.sis{background:var(--line);color:var(--ink)}.top>.brb:first-child{margin-left:0}
.topbar .brand{display:inline-flex;align-items:center;gap:8px;position:relative}.topbar .brand img{border-radius:6px;display:block}/* expanded logo preview */
.topbar .logopop{display:none;position:absolute;top:calc(100% + 8px);left:-8px;z-index:60;padding:6px;background:var(--card);border:1px solid var(--line);border-radius:12px;box-shadow:0 12px 32px rgba(0,0,0,.25)}.topbar .logopop img{width:min(270px,70vw);height:auto;border-radius:8px}.topbar .brand .ic:hover+.logopop{display:block}
.topbar{position:fixed;inset:0 0 auto;z-index:20;display:flex;gap:16px;align-items:center;flex-wrap:wrap;margin:0;padding:8px 16px;background:var(--card);border-bottom:1px solid var(--line);font-size:14px}.topbar .watch{display:inline-flex;align-items:center;gap:6px;font-size:13px;color:var(--mute);text-decoration:none;white-space:nowrap;padding:2px 8px;border-radius:8px}.topbar .watch.warn{color:var(--ink);background:color-mix(in srgb,orange 18%,transparent)}.topbar .watch.alarm{color:var(--ink);background:color-mix(in srgb,red 16%,transparent)}.topbar .watch .dot{width:8px;height:8px;border-radius:50%;display:inline-block}.topbar .watch .dot.ok{background:#2a2}.topbar .watch .dot.bad{background:#c33}.topbar .watch .dot.warn{background:#e80}.topbar .watch .wst{font-style:italic;display:inline-block;max-width:34ch;overflow:hidden;text-overflow:ellipsis;vertical-align:bottom}.topbar .brand{font-weight:700;font-size:15px;color:var(--ink);text-decoration:none;white-space:nowrap}.tab{display:flex;gap:12px;align-items:center;min-height:40px;padding:8px 12px;border-radius:8px;color:var(--mute);text-decoration:none;font-weight:500;white-space:nowrap}.tab:hover{color:var(--ink);background:var(--btn)}.tab.on{color:var(--accent);background:color-mix(in srgb,var(--accent) 12%,transparent);font-weight:600}
.tab:focus-visible,.topbar .brand:focus-visible,.nav-button:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.nav-icon{width:20px;height:20px;flex:none;fill:none;stroke:currentColor;stroke-width:1.7;stroke-linecap:round;stroke-linejoin:round}
.nav-button{display:inline-flex;align-items:center;justify-content:center;gap:12px;min-width:40px;min-height:40px;padding:8px;flex:none}
#nav-menu{position:fixed;inset:var(--topbar-height) auto 0 0;margin:0;width:var(--nav-width);max-width:calc(100vw - 32px);height:calc(100vh - var(--topbar-height));height:calc(100dvh - var(--topbar-height));max-height:none;padding:8px;border:0;border-right:1px solid var(--line);border-radius:0;background:var(--card);color:var(--ink);box-shadow:none;z-index:10}
:root[data-nav-mode=right] #nav-menu:not(:modal){inset-inline: auto 0;border-right:0;border-left:1px solid var(--line)}
#nav-menu[open]{display:flex;flex-direction:column;gap:12px}
#nav-menu::backdrop{background:rgba(0,0,0,.4)}
#nav-menu:modal{box-shadow:8px 0 32px rgba(0,0,0,.2)}
#nav-menu .nav-heading{display:flex;align-items:center;justify-content:flex-end;min-height:40px}
#nav-collapse{border:0;background:transparent;color:var(--mute);box-shadow:none}
#nav-collapse:hover,#nav-collapse:focus-visible{background:var(--btn);color:var(--ink)}
#nav-menu .tabs{display:flex;flex:1;flex-direction:column;gap:4px;overflow-y:auto;min-height:0;overscroll-behavior:contain;padding:2px}
#nav-menu .tab{flex-shrink:0}
#nav-menu .tab .nav-label{min-width:0;white-space:normal}
@media (min-width:769px){:root[data-nav-size=icons] #nav-menu .nav-label{display:none}:root[data-nav-size=icons] #nav-menu .tab{justify-content:center;padding-inline:4px}}
:root[data-nav-size=icons] #nav-menu:not(:modal) #nav-collapse .nav-icon{transform:rotate(180deg)}
#nav-menu .nav-pins{display:flex;flex-wrap:wrap;justify-content:center;gap:4px;border-top:1px solid var(--line);padding-top:8px}
#nav-menu .nav-pins [aria-pressed=true]{background:color-mix(in srgb,var(--accent) 12%,transparent);color:var(--accent);border-color:var(--accent)}
:root[data-nav-mode=overlay] #nav-menu:not(:modal){display:none}
:root:not([data-nav-mode=overlay]) #nav-toggle{display:none}
@media (max-width:768px){#nav-menu:not(:modal){display:none}#nav-menu:modal{width:248px}:root[data-nav-mode] #nav-toggle{display:inline-flex}}
#nav-settings{width:min(460px,calc(100vw - 32px));color:var(--ink)}
#nav-settings label{display:block;margin:16px 0}
#nav-settings select{display:block;width:100%;margin-top:6px;font:inherit;color:var(--ink);background:var(--card);border:1px solid var(--line);border-radius:6px;padding:8px}
#nav-settings .nav-settings-actions{display:flex;justify-content:flex-end}
.topbar [hidden]{display:none}
@media (max-width:768px){.topbar{gap:6px 12px;padding:6px 12px}.topbar .brand,.topbar #upd{display:none}.topbar .watch{max-width:100%;white-space:normal}.topbar .watch .wst{max-width:22ch}}

#hist.wide{width:min(1200px,96vw);max-width:96vw}#hdiff pre.dhead{white-space:pre-wrap;margin:12px 0 6px;padding:8px 10px;background:var(--bg);border-radius:8px;font-size:13px}#hdiff table{width:100%;border:0;border-radius:0;background:transparent;overflow:visible}#hdiff td,#hdiff th{padding:0;border-bottom:0;vertical-align:baseline;font-size:12px}#hdiff .d2h-code-linenumber{padding:0 4px}
#hdiff .nf{border:1px solid var(--line);border-left:3px solid #3fb950;border-radius:6px;margin:8px 0;overflow:hidden}#hdiff .nfh{padding:6px 10px;background:var(--bg);font:13px ui-monospace,monospace;border-bottom:1px solid var(--line)}#hdiff .nfh .badge{margin-left:8px}
#hdiff .nfb{display:flex;overflow-x:auto}#hdiff .nfb pre{max-height:none;overflow:visible;margin:0;padding:6px 10px;font:12px/1.45 ui-monospace,monospace;background:transparent;border-radius:0}#hdiff .nfn{text-align:right;color:var(--mute);user-select:none;border-right:1px solid var(--line);flex:none}#hdiff .nfc{flex:1;white-space:pre}#hdiff .nfc code.hljs{padding:0;background:transparent;overflow:visible}#hdiff .nfc .hljs-variable{color:#0a7f6f}@media (prefers-color-scheme:dark){#hdiff .nfc .hljs-variable{color:#56d4bc}}#hdiff .nfc .ln{display:block;min-height:1.45em;padding-left:calc(var(--d)*14px);background:repeating-linear-gradient(to right,var(--line) 0 1px,transparent 1px 14px) no-repeat 3px 0/calc(var(--d)*14px) 100%}
.ftbfs{font-size:13px;margin:-4px 0 8px;color:var(--bad);font-weight:600}.ftbfs a{color:inherit}.badge.ftbfs{margin:0;background:var(--bad);color:#fff}
.upstream{font-size:13px;margin:-4px 0 12px}.upstream ul{margin:2px 0 0;padding-left:18px}.upstream .badge.ok{color:var(--ok)}.upstream .badge.bad{color:var(--bad)}
.bugs{font-size:13px;margin:-4px 0 12px}.bugs ul{margin:2px 0 0;padding-left:18px}.bugs li.bclose a{color:var(--ok)}.bugs summary{cursor:pointer}
#rf,#df{margin-left:auto;padding:5px 10px;border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--ink);font:inherit;font-size:14px;width:240px}
#qf,#bf{display:block;width:100%;box-sizing:border-box;margin:8px 0 4px;padding:6px 10px;border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--ink);font:inherit;font-size:14px}
.qi mark{background:var(--l2);color:inherit;border-radius:3px}
.auth-user{padding:4px 12px;border-radius:15px;font-weight:500;font-size:14px;white-space:nowrap}.auth-allowed{background:var(--l1);color:var(--l1i)}.auth-denied{background:var(--l3);color:var(--l3i)}
.auth-help{cursor:pointer;text-decoration:underline;color:var(--mute);font-size:14px}
body.noauth textarea,body.noauth #addname{opacity:.5;cursor:not-allowed}
.badge.acl{font-weight:normal}.badge.acl a{color:inherit}.badge.acl .acl-group{border-bottom:1px dotted;cursor:help}.badge.acl .acl-other{color:var(--perm)}
.card.ingroup{opacity:.55;filter:grayscale(1)}.card.ingroup button,.card.ingroup textarea,.card.ingroup input{pointer-events:none}
.card.bwait{opacity:.7;border-left:4px solid var(--ok)}.card.bwait .bw{font-weight:600;margin-bottom:6px;color:var(--ok)}
.card.ingroup .igroup{filter:none;font-weight:600;margin-bottom:6px}
body.noauth .actions button,body.noauth .opts button,body.noauth .acts button,body.noauth #gcommit,body.noauth .bw button,body.noauth #mybugs button.fix{opacity:.45;pointer-events:none}
.decision.busy{opacity:.55;cursor:progress}.decision.busy *{cursor:progress}.decision .comment{white-space:pre-wrap;margin:4px 0}.decision .comment.md{white-space:normal}.decision textarea{min-height:44px;margin:8px 0 0}.decision .opts{display:flex;gap:8px;flex-wrap:wrap;margin-top:8px}
.groupbar{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin:0 0 12px;font-size:14px}.card .sel{width:18px;height:18px;margin:0 2px 0 0;vertical-align:-3px;cursor:pointer}
#toast{position:fixed;right:16px;bottom:16px;max-width:420px;background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 14px;box-shadow:0 6px 24px rgba(0,0,0,.15);display:none;white-space:pre-wrap}
.legend{display:flex;gap:8px;flex-wrap:wrap}
.filterbar{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin:-4px 0 12px}.filterbar .legend{align-items:center}
.layout>div{margin-top:-32px}
.cmd summary{cursor:pointer}.cmd .comment{margin:8px 0}
.card.hl,tr.hl{outline:3px solid var(--accent);outline-offset:2px}.deps{font-size:14px;margin:0 0 8px}.gone{opacity:.45;filter:grayscale(1);pointer-events:none;position:relative}.gone.fade{opacity:0;transition:opacity .6s}.gonebadge{display:inline-block;margin:0 0 6px;padding:1px 8px;border-radius:999px;font-size:12px;background:var(--line);color:var(--ink)}.card{scroll-margin-top:calc(var(--tb,64px) + 12px)}.distros{font-size:13px;margin:-4px 0 12px;color:var(--ink)}.distros .seen{font-weight:600}.distros .warn{color:var(--warn)}.rdeps{font-size:13px;margin:-4px 0 12px;color:var(--ink)}.rdeps summary{cursor:pointer}.rdeps>div,.rdeps details>div{color:var(--mute)}.rdeps .rdh{color:var(--ink)}.rdeps summary{color:var(--ink)}
.docker{font-size:13px;margin:-4px 0 12px}.docker .ok{color:var(--ok)}.docker .bad,.docker.none{color:var(--bad)}.docker .det{color:var(--mute);font-size:12px;word-break:break-word}
.cards>.card{min-width:0}.pkts{font-size:13px;margin:-4px 0 12px}.pkts>summary{cursor:pointer}.pkts .ok{color:var(--ok)}.pkts .bad{color:var(--bad)}.pkts .warn{color:var(--warn)}.pkt{overflow-x:auto;margin-top:6px;border:1px solid var(--line);border-radius:8px;max-width:100%}.pkt table{width:100%;border:0;border-radius:0;background:transparent;overflow:visible}.pkt td,.pkt th{padding:3px 8px;font-size:13px;white-space:nowrap;vertical-align:top}.pkt tbody th{font-weight:600;color:var(--ink)}.pkt td.c{text-align:center}.pkt td.v,.pkt td.dv{white-space:normal;overflow-wrap:anywhere;min-width:5.5em;max-width:11em}.brb{margin-left:6px;padding:1px 8px;border-radius:10px;background:var(--brb,#7b4bd6);color:#fff;font-weight:650;font-size:13px;letter-spacing:.03em;vertical-align:2px}.pkt tr.pbad{background:var(--l3)}.pkt tr.pwarn{background:var(--l2)}.pkt .seen a{font-weight:600}.pkt .det{white-space:normal;color:var(--mute);font-size:12px;max-width:360px}.pkt .rdl>summary{cursor:pointer}.pkt .rdl>div{white-space:normal;min-width:260px;max-width:480px;color:var(--mute)}.pkt .rdl b{color:var(--ink);font-weight:600}.comment details.more{margin-top:4px}.comment details.more>summary{cursor:pointer;color:var(--accent);font-size:13px}
.work{margin:0 0 14px}.work table{margin:0}.work td{padding:3px 8px 3px 0;vertical-align:top}.work td.sub{font-size:12px;word-break:break-all}.work .st{white-space:nowrap}
@media (max-width:640px){td:nth-child(4),th:nth-child(4){display:none}}
@media (max-width:900px){#queue,#mybugs{position:static;max-height:none;overflow:visible}}
#mybugs .bi{padding:5px 0;border-bottom:1px solid var(--line);font-size:13px}#mybugs .bi .c{font-weight:600}#mybugs .bi .r{color:var(--mute);font-size:12px}#mybugs .bi.hot .c{color:var(--accent)}
#mybugs details.bg{border-bottom:1px solid var(--line);padding:4px 0}#mybugs details.bg summary{cursor:pointer;font-size:13px}#mybugs details.bg .bi{margin-left:14px}#mybugs details.bg.hot summary .c{color:var(--accent)}
#mybugs details.draft,.bugs details.draft{margin:3px 0;font-size:12px}#mybugs details.draft summary,.bugs details.draft summary{cursor:pointer;color:var(--accent)}#mybugs details.draft .dt,.bugs details.draft .dt{white-space:pre-wrap;background:var(--bg);border-radius:6px;padding:6px;margin:4px 0}
#mybugs .st.NEW,#mybugs .st.REOPENED{color:var(--bad);border-color:var(--bad)}
.queue-pause{background:#a51d2d;color:#fff;border:2px solid #e85563;border-radius:8px;padding:16px;margin:0 0 18px;overflow-wrap:anywhere}
.queue-pause strong{font-size:20px}.queue-pause p{margin:8px 0}.queue-pause a{color:#fff;font-weight:700;text-decoration:underline}
body:not([data-view="main"]) :is(.queue-pause,#tmp-space,#gpg-wait){display:none}
.gpg-wait{background:#fff3cd;color:#664d03;border:1px solid #e0b100;border-radius:8px;padding:8px 12px;margin:0 0 12px;overflow-wrap:anywhere}
.work-activity{min-width:260px;margin-top:5px}.work-stage{display:flex;align-items:center;gap:4px;color:var(--ink);font-size:13px}.work-pulse{width:7px;height:7px;background:var(--ok);border-radius:50%;display:inline-block;flex-shrink:0;animation:workPulse 2s ease-in-out infinite}.work-timeline{max-height:220px;overflow:auto;padding-left:22px;margin:7px 0}.work-timeline li{padding:3px 0;font-size:12px}.work-activity summary{cursor:pointer;margin-top:5px}.work-action-detail{white-space:pre-wrap;overflow-wrap:anywhere;max-height:110px;overflow:auto;font-size:11px;margin:4px 0}.work-cli-count,.work-cli{color:#9370db}.work-cli-count{font-size:12px;font-weight:600;margin-top:7px}.work-cli{border-left:3px solid #9370db;padding:4px 8px!important;background:color-mix(in srgb,#9370db 10%,transparent)}.work-cli-list ol{max-height:180px;overflow:auto;padding-left:20px}.work-cli-list summary{font-size:12px;cursor:pointer}.work-tokens{margin-top:7px;font-variant-numeric:tabular-nums}.work-tokens .mute{display:block}@keyframes workPulse{50%{opacity:.35}}@media(prefers-reduced-motion:reduce){.work-pulse{animation:none}}
.tmp-space.alarm{color:#b00}.tmp-space.warn{color:#a60}
</style></head><body><main>
@@NAV / Перечитать данные страницы (задачи, очередь, баги) без перезагрузки@@
<section id="queue-pause" class="queue-pause" role="alert" hidden><strong>Очередь на паузе — требуется вмешательство оператора</strong><p>Новые задания не запускаются. Уже работающие исполнители могут завершить работу.</p><p id="queue-pause-reason"></p><a id="queue-pause-decision" href="/#decsec">Открыть вопрос оператору</a></section>
<div id="gpg-wait" class="gpg-wait" role="status" hidden></div>
<div class="layout"><aside id="queue"><h1 id="qtitle">Очередь обновлений</h1><div class="mute" id="qrefresh" style="font-size:12px"></div><div class="legend" id="qmode" style="margin:6px 0"></div><input id="qf" type="search" aria-label="Поиск в очереди обновлений" placeholder="поиск: имя, причина, задача, «за pv»…" autocomplete="off"><div id="qlist"><span class="mute"><span class="spin"></span> очередь обновлений…</span></div></aside><div id="center">
<div class="quotabox" data-compact="1"></div><section id="tmp-space" hidden></section><div id="stands"></div><div id="work"><div class="mute"><span class="spin"></span> агенты и работа…</div></div>
<section id="decsec" hidden><header><h1>Требуется решение<span id="ndec"></span></h1><input id="df" type="search" placeholder="отбор: пакет, задача, текст…" autocomplete="off" title="Показать только вопросы, где пакет, номер задачи, заголовок или текст содержит этот текст (сохраняется в браузере)"></header><div id="decisions"></div></section>
<div id="reviewlink"></div><div id="taskslink"></div>
<section id="reviewsec"><header><h1>Задачи на проверку<span id="nreview"></span></h1><span class="legend" id="legend"></span></header><div class="filterbar"><span class="legend" id="blegend"></span><input id="rf" type="search" placeholder="отбор: пакет или номер задачи…" autocomplete="off" title="Показать только задачи, где название пакета или номер задачи содержит этот текст (сохраняется в браузере)"></div>
<div class="filterbar"><span class="legend" id="slegend"></span></div>
<div class="groupbar" id="groupbar"><span id="gsel">Отмечено: 0</span><button onclick="selectTested(this)" title="Отметить все задачи в состоянии TESTED для группового коммита">Отметить все TESTED</button><button onclick="clearSel()" title="Снять все отметки группового коммита">Снять</button><span class="spacer"></span><button class="primary" id="gcommit" disabled onclick="groupCommit(this)" title="Собрать отмеченные задачи в одну: gita new + add всех тегов + gita commit; исходные задачи удалятся после DONE">Commit одной задачей</button></div>
<div class="cards" id="review"><div class="card mute"><span class="spin"></span> загрузка задач из girar…</div></div>
</section>
<section id="taskssec"><div class="quotabox"></div><div class="filterbar"><span class="legend" id="tlegend"></span><input id="tf" type="search" placeholder="отбор: номер задачи, пакет, состояние…" autocomplete="off" title="Показать только задачи, где номер, пакеты или состояние содержат этот текст (сохраняется в браузере)"></div><h2 id="committedh">Отправлены на коммит<span id="ncommitted"></span></h2>
<table id="committedt" class="tt"><colgroup><col class="ct"><col><col class="cs"><col class="ca"></colgroup><thead><tr><th>Задача</th><th>Пакеты</th><th>Состояние</th><th></th></tr></thead><tbody id="committed"><tr><td colspan="4" class="mute"><span class="spin"></span> загрузка задач из girar…</td></tr></tbody></table>
<h2>Остальные задачи<span id="nother"></span></h2>
<table id="othert" class="tt"><colgroup><col class="ct"><col><col class="cs"><col class="ca"></colgroup><thead><tr><th>Задача</th><th>Пакеты</th><th>Состояние</th><th></th></tr></thead><tbody id="other"><tr><td colspan="4" class="mute"><span class="spin"></span> загрузка задач из girar…</td></tr></tbody></table></section>
</div><aside id="mybugs"><h1 id="btitle">Мои баги</h1><div class="mute" id="bmeta" style="font-size:12px"></div><input id="bf" type="search" aria-label="Поиск в моих багах" placeholder="поиск: пакет, номер, текст…" autocomplete="off"><div class="legend" id="bmode" style="margin:6px 0 0"></div><div class="legend" id="bstate" style="margin:6px 0"></div><div id="blist"><span class="mute"><span class="spin"></span> баги из RDB…</span></div></aside></div>
</main>
<dialog id="rework"><form method="dialog"><h3 style="margin:0 0 6px"><span id="rwtitle">Переделать</span> <span id="rwtask"></span></h3>
<p class="mute" style="margin-top:0;margin-bottom:10px">Комментарий уйдёт агенту.</p><textarea id="rwtext" placeholder="Что переделать… (Ctrl+Enter — отправить)"></textarea>
<div class="actions" style="margin-top:12px"><span class="spacer"></span><button value="cancel">Отмена</button><button id="rwsend" value="send" class="primary" title="Отправить комментарий агенту (Ctrl+Enter)">Отправить</button></div></form></dialog>
<dialog id="hist"><h3 style="margin:0 0 8px" id="htitle"></h3><div id="htext" class="hmd"></div><div id="hdiff"></div><div class="actions"><span class="spacer"></span><button onclick="hist.close()" title="Закрыть окно">Закрыть</button></div></dialog>
<dialog id="ask"><form method="dialog"><pre class="q" style="white-space:pre-wrap;font:inherit;margin:0 0 10px"></pre><textarea class="a" style="width:100%;min-height:60px"></textarea><div class="actions" style="margin-top:12px"><span class="spacer"></span><button value="cancel" class="c">Отмена</button><button value="ok" class="primary">OK</button></div></form></dialog>
<div id="toast"></div>
<script>
let FILTER='';try{FILTER=localStorage.getItem('rbFilter')||''}catch(e){}
let BFILTER='';try{BFILTER=localStorage.getItem('rbBranchFilter')||''}catch(e){}
let SFILTER='';try{SFILTER=localStorage.getItem('rbStateFilter')||''}catch(e){}
function setStateFilter(state){SFILTER=state;try{localStorage.setItem('rbStateFilter',state)}catch(e){}renderReview(true)}
function cardBranch(t){return ((t.live||{}).branch||t.branch||'sisyphus').toLowerCase()}
function rwExec(x){if(!x)return '';const job=x.job?` <a class="mute" href="/agent-logs?job=${encodeURIComponent(x.job)}">задание</a>`:'';
 const text=x.position?`в очереди агентов: ${x.position}-я из ${x.total}`:x.working?'исполнитель работает':
  ({open:'ждёт места в очереди',running:'исполнитель запускается','waiting-human':'ждёт ответа на вопрос'+(x.decision?' '+x.decision:''),'waiting-gpg':'ждёт подписи: выполни ! rpmbs -G',
    repair:'остановлено: нужна починка автоматики',session:'ждёт действия основной сессии',deferred:'отложено',done:'исполнитель закончил',linked:'объединено с другим событием'}[x.state]||x.state);
 return ` · <span class="rwexec" title="${esc(x.reason||'')}">${esc(text)}</span>${job}`}
function rwLog(t){const l=t.rework_log||[];return l.length?`<details class="rwlog"><summary>Прежние переделки · ${l.length}</summary>${l.map(r=>`<div class="rework rw-${esc(r.status||'done')}"><span class="mute">${esc((r.at||'').replace('T',' ').slice(0,16))}</span><div>${esc(r.text||'')}</div>${r.note?`<div class="rwans"><b>Ответ:</b> ${esc(r.note)}</div>`:'<div class="mute">ответ не записан — см. историю пакета</div>'}</div>`).join('')}</details>`:''}
// a filter button shows the new state at once and blinks until the redraw and the fresh state are done:
// the redraw is deferred one frame so the browser paints the button first; load() rebuilds the buttons
function filtBusy(btn,on){if(!btn)return;btn.parentElement.querySelectorAll('button.filt').forEach(b=>b.classList.remove('on'));if(on)btn.classList.add('on');btn.classList.add('busy')}
function filtLater(fn){requestAnimationFrame(()=>setTimeout(fn,0))}
function filtTitle(on,what){return on?'отбор включён — нажмите ещё раз, чтобы показать все':'показать только '+what}
function setBranchFilter(b,btn){BFILTER=BFILTER===b?'':b;try{localStorage.setItem('rbBranchFilter',BFILTER)}catch(e){};filtBusy(btn,!!BFILTER);filtLater(()=>{renderReview(true);load()})}
function setFilter(l,btn){FILTER=FILTER===l?'':l;try{localStorage.setItem('rbFilter',FILTER)}catch(e){};filtBusy(btn,!!FILTER);filtLater(()=>{renderReview(true);load()})}  // a filter change redraws from scratch: no greyed «gone» cards
// the stop button: cancel for a running or queued task, remove otherwise
const stopBtn=(allowed,state,label)=>(allowed.cancel||[]).includes(state)?['cancel','cancel',' danger']:['rm',label,' danger'];
const ACT_TIPS={cancel:'gita cancel: остановить сборку запущенной задачи',run:'gita run: проверочная сборка (test-only) — в репозиторий НЕ попадёт; отправить — commit',crun:'gita commit: повторить отправку в репозиторий (не test-only) — после approve или сбоя',gcommit:'gita commit: отправить задачу на сборку в репозиторий (для веток нужна причина -m)',rm:'gita rm: удалить задачу (с подтверждением)'};
const GIRAR='https://git.altlinux.org/tasks/', TASKURL='https://packages.altlinux.org/ru/tasks/'; const PKGURL='https://packages.altlinux.org/ru/sisyphus/srpms/';  // task link as in taskoteka
const LV={new:'новый пакет',version:'простое обновление',spec:'исправления спека',rework:'большая переделка',removal:'удаление',test:'тестовая задача'};
const $=s=>document.querySelector(s), esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));const escUrl=u=>esc(/^\s*(https?:\/\/|\/(?!\/)|#)/i.test(String(u??''))?u:'#');
function toast(t,ms=6000){const e=$('#toast');e.textContent=t;e.style.display='block';clearTimeout(e._t);e._t=setTimeout(()=>e.style.display='none',ms)}
// in-page dialogs: window.confirm/prompt are suppressed by the browser when the tab is not active
// opts: {html, buttons: [[value,label,class]...]} — the answer is then {value,text} or null (submitOrder uses it)
function ask(text,input,def,info,opts){opts=opts||{};return new Promise(res=>{const d=document.getElementById('ask'),a=d.querySelector('.a'),q=d.querySelector('.q');
 if(opts.html)q.innerHTML=opts.html;else q.textContent=text;a.style.display=input?'':'none';a.value=def||'';
 const btns=(opts.buttons||[['cancel','Отмена',''],['ok','OK','primary']]).filter(b=>!(info&&b[0]==='cancel'));
 d.querySelector('.actions').innerHTML='<span class="spacer"></span>'+btns.map(([v,l,c])=>`<button value="${esc(v)}" class="${esc(c||'')}">${esc(l)}</button>`).join('');d.returnValue='';
 d.onclose=()=>{const v=d.returnValue;res(opts.buttons?(v&&v!=='cancel'?{value:v,text:a.value}:null):v==='ok'?(input?a.value:true):(input?null:false))};d.showModal();if(input){a.style.height='auto';a.style.height=Math.min(Math.max(a.scrollHeight+4,60),innerHeight*0.6)+'px';a.focus()}})}
const askConfirm=t=>ask(t,false), askPrompt=(t,v)=>ask(t,true,v), showInfo=t=>ask(t,false,'',true);
// Ctrl+Enter (Cmd+Enter) sends a form: the primary button of the dialog, or the answer of a decision card
document.addEventListener('keydown',e=>{if(e.key!=='Enter'||!(e.ctrlKey||e.metaKey)||document.body.classList.contains('noauth'))return;
 const d=e.target.closest&&e.target.closest('dialog');const b=d?d.querySelector('button.primary'):e.target.closest&&e.target.closest('.decision')?.querySelector('.dsend');
 if(b){e.preventDefault();b.click()}});
// refreshes patch the page instead of rewriting it: unchanged blocks stay as they are (no jumps, open details
// and typed text survive), a block being edited is left alone until the user leaves it, keyed blocks (id or
// data-key) that are no longer in the data become disabled ("gone") and fade away by themselves after GONE_MS
const GONE_MS=120000;
function sigOf(n){let h=0;const t=n.outerHTML;for(let i=0;i<t.length;i++)h=(h*31+t.charCodeAt(i))|0;return String(h)}
function keyOf(n){return n.nodeType===1&&(n.id||n.dataset.key)||''}
function editing(n){const a=document.activeElement;return !!(a&&a!==document.body&&n.contains(a)&&/^(TEXTAREA|INPUT|SELECT)$/.test(a.tagName))}
function carry(o,n){// user state of the old block into its new version
 const f=x=>[...x.querySelectorAll('textarea,input,select')];const of=f(o),nf=f(n);
 of.forEach((e,i)=>{const t=(e.id&&n.querySelector('#'+CSS.escape(e.id)))||nf[i];if(!t||t.tagName!==e.tagName)return;
  if(e.type==='checkbox'||e.type==='radio')t.checked=e.checked;else if(e.value!==e.defaultValue)t.value=e.value});
 // details with data-dk match by that key (their number may change), the rest by position
 const od=[...o.querySelectorAll('details')],nd=[...n.querySelectorAll('details')],byk=new Map(nd.filter(d=>d.dataset.dk).map(d=>[d.dataset.dk,d]));
 od.filter(d=>d.dataset.dk).forEach(d=>{const x=byk.get(d.dataset.dk);if(x)x.open=d.open});
 const nu=nd.filter(d=>!d.dataset.dk);od.filter(d=>!d.dataset.dk).forEach((d,i)=>{if(nu[i])nu[i].open=d.open})}
function markGone(o){if(o.classList.contains('gone'))return;o.classList.add('gone');o.dataset.goneAt=Date.now();
 o.querySelectorAll('button,input,textarea,select').forEach(x=>x.disabled=true);
 o.insertAdjacentHTML('afterbegin','<div class="gonebadge">уже нет в списке</div>');
 setTimeout(()=>{if(o.isConnected&&o.classList.contains('gone')){o.classList.add('fade');setTimeout(()=>o.remove(),600)}},GONE_MS)}
function patch(el,html){if(!el)return;const tpl=document.createElement('template');tpl.innerHTML=html;patchKids(el,[...tpl.content.childNodes])}
function patchKids(el,news){
 const olds=[...el.childNodes],byKey=new Map(),plain=[];
 olds.forEach(o=>{const k=keyOf(o);if(k)byKey.set(k,o);else plain.push(o)});
 const used=new Set(),result=[];let pi=0;
 for(const n of news){const k=keyOf(n);
  if(n.nodeType!==1){const o=plain[pi]&&plain[pi].nodeType!==1?plain[pi++]:null;if(o&&o.nodeValue===n.nodeValue){used.add(o);result.push(o)}else result.push(n);continue}
  const sig=sigOf(n);let o=k?byKey.get(k):null;
  if(!k){while(pi<plain.length&&plain[pi].nodeType!==1)pi++;o=plain[pi]&&plain[pi].tagName===n.tagName?plain[pi]:null;if(o)pi++}
  if(o&&o.classList.contains('gone')){o=null}
  if(o&&o.dataset.sig===sig){used.add(o);result.push(o);continue}
  if(o&&editing(o)){used.add(o);result.push(o);continue}// do not touch what is being typed in; next refresh updates it
  if(o&&!k&&n.querySelector('[id],[data-key]')&&o.querySelector('[id],[data-key]')){used.add(o);
   for(const a of [...n.attributes])if(o.getAttribute(a.name)!==a.value)o.setAttribute(a.name,a.value);
   patchKids(o,[...n.childNodes]);result.push(o);continue}
  n.dataset.sig=sig;if(o){carry(o,n);used.add(o)}result.push(n)}
 // keyed blocks gone from the data stay in place, disabled, until they fade away
 olds.forEach((o,i)=>{if(used.has(o)||!keyOf(o))return;markGone(o);
  let j=i-1;while(j>=0&&!result.includes(olds[j]))j--;result.splice(j>=0?result.indexOf(olds[j])+1:0,0,o)});
 // move only what is out of place (moving a node loses focus and selection)
 result.forEach((n,i)=>{if(el.childNodes[i]!==n)el.insertBefore(n,el.childNodes[i]||null)});
 while(el.childNodes.length>result.length)el.lastChild.remove()}
let TBR='',TF='';try{TBR=localStorage.getItem('rbTasksBranch')||'';TF=localStorage.getItem('rbTasksFilter')||''}catch(e){}
// a filter change redraws the task tables from scratch: rows filtered out are hidden, not greyed as «gone»
let TPLAIN=false;
function setTasksBranch(b,btn){TBR=TBR===b?'':b;try{localStorage.setItem('rbTasksBranch',TBR)}catch(e){};TPLAIN=true;filtBusy(btn,!!TBR);filtLater(()=>load())}
let LASTS=null,RF='';try{RF=localStorage.getItem('rbReviewFilter')||''}catch(e){}
function rmatch(t,f){return !f||[String(t.task),...(t.packages||[]),...(t.history||[]),t.summary_only?t.live.subtasks:''].join(' ').toLowerCase().includes(f)}
function renderReview(plain){const s=LASTS;if(!s)return;const f=RF.trim().toLowerCase();
 reviewSummary(s.review);
 if(VIEW!=='review')return;
 const counts=new Map();
 for(const t of s.review){const state=t.live.state;counts.set(state,(counts.get(state)||0)+1)}
 if(SFILTER&&!counts.has(SFILTER))counts.set(SFILTER,0);
 $('#slegend').innerHTML='<span class="mute">Состояние</span> '+[['',s.review.length],...[...counts].sort()].map(([state,n])=>
  `<button class="badge filt${SFILTER===state?' on':''}" aria-pressed="${SFILTER===state}" data-state="${esc(state)}" onclick="setStateFilter(this.dataset.state===SFILTER?'':this.dataset.state)">${esc(state||'Все')} · ${n}</button>`).join('');
 const shown=s.review.filter(t=>(!SFILTER||t.live.state===SFILTER)&&(!FILTER||t.level===FILTER)&&(!BFILTER||cardBranch(t)===BFILTER)&&rmatch(t,f));
 // POSTPONED tasks waiting for a shown task go under it (folded by default)
 const ids=new Set(shown.map(t=>parseInt(t.task,10))),kids={};
 const parentOf=t=>t.test_rebuild&&ids.has(parseInt(t.test_rebuild,10))?parseInt(t.test_rebuild,10)
  :(t.live||{}).state==='POSTPONED'?((t.live.depends||[]).map(x=>parseInt(x,10)).find(x=>ids.has(x)&&x!==parseInt(t.task,10))):undefined;
 // nest under the topmost ancestor: a chain (p10 waits for p11, which waits for Sisyphus) stays visible,
 // and a dependency cycle (p11 and p10 waiting for each other) puts its tasks on top instead of hiding them
 const byId={};shown.forEach(t=>byId[parseInt(t.task,10)]=t);
 const rootOf=t=>{const seen=new Set([parseInt(t.task,10)]);let p=parentOf(t),r;
  while(p&&!seen.has(p)){seen.add(p);r=p;p=parentOf(byId[p])}return p?undefined:r};
 shown.forEach(t=>{const r=rootOf(t);if(r)(kids[r]=kids[r]||[]).push(t)});
 const top=shown.filter(t=>!rootOf(t));
 const html=top.length?top.map(t=>reviewCard(t)+((kids[t.task]||[]).length?`<div class="kids">${kids[t.task].map(k=>reviewCard(k)).join('')}</div>`:'')).join('')
  :`<div class="card mute">${f?'Ничего не найдено по «'+esc(RF)+'».':FILTER||BFILTER||SFILTER?'Нет задач с этим отбором.':'Нет задач на согласование.'}</div>`;
 if(plain)$('#review').innerHTML=html;else patch($('#review'),html);
 $('#nreview').textContent=' · '+(f||FILTER||BFILTER||SFILTER?shown.length+' из ':'')+s.review.length;
 const ok=new Set(shown.filter(t=>t.live.state==='TESTED'&&!(t.commit_blockers||[]).length).map(t=>t.task));SEL.forEach(x=>{if(!ok.has(x))SEL.delete(x)});updSel();jumpCard();
 CARD_OBSERVER.disconnect();
 $('#review').querySelectorAll('[data-lazy-task]:not(.gone)').forEach(el=>CARD_OBSERVER.observe(el));
}
// the main page links to the review page with a summary; old /#card-TASK links move there
const VIEW=document.body.dataset.view||'main';
// cards scrolled to stop below the sticky top bar (its height changes with the window width)
function topbarHeight(){const b=document.querySelector('.topbar');document.documentElement.style.setProperty('--tb',(b?b.offsetHeight:64)+'px')}
topbarHeight();addEventListener('resize',topbarHeight);
if(VIEW==='main'&&location.hash.startsWith('#card-'))location.replace('/review'+location.hash);
function tasksSummary(s){const el=$('#taskslink');if(!el)return;const o=s.other||[],c=s.committed||[];
 const by=st=>o.filter(t=>t.state===st).length;
 el.innerHTML=`<a class="big" href="/tasks">Задачи girar · ${o.length+c.length}</a> · отправлены в Sisyphus ${c.length} · остальные ${o.length}`+['FAILED','EPERM','TESTED'].filter(st=>by(st)).map(st=>` · <span class="st ${st}">${st} ${by(st)}</span>`).join('')
  +` · <a href="/archive">архив · ${(s.archived||[]).length}</a>`+(s.unsent_upstream?` · <a href="/prs#upstream" title="Исправления для апстрима без PR (в том числе у задач, уже ушедших в архив)"><b>Не отправлено в апстрим: ${s.unsent_upstream} →</b></a>`:'')}
function reviewSummary(list){const el=$('#reviewlink');if(!el)return;const by=s=>list.filter(t=>(t.live||{}).state===s).length;
 const rw=list.filter(t=>t.rework&&t.rework.status!=='done').length;
 el.innerHTML=`<a class="big" href="/review">Задачи на проверку · ${list.length}</a>`+[['TESTED',by('TESTED')],['FAILED',by('FAILED')],['EPERM',by('EPERM')],['POSTPONED',by('POSTPONED')]].filter(x=>x[1]).map(x=>` · <span class="st ${x[0]}">${x[0]} ${x[1]}</span>`).join('')+(rw?` · переделка ${rw}`:'')}
// /tasks#ctask-TASK: the committed row of a task
function jumpRow(){if(!location.hash.startsWith('#ctask-'))return;const el=document.getElementById(location.hash.slice(1));if(!el||el.dataset.j)return;
 el.dataset.j=1;el.scrollIntoView({block:'center'});el.classList.add('hl')}
// /review#card-TASK (links from /prs and elsewhere): scroll to the card once and mark it
let JUMPED=false;function jumpCard(){if(JUMPED||!location.hash.startsWith('#card-'))return;const el=document.getElementById(location.hash.slice(1));
 const n=parseInt(location.hash.slice(6),10);
 if(!el&&ARCH().has(n)&&!LASTS?.review?.some(t=>Number(t.task)===n)){JUMPED=true;location.replace('/archive'+location.hash);return}
 // the card is there but a filter hides it: drop the filters and draw again
 if(!el&&LASTS&&(LASTS.review||[]).some(t=>parseInt(t.task,10)===n)&&(FILTER||BFILTER||SFILTER||RF)){FILTER=BFILTER=SFILTER=RF='';try{localStorage.removeItem('rbStateFilter');localStorage.setItem('rbFilter','');localStorage.setItem('rbBranchFilter','');localStorage.setItem('rbReviewFilter','')}catch(e){};const rf=$('#rf');if(rf)rf.value='';renderReview(true);load();return}
 // no card at all (another user's task, never ours): say so and offer girar instead of an unmoved page
 if(!el&&LASTS){JUMPED=true;showInfo(`Карточки задачи #${n} на доске нет: это не наша задача на проверку (например, чужая задача girar). Задача в girar: ${TASKURL}${n}/`);return}
 if(!el)return;JUMPED=true;el.scrollIntoView({block:'start'})}
let BUILD0=null;
function staleBuild(b){if(!b)return;if(BUILD0===null){BUILD0=b;return}if(b===BUILD0)return;
 const busy=document.activeElement&&/^(TEXTAREA|INPUT)$/.test(document.activeElement.tagName)&&document.activeElement.value||document.querySelector('dialog:modal');
 if(busy){const u=document.getElementById('upd');if(u)u.innerHTML='<b>Packboat обновлён — перезагрузите страницу</b>';return}
 location.reload()}
// Fetch the checks for cards near the viewport, with up to three requests in flight.
const CARDS=new Map(),CARD_KEYS=new Map(),CARD_REQUESTS=new Map(),CARD_QUEUE=[];
let CARD_ACTIVE=0,CARDDRAW=0;
const CARD_OBSERVER=new IntersectionObserver(entries=>{
 for(const {isIntersecting,target} of entries)
  if(isIntersecting)loadCardChecks(Number(target.dataset.lazyTask));
},{rootMargin:'200px 0px'});
function applyCachedCards(s,force){
 CARD_KEYS.clear();
 if(VIEW!=='review')return;
 const now=Date.now();
 s.review.forEach((t,i)=>{
  if(!t.lazy)return;
  const key=JSON.stringify(t),cached=CARDS.get(t.task);
  if(cached?.key===key&&!force&&now-cached.at<120000)s.review[i]=cached.card;
  else{
   CARD_KEYS.set(t.task,key);
   if(cached)s.review[i]={...cached.card,live:t.live,rework:t.rework,commit_blockers:t.commit_blockers,lazy:true};
  }
 });
}
function loadCardChecks(task){
 const key=CARD_KEYS.get(task);
 if(!key)return;
 const pending=CARD_REQUESTS.get(task);
 if(pending)return pending.key===key?pending.done:pending.done.then(()=>loadCardChecks(task));
 const done=new Promise(resolve=>CARD_QUEUE.push({task,key,resolve}));
 CARD_REQUESTS.set(task,{key,done});
 drainCardChecks();
 return done;
}
function drainCardChecks(){
 while(CARD_ACTIVE<3&&CARD_QUEUE.length){
  const {task,key,resolve}=CARD_QUEUE.shift();
  CARD_ACTIVE++;
  fetchCardChecks(task,key).finally(()=>{
   CARD_ACTIVE--;
   CARD_REQUESTS.delete(task);
   resolve();
   drainCardChecks();
  });
 }
}
async function fetchCardChecks(task,key){
 if(CARD_KEYS.get(task)!==key)return;
 try{
  const response=await fetch('/api/review-card?task='+task,{signal:AbortSignal.timeout(60000)});
  if(!response.ok)return;
  const card=await response.json();
  if(CARD_KEYS.get(task)!==key)return;
  const index=LASTS.review.findIndex(t=>t.task===task);
  if(index<0)return;
  CARDS.set(task,{key,card,at:Date.now()});
  CARD_KEYS.delete(task);
  LASTS.review[index]=card;
  if(!CARDDRAW)CARDDRAW=setTimeout(()=>{CARDDRAW=0;renderReview()},250);
 }catch(e){}
}
let STATE_REQUEST;
function load(force){
 if(STATE_REQUEST)return force?STATE_REQUEST.catch(()=>{}).then(()=>load(true)):STATE_REQUEST;
 STATE_REQUEST=loadState(force).finally(()=>{STATE_REQUEST=null});
 return STATE_REQUEST;
}
async function loadState(force){const r=await fetch('/api/state?lite=1'+(force?'&force=1':''));const s=await r.json();staleBuild(s.build);applyCachedCards(s,force);
 $('#upd').textContent='обновлено '+s.updated+(s.error?' · ошибка получения задач: '+s.error:'');
 const counts={};s.review.forEach(t=>counts[t.level]=(counts[t.level]||0)+1);
 const bcounts={};s.review.forEach(t=>{const b=cardBranch(t);bcounts[b]=(bcounts[b]||0)+1});
 const border=['sisyphus','p11','c11f1','p10','c10f2','c9f2'],bkeys=Object.keys(bcounts).sort((a,b)=>(border.indexOf(a)+1||99)-(border.indexOf(b)+1||99));
 $('#legend').innerHTML=Object.keys(LV).map(l=>`<button class="badge lv-${l} filt${FILTER===l?' on':''}" onclick="setFilter('${l}',this)" title="${filtTitle(FILTER===l,'этот уровень')}">${LV[l]} · ${counts[l]||0}${FILTER===l?' ✕':''}</button>`).join('');
 $('#blegend').innerHTML=(bkeys.length>1||BFILTER?'<span class="mute">ветка:</span> '+bkeys.map(b=>`<button class="badge filt${BFILTER===b?' on':''}" onclick="setBranchFilter('${b}',this)" title="${filtTitle(BFILTER===b,'задачи ветки '+b)}">${b==='sisyphus'?'Sisyphus':b} · ${bcounts[b]}${BFILTER===b?' ✕':''}</button>`).join(''):'');
 LASTS=s;renderReview();renderStands();
 if(VIEW==='main')renderDecisions(s.decisions||[]);
 PENDING=s.pending||[];renderWork();
 $('#ncommitted').textContent=' · '+(s.committed||[]).length;setTimeout(jumpRow,0);$('#nother').textContent=' · '+s.other.length;
 tasksSummary(s);
 const tb=t=>((t.live||{}).branch||t.branch||'sisyphus').toLowerCase(),tcounts={};[...(s.committed||[]),...s.other].forEach(t=>{const b=tb(t);tcounts[b]=(tcounts[b]||0)+1});
 const torder=['sisyphus','p11','c11f1','p10','c10f2','c9f2'],tkeys=Object.keys(tcounts).sort((a,b)=>(torder.indexOf(a)+1||99)-(torder.indexOf(b)+1||99));
 $('#tlegend').innerHTML=tkeys.length>1||TBR?'<span class="mute">ветка:</span> '+tkeys.map(b=>`<button class="badge filt${TBR===b?' on':''}" onclick="setTasksBranch('${b}',this)" title="${filtTitle(TBR===b,'задачи ветки '+b)}">${b==='sisyphus'?'Sisyphus':b} · ${tcounts[b]}${TBR===b?' ✕':''}</button>`).join(''):'';
 const tq=TF.trim().toLowerCase(),tok=t=>(!TBR||tb(t)===TBR)&&(!tq||[t.task,(t.packages||[]).join(' '),t.subtasks||'',(t.live||{}).state||t.state||'',(t.live||{}).subtasks||''].join(' ').toLowerCase().includes(tq));
 const cm=(s.committed||[]).filter(tok),oth=s.other.filter(tok);if(TBR||tq){$('#ncommitted').textContent=' · '+cm.length+' из '+(s.committed||[]).length;$('#nother').textContent=' · '+oth.length+' из '+s.other.length}
 if(TPLAIN){$('#committed').innerHTML='';$('#other').innerHTML='';TPLAIN=false}
 $('#committedh').style.display=cm.length?'':'none';$('#committedt').style.display=cm.length?'':'none';
 patch($('#committed'),cm.map(t=>`<tr id="ctask-${parseInt(t.task,10)}"><td>${taskA(t.task)}${branchBadge((t.live||{}).branch)}<br><a class="mute" href="${GIRAR}${t.task}/logs/" target="_blank">логи</a></td><td><details class="cmd"><summary>${pkgsDel(t.packages)}${t.level?` <span class="badge lv-${esc(t.level)}">${esc(LV[t.level]||t.level)}</span>`:''}${cveBadge(t)}${t.group?` <span class="badge">групповой: ${(t.members||[]).map(m=>'#'+m).join(', ')}</span>`:''}</summary><div class="comment">${esc(t.comment||'')}</div>${handledHtml(t)}${t.rework?`<div class="rework rw-${esc(t.rework.status)}"><b>Переделка</b> · ${esc((t.rework.at||'').replace('T',' ').slice(0,16))}<div>${esc(t.rework.text||'')}</div>${t.rework.note?`<div class="rwans"><b>Ответ:</b> ${esc(t.rework.note)}</div>`:''}</div>`:''}${rwLog(t)}</details>${dockerHtml(t)}${(t.history||[]).length?`<a class="mute" href="#" onclick="showHist('${esc(t.history[0])}');return false">история</a>`:''}</td><td><span class="st ${esc(t.live.state)}">${esc(t.live.state)}</span>${t.live.try?` <span class="mute">· try ${esc(t.live.try)}</span>`:''}${approvalsHtml(t.live.subtasks)}</td><td class="acts">${[['gcommit','run','','crun'],stopBtn(s.allowed,t.live.state,'remove')].map(([k,label,cls,tip])=>{const ok=(s.allowed[k==='gcommit'?'commit':k]||[]).includes(t.live.state);return `<button class="sm${cls}" title="${ok?ACT_TIPS[tip||k]:'недоступно в состоянии '+esc(t.live.state)}" ${ok?'':'disabled'} onclick="act('${k}',${t.task},'${esc(t.live.branch||'')}',this)">${label}</button>`}).join('')}${taskRestartButton(t.task,t.live,s)}${taskReturnButton(t.task,s)}</td></tr>`).join(''));
 patch($('#other'),oth.map(t=>`<tr><td>${taskA(t.task)}${branchBadge(t.branch)}<br><a class="mute" href="${GIRAR}${t.task}/logs/" target="_blank">логи</a></td><td class="sub">${subtasksHtml(t.subtasks)}</td><td><span class="st ${esc(t.state)}">${esc(t.state)}</span>${t.try?` <span class="mute">· try ${esc(t.try)}</span>`:''}${approvalsHtml(t.subtasks)}${dependsHtml({live:t})}${extHtml(t.task)}</td><td class="acts">${[['run','run',''],['gcommit','commit',''],stopBtn(s.allowed,t.state,'remove')].map(([k,label,cls])=>{const ok=(s.allowed[k==='gcommit'?'commit':k]||[]).includes(t.state);return `<button class="sm${cls}" title="${ok?ACT_TIPS[k]:'недоступно в состоянии '+esc(t.state)}" ${ok?'':'disabled'} onclick="act('${k}',${t.task},'${esc(t.branch)}',this)">${k==='run'&&t.state==='FAILED'?'Перезапустить':label}</button>`}).join('')}${taskReturnButton(t.task,s)}</td></tr>`).join(''));}
// taskoteka row parts: the branch as a colour badge (Sisyphus has none), subtasks without the flags, awaited approvals
function branchBadge(b,all){return b&&b!=='sisyphus'?`<span class="brb" title="задача в ветке ${esc(b)}">${esc(b)}</span>`:all?'<span class="brb sis" title="для Sisyphus">Sisyphus</span>':''}
function subtasksHtml(x){x=String(x||'');const test=x.includes('[test-only]');
 const items=x.replace(/\[[^\]]*\]/g,' ').trim().split(/\s+(?=[^\s()]+=|\(delete |copy )/).filter(Boolean);
 return items.map(i=>esc(i.trim())).join('<br>')+(test?' <span class="badge" title="gita run без commit: результат не попадёт в репозиторий">test-only</span>':'')}
function approvalsHtml(x){x=String(x||'');const who=[...new Set((x.match(/\[approved: ?[^\]]*\]/g)||[]).flatMap(a=>a.replace(/^\[approved: ?|\]$/g,'').split(/[,\s]+/)).filter(Boolean))];
 return (who.length?`<div class="apr" title="подзадачи одобрены (gita approve); задачу в EPERM после одобрения нужно перезапустить: run">одобрено: ${who.map(esc).join(', ')}</div>`:'')+[...new Set(x.match(/\[need approve: [^\]]*\]/g)||[])].map(a=>`<div class="mute" title="girar ждёт одобрения подзадач (gita approve) от этих людей или групп">ждёт одобрения: ${esc(a.slice(15,-1))}</div>`).join('')}
function ftbfsHtml(t){const f=(t.bugs||{}).ftbfs||{};const n=Object.keys(f);if(!n.length)return '';
 return `<div class="ftbfs">FTBFS в Sisyphus: ${n.map(k=>`<a href="https://git.altlinux.org/beehive/logs/Sisyphus/${encodeURIComponent(k)}/" target="_blank">${esc(k)}</a> ${esc(f[k].evr)} · ${f[k].weeks?esc(f[k].weeks)+' нед.':'меньше недели'}`).join('; ')}</div>`}
function upstreamHtml(t){const u=t.upstream||[];if(!u.length)return '';
 const st={proposed:'предлагается PR','pr-requested':'PR готовится',prepared:'готов, ждёт решения','needs-user':'нужно решение',merged:'принят',closed:'закрыт',pr:'PR отправлен',sent:'PR отправлен','link-requested':'ссылка отправляется в баг','linked':'ссылка в баге','already-fixed-upstream':'уже исправлено в апстриме',declined:'отклонено','not-sent':'PR не будет','not-needed':'апстриму не нужно',archived:'апстрим заброшен'};
 const prst={open:['открыт',''],merged:['принят','ok'],closed:['закрыт без слияния','bad']};
 return `<div class="upstream"><b>Исправления для апстрима · ${u.length}:</b><ul>${u.map((x,i)=>`<li>${x.patch?`<a href="/api/upstream-patch?task=${Number(t.task)}&index=${i}" target="_blank" rel="noopener" title="Посмотреть предлагаемый патч">${esc(x.title)}</a>`:esc(x.title)} <span class="mute">${esc(x.project||'')}</span> <span class="badge">${esc(x.by?'исправлено в апстриме':st[x.status]||x.status||'')}</span>${x.by?` <span class="mute" title="Это не наш PR: исправление сделал автор апстрима, наш патч — его бэкпорт">не наш PR${x.by!=='upstream'?' (автор '+esc(x.by)+')':''}, наш патч — бэкпорт</span>`:''}${x.pr?` <a href="${escUrl(x.pr)}" target="_blank">PR${(x.pr.match(/\/pull\/(\d+)/)||['',''])[1]?' #'+x.pr.match(/\/pull\/(\d+)/)[1]:''}</a>`:''}${x.pr_state&&prst[x.pr_state]?` <span class="badge ${prst[x.pr_state][1]}">${prst[x.pr_state][0]}</span>`:''}${(x.bugs||[]).length?' <span class="mute">баги '+x.bugs.map(b=>'#'+b).join(', ')+'</span>':''}
  ${!x.pr&&!x.by&&(!x.status||x.status==='proposed')?` <button class="sm fix" onclick="upstreamAct(${t.task},${i},'pr',this)" title="Подготовить и отправить PR с этим исправлением в апстрим (через lavtomate, с вашим подтверждением)">Отправить PR</button>`:''}${x.pr&&(x.bugs||[]).length&&!['link-requested','linked'].includes(x.status)?` <button class="sm fix" onclick="upstreamAct(${t.task},${i},'link',this)" title="Добавить в баг(и) комментарий со ссылкой на PR — история останется, даже если PR не примут">Ссылку на PR в баг</button>`:''}${x.note?'<div class="mute">'+esc(x.note)+'</div>':''}${screenshotSlot('upstream',x.title,t.task)}</li>`).join('')}</ul></div>`}
async function upstreamAct(task,index,action,btn){if(!await askConfirm(action==='pr'?'Подготовить и отправить PR в апстрим?':'Отправить ссылку на PR комментарием в баг(и)?'))return;
 btn.disabled=true;const r=await fetch('/api/upstream-pr',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({task,index,action})});const j=await r.json();
 toast(r.ok?'Передано агенту':'Ошибка: '+(j.error||r.status));load(true)}
function handledHtml(t){const h=(t.bugs||{}).handled||[];if(!h.length)return '';
 return `<div class="bugs"><b>Ответы в баги:</b><ul>${h.map(x=>`<li><a href="https://bugzilla.altlinux.org/${x.id}" target="_blank">#${x.id}</a> ${x.replied?'комментарий отправлен':''}${x.replied&&x.closed?', ':''}${x.closed?`<b class="ok">закрыт ${esc(x.closed.resolution||'')}</b>`:''} <span class="mute">${esc(((x.closed||{}).at||x.replied||'').slice(0,16).replace('T',' '))}</span>${x.note?'<div class="mute">'+esc(x.note)+'</div>':''}</li>`).join('')}</ul></div>`}
function branchBugsHtml(t){const b=t.branch_bugs||[];return b.length?`<div class="distros" title="bin/branch-bugs.py: после DONE задачи доска пришлёт событие branch-bug-due, сессия ответит в баг и закроет его">После коммита этой задачи будет закрыт: ${b.map(x=>`<a href="https://bugzilla.altlinux.org/${parseInt(x.bug,10)}" target="_blank">#${parseInt(x.bug,10)}</a> (${esc(x.branch||'')})`).join(', ')} — ответ в баг и закрытие</div>`:''}
function cveBadge(t){const c=t.cves||[];return c.length?` <span class="badge cveb" title="Сборка исправляет уязвимости: ${esc(c.join(', '))}. Правило: сразу сборки в p11, c11f1 и c10f2 (где пакет есть), задачами, зависящими от этой">${c[0]==='security'?'SECURITY':esc(c.length>2?c.slice(0,2).join(', ')+' +'+(c.length-2):c.join(', '))}</span>`:''}
function securityMissingHtml(t){const m=t.security_missing||[],a=t.security_absent||[];return (a.length?`<div class="mute" title="security-сборки в ветки отправляются только туда, где пакет уже есть">Security: в ветках пакета нет — ${esc(a.join(', '))}</div>`:'')+(m.length?`<div class="rework rw-requested" title="В новой записи changelog — security fixes: правило — сразу в p11, c11f1 и c10f2 (bin/branch-watch.py send)"><b>Security: нет сборок для веток</b> — ${m.map(x=>`${esc(x.package)} → ${esc(x.branch)} (там ${esc(x.have)})`).join(', ')}</div>`:'')}
function branchBugMissingHtml(t){const m=t.branch_bug_missing||[];return m.length?`<div class="rework rw-requested" title="У пакета открыт баг на ветку: новая версия нужна и там, вместе с парной веткой (p11 + c11f1, p10 + c10f2); bin/branch-watch.py send, gita deps на эту задачу"><b>Баг ветки: нет сборок для веток</b> — ${m.map(x=>`${esc(x.package)} → ${esc(x.branch)} (там ${esc(x.have)}${(x.bugs||[]).length?'; '+x.bugs.map(b=>'#'+b).join(', '):''})`).join(', ')}</div>`:''}
function bugsHtml(t,withDrafts=true){return securityMissingHtml(t)+branchBugMissingHtml(t)+bugsList(t,withDrafts)+branchBugsHtml(t)+handledHtml(t)}
function bugsList(t,withDrafts=true){const b=t.bugs||{},p=b.packages||{},cl=new Set(b.closes||[]);const names=Object.keys(p);if(!names.length)return ftbfsHtml(t);
 const all=names.flatMap(n=>(p[n]||[]).map(x=>({...x,pkg:n})));
 if(!all.length)return ftbfsHtml(t)+`<div class="bugs mute">Баги ALT Bugzilla: открытых нет</div>`;
 const row=x=>`<li class="${cl.has(x.id)?'bclose':''}"><a href="${escUrl(x.url||('https://bugzilla.altlinux.org/'+x.id))}" target="_blank">#${x.id}</a> <span class="st">${esc(x.status)}</span>${x.product?' <span class="badge br" title="продукт в Bugzilla">'+esc(x.product.replace(/^Branch /,''))+'</span>':''}${names.length>1?' <span class="mute">'+esc(x.pkg)+'</span>':''} ${esc(x.summary||'')}${cl.has(x.id)?' <b class="ok">— закрывается</b>':withDrafts?cardBugChoice(x):''}${withDrafts?cardDraft(x,t.task):''}</li>`;
 const head=`Баги ALT Bugzilla · ${all.length}${cl.size?' · закрывается '+all.filter(x=>cl.has(x.id)).length:''}`;
 return ftbfsHtml(t)+(all.length>4?`<details class="bugs"${withDrafts&&all.some(x=>(((BDATA||{}).requested||{})[x.id]||{}).draft)?' open':''}><summary><b>${head}</b></summary><ul>${all.map(row).join('')}</ul></details>`:`<div class="bugs"><b>${head}:</b><ul>${all.map(row).join('')}</ul></div>`)}
// other distributions: versions there and what the agent looked at (spec/PKGBUILD, patches, NEW ones)
const DNAME={fedora:'Fedora',aur:'AUR',arch:'Arch',rosa:'ROSA',ubuntu:'Ubuntu',debian:'Debian'};
function branchCopiesHtml(t){const b=t.branch_copies||[];if(!b.length)return '';const g=new Map();b.forEach(c=>{const k=c.branch+' '+c.task;if(!g.has(k))g.set(k,[]);g.get(k).push(c)});
 const one=c=>`${esc(c.name)} ${esc(c.evr||'')}${c.follow?' <span class="warn" title="Ветка несёт старый релиз; после этой задачи обновить её (страница «Бранчи» → «Обновить из Сизифа»)">— обновить из этой задачи</span>':''}`;
 return `<div class="distros"><b>В ветках:</b> `+[...g.values()].map(l=>{const c=l[0],fol=l.filter(x=>x.follow);
  return `${esc(c.branch)} <a href="/review#card-${c.task}" onclick="return goCard(${c.task})" title="Карточка задачи ветки">#${c.task}</a> <a class="mute" href="${TASKURL}${c.task}/" target="_blank" title="Задача в girar">↗</a> <span class="st ${esc(c.state)}">${esc(c.state)}</span> `+(l.some(x=>x.behind)&&!['DONE','COMMITTING'].includes(c.state)?resyncBtn(c.task,l.filter(x=>x.behind).length)+' ':'')+(l.length>3?`<span title="${esc(l.map(x=>x.name+' '+(x.evr||'')).join('\n'))}">${plural(l.length,'пакет','пакета','пакетов')}</span>${fol.length?' · '+fol.map(one).join(', '):''}`:l.map(one).join(', '))}).join(' · ')+'</div>'}
// the branch task's own card: which Sisyphus release each copy carries; a newer one there → «Обновить из Сизифа»
function resyncBtn(task,n){return `<button class="sm primary" onclick="branchResync(${task},this)" title="В Сизифе (или в нашей задаче на Сизиф) уже новее: gita add ${task} с новым тегом, gita deps на задачу Сизифа, gita run; коммит — как обычно">Обновить из Сизифа (${n})</button>`}
async function branchResync(task,btn){if(!await askConfirm('Обновить устаревшие пакеты задачи #'+task+' до релиза из Сизифа (gita add + deps + run)?'))return;
 btn.disabled=true;btn.innerHTML='<span class="spin"></span>обновляю…';const r=await fetch('/api/branch-resync',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({task})});const j=await r.json();
 toast(r.ok?'Обновлено: #'+task:'Ошибка: '+(j.output||j.error||r.status),8000);btn.disabled=false;btn.textContent='Обновить из Сизифа';load(true)}
function branchLinkHtml(t){const l=t.branch_link;if(!l||!(l.stale||[]).length)return '';  // where it came from: the «Сизиф» column
 const behind=(l.packages||[]).filter(p=>p.newer);
 return `<div class="distros"><b>Сизиф новее:</b> `+behind.map(p=>`${esc(p.name)} ${esc(p.evr||'?')} → ${esc(p.newer.evr)}${p.newer.retagged?' (тег пересоздан)':''} ${p.newer.task==='sisyphus'?'в Сизифе':`<a href="/review#card-${p.newer.task}">#${p.newer.task}</a>`}`).join(', ')+' '+resyncBtn(t.task,behind.length)+'</div>'}
function distrosHtml(t){const x=t.distros||{},w=x.watch&&x.watch.length?x.watch:Object.keys(DNAME);
 return Object.entries(x.packages||{}).map(([n,r])=>{
  if(!r)return `<div class="distros"><b>Другие системы${Object.keys(x.packages).length>1?' '+esc(n):''}:</b> <span class="bad">не смотрели</span> <span class="mute">(scripts/distro_sources.py fetch ${esc(n)})</span></div>`;
  const v=r.versions||{},f=r.fetched;
  const ver=w.map(d=>{const e=v[d];const nm=DNAME[d]||d;if(!e)return `${nm} —`;
   const fx=f&&f[d],seen=fx&&!fx.error;
   const tip=(e.srcname||'')+' ('+(e.repo||'')+')'+(e.exact===false?', имя не совпадает: проверить':'')+(fx&&fx.error?', не скачано: '+fx.error:'')+(seen?', посмотрели: '+(fx.main||[]).join(' ')+(fx.patches||[]).length+' патчей':'');
   return `<span title="${esc(tip)}"${seen?' class="seen"':''}>${esc(nm)} ${esc(String(e.version||'?').replace(/\.fc\d+$|\.mga\d+$/,''))}${e.exact===false?'?':''}${seen?` ✓${(fx.new||[]).length?` <span class="warn">NEW ${fx.new.length}</span>`:''}`:''}</span>`}).join(' · ');
  const looked=f?'':' · <span class="bad">исходники не смотрели</span>';
  return `<div class="distros"><b>Другие системы${Object.keys(x.packages).length>1?' '+esc(n):''}:</b> ${ver}${looked}${r.at?` <span class="mute">· ${esc(r.at.replace('T',' ').slice(0,16))}</span>`:''}</div>`}).join('')}
function dockerHtml(t){const d=t.docker||{};return Object.keys(d).map(n=>{const r=d[n];
 if(!r)return `<div class="docker none">${esc(n)}: нет docker-теста</div>`;
 const run=m=>{const x=(r.runs||[]).find(x=>x.mode===m);if(!x)return `${m} —`;
  return x.result==='passed'?`<span class="ok">${m} ✓</span>`:x.result==='failed'?`<span class="bad">${m} ✗</span>`:`<span class="mute" title="${esc(x.details)}">${m} —</span>`};
 const failed=(r.runs||[]).filter(x=>x.result==='failed').map(x=>x.mode+': '+x.details).join('; ');
 return `<div class="docker" title="${esc(r.details||'')}"><b>Docker-тест${Object.keys(d).length>1?' '+esc(n):''}:</b> ${esc(r.kind)} · ${run('clean')} · ${run('upgrade')} · ${esc((r.at||'').replace('T',' ').slice(0,16))}${r.version?' · '+esc(r.version):''}${r.stale?' <span class="bad" title="Тест прошёл на другой версии пакета, чем в карточке: нужен повторный тест">— другая версия</span>':''} · <a href="/docker-log/${encodeURIComponent(n)}" target="_blank" title="Шаги и результаты теста">лог</a> · <a href="/docker-test/${encodeURIComponent(n)}" target="_blank" title="Описание теста: что именно проверяется">что проверяет</a>${failed?`<div class="det">${esc(failed)}</div>`:''}</div>`}).join('')}
// open/closed state of details marked data-dk="KEY": kept across refreshes (carry) and reloads (localStorage)
let DOPEN={};try{DOPEN=JSON.parse(localStorage.getItem('rbOpen')||'{}')||{}}catch(e){}
function dk(k){return ` data-dk="${esc(k)}" ontoggle="dkToggle(this)"${DOPEN[k]?' open':''}`}
function dkToggle(d){const k=d.dataset.dk;if(!k||!!DOPEN[k]===d.open)return;if(d.open)DOPEN[k]=1;else delete DOPEN[k];
 const ks=Object.keys(DOPEN);ks.slice(0,Math.max(0,ks.length-300)).forEach(x=>delete DOPEN[x]);
 try{localStorage.setItem('rbOpen',JSON.stringify(DOPEN))}catch(e){}}
function plural(n,a,b,c){const m=n%10,h=n%100;return n+' '+(m===1&&h!==11?a:m>=2&&m<=4&&(h<10||h>=20)?b:c)}
// a long comment: the first paragraph, the rest under "ещё…"
function commentHtml(c,key){const s=String(c||''),i=s.search(/\n[ \t]*\n/);if(i<0)return `<div class="comment">${esc(s)}</div>`;
 const rest=s.slice(i).replace(/^\s+/,'');return `<div class="comment">${esc(s.slice(0,i))}<details class="more"${dk(key+':cm')}><summary>ещё ${plural(rest.split(/\n[ \t]*\n/).length,'абзац','абзаца','абзацев')}…</summary>${esc(rest)}</details></div>`}
// "NAME OLD -> NEW", "NAME -> NEW", "NAME new -> VER", "NAME VER (new package)", "NAME VER"
function pkgEntry(e){const w=String(e).split(' '),a=w.indexOf('->');
 // a girar subtask of a task without a card («NAME.git=TAG», «NAME=EVR»): the package NAME at TAG
 const g=String(e).match(/^([^\s=]+?)(?:\.git)?=(\S+)$/);if(g)return {name:g[1],old:'',nw:g[2]};
 if(w[0]==='delete'&&w[1])return {name:w[1],old:w.slice(2).join(' '),nw:'удаление'};  // «delete NAME [EVR]»: a removal subtask
 const old=a>0?w.slice(1,a).join(' '):'';
 // «NAME new -> V» / «NAME - -> V»: a new package, not in the repository yet (no packages.altlinux.org page)
 return a>0?{name:w[0],old:/^(new|-|—|none)$/i.test(old)?'':old,nw:w.slice(a+1).join(' ')}:{name:w[0],old:'',nw:w.slice(1).join(' ')}}
// one row per package of a card: version, docker test, dependants, other distributions (links to their packaging)
// a branch task's package: the Sisyphus release it copies (branch-watch.py links) — the «Сизиф» column
function sisCell(t,n){const p=((t.branch_link||{}).packages||[]).find(x=>x.name===n);if(!p)return '<td class="mute">—</td>';
 const how={copy:'copy',build:'тег Сизифа',srpm:'src.rpm'}[p.kind]||p.kind;
 const from=!p.source?'<span class="mute">источник не найден</span>':p.source_state?`<a href="/review#card-${p.source}">#${p.source}</a> <span class="warn" title="наша задача Сизифа, ещё не закоммичена">${esc(p.source_state)}</span>`:`<a href="https://packages.altlinux.org/ru/tasks/${p.source}" target="_blank" title="задача, собравшая этот релиз в Сизифе">#${p.source}</a>`;
 const now=p.newer?`<span class="bad" title="в Сизифе новее: нужна «Обновить из Сизифа»">в Сизифе ${esc(p.newer.evr)}${p.newer.retagged?' (тег пересоздан)':''}</span>`:p.sisyphus===p.evr?'<span class="ok" title="в Сизифе тот же релиз">= Сизиф</span>':`<span class="mute">в Сизифе ${esc(p.sisyphus||'нет')}</span>`;
 return `<td class="sis">${esc(how)} из ${from}<br>${now}</td>`}
function pkgRow(t,e,key,w){const n=e.name,dd=t.docker||{},d=dd[n],ds=((t.distros||{}).packages||{})[n],bad=[],warn=[],br=!!t.branch_link;
 const run=m=>{const x=d&&(d.runs||[]).find(x=>x.mode===m);if(!x)return '<td class="c mute">—</td>';
  if(x.result==='failed'){bad.push('docker '+m+' ✗');return `<td class="c bad" title="${esc(x.details||'')}">✗</td>`}
  return x.result==='passed'?`<td class="c ok" title="${esc(x.details||'')}">✓</td>`:`<td class="c mute" title="${esc(x.details||'')}">—</td>`};
 let dock;if(d){const c=run('clean'),u=run('upgrade');if(d.stale)warn.push('другая версия');
  const failed=(d.runs||[]).filter(x=>x.result==='failed').map(x=>x.mode+': '+x.details).join('; ');
  dock=c+u+`<td class="dk" title="${esc((d.kind||'')+' · '+(d.at||'').replace('T',' ').slice(0,16)+' UTC'+(d.details?'\n'+d.details:''))}">${esc(d.kind||'')}${d.stale?` <span class="warn" title="Тест прошёл на другой версии пакета (${esc(d.version||'')}), чем в карточке: нужен повторный тест">другая версия</span>`:''} <br><a href="/docker-log/${encodeURIComponent(n)}" target="_blank" title="Шаги и результаты теста">лог</a> · <a href="/docker-test/${encodeURIComponent(n)}" target="_blank" title="Описание теста: что именно проверяется">что</a>${failed?`<div class="det">${esc(failed)}</div>`:''}</td>`}
 else if(n in dd){bad.push('нет docker-теста');dock='<td colspan="3" class="bad">нет docker-теста</td>'}else dock='<td colspan="3" class="mute">—</td>';
 let rdc;if(!t.rdeps)rdc='<td class="mute"><span class="spin"></span></td>';else{const r=t.rdeps[n]||{},rt=r.runtime||[],bd=r.build||[];
  if(!rt.length&&!bd.length)rdc='<td class="c mute">—</td>';else{warn.push('зависимые');
   const l=(h,x)=>`<div><b>${h} · ${x.length}:</b> ${x.length?x.map(pkgA).join(', '):'нет'}</div>`;
   rdc=`<td><details class="rdl"${dk(key+':rd:'+n)}><summary title="бинарные (Requires) / сборочные (BuildRequires)">${rt.length} / ${bd.length}</summary>${l('бинарные (Requires)',rt)}${l('сборочные (BuildRequires)',bd)}</details></td>`}}
 let dist;if(!ds&&br)dist=`<td colspan="${w.length}" class="mute">—</td>`;else if(!ds){warn.push('исходники не смотрели');dist=`<td colspan="${w.length+1}" class="bad">не смотрели <span class="mute">(scripts/distro_sources.py fetch ${esc(n)})</span></td>`}
 else{const v=ds.versions||{},f=ds.fetched;let news=0;
  dist=w.map(dn=>{const x=v[dn];if(!x)return '<td class="c mute">—</td>';const fx=f&&f[dn],seen=fx&&!fx.error,nw=seen?(fx.new||[]):[];news+=nw.length;
   const tip=(x.srcname||'')+' ('+(x.repo||'')+')'+(x.exact===false?', имя не совпадает: проверить':'')+(fx&&fx.error?', не скачано: '+fx.error:'')+(seen?', посмотрели: '+(fx.main||[]).join(' ')+' · '+(fx.patches||[]).length+' патчей':'');
   const ver=esc(String(x.version||'?').replace(/\.fc\d+$|\.mga\d+$/,''));
   return `<td class="dv${seen?' seen':''}">${x.url?`<a href="${escUrl(x.url)}" target="_blank" title="${esc(tip)}">${ver}</a>`:`<span title="${esc(tip)}">${ver}</span>`}${x.exact===false?'<span class="warn" title="имя не совпадает: проверить">?</span>':''}${seen?' ✓':''}${nw.length?` <span class="warn" title="${esc(nw.join('\n'))}">NEW ${nw.length}</span>`:''}</td>`}).join('');
  if(news)warn.push('NEW-патчи');if(!f)warn.push('исходники не смотрели');
  if(!br)dist+=f?`<td class="mute">${esc((ds.at||'').replace('T',' ').slice(0,10))||'да'}</td>`:'<td class="bad">нет</td>'}
 if(br)dist+=sisCell(t,n);
 const it=((t.live||{}).items||[]).find(x=>x.pkgname===n&&x.type!=='delete');
 const ver=e.old&&e.old!=='new'?`<span class="mute">${esc(e.old)}</span><br>→ ${esc(e.nw)}`:`${esc(e.nw)} <span class="badge">новый</span>`;
 return {name:n,bad,warn,rd:t.rdeps&&t.rdeps[n]?new Set([...(t.rdeps[n].runtime||[]),...(t.rdeps[n].build||[])]).size:0,docker:d,
  html:`<tr class="${bad.length?'pbad':warn.length?'pwarn':''}"><th scope="row">${e.nw&&!e.old?esc(n):`<a href="${PKGURL}${encodeURIComponent(n)}/" target="_blank" title="пакет на packages.altlinux.org">${esc(n)}</a>`}${(t.history||[]).includes(n)?` <a class="mute" href="#" onclick="showHist('${esc(n)}');return false" title="история сборки пакета">история</a>`:''}${it&&typeof GIRAR!=='undefined'?` <a class="mute" href="${GIRAR}${t.task}/build/${it.id}/x86_64/log" target="_blank" title="лог сборки подзадачи ${it.id}">лог</a>`:''}</th><td class="v">${ver}</td>${dock}${rdc}${dist}</tr>`}}
// the journal of test findings (STAPEL_DIR/bin/test-findings.py): what the package tests of this card found, /tests#tf-ID
const TFK={'bug-repro':'воспроизвёл баг','bug-found':'нашёл ошибку',regression:'регрессия',packaging:'ошибка сборки пакета'};
function findingsHtml(t){const f=t.findings||[];if(!f.length)return '';
 return `<div class="distros findings"><b>Тест нашёл:</b> ${f.map(x=>`<a href="/tests#tf-${parseInt(x.id,10)}" title="${esc(x.package||'')}: запись журнала тестов">#${parseInt(x.id,10)}</a> (${esc(TFK[x.kind]||x.kind)}${x.test_kind?', '+esc(x.test_kind):''}${x.bug?`, <a href="https://bugzilla.altlinux.org/${parseInt(x.bug,10)}" target="_blank">баг #${parseInt(x.bug,10)}</a>`:''})`).join(', ')}</div>`}
function aheadHtml(t){const a=t.ahead||[];if(!a.length)return '';const br=x=>x.branch==='sisyphus'?'Sisyphus':x.branch;
 return `<div class="rework ahead"><b>В ${esc(br(a[0]))} уже такая же или новее версия:</b> ${a.map(x=>`${esc(x.package)} ${esc(x.have)} (у нас ${esc(x.version)})`).join(', ')} — работа опоздала или не нужна</div>`}
function pkgTableHtml(t,key){const seen=new Set(),ents=[];
 (t.packages||[]).forEach(p=>{const e=pkgEntry(p);if(e.name&&e.name!=='rebuild'&&!seen.has(e.name)){seen.add(e.name);ents.push(e)}});
 [...Object.keys(t.docker||{}),...Object.keys(t.rdeps||{}),...Object.keys((t.distros||{}).packages||{})].forEach(n=>{if(!seen.has(n)){seen.add(n);ents.push({name:n,old:'',nw:''})}});
 if(!ents.length)return '';
 const x=t.distros||{},w=x.watch&&x.watch.length?x.watch:Object.keys(DNAME),rows=ents.map(e=>pkgRow(t,e,key,w));
 const table=`<div class="pkt"><table><thead><tr><th>Пакет</th><th>Версия</th><th title="docker: чистая установка">clean</th><th title="docker: обновление с версии Sisyphus">upgrade</th><th>Docker-тест</th><th title="зависимые пакеты: бинарные (Requires) / сборочные (BuildRequires)">Зависимые</th>${w.map(d=>`<th>${esc(DNAME[d]||d)}</th>`).join('')}${t.branch_link?'<th title="копия какого релиза Сизифа: как попала (copy / тег Сизифа / src.rpm), задача Сизифа, что в Сизифе сейчас">Сизиф</th>':'<th title="когда агент смотрел спеки и патчи других дистрибутивов (scripts/distro_sources.py)">Исходники</th>'}</tr></thead><tbody>${rows.map(r=>r.html).join('')}</tbody></table></div>`;
 if(ents.length<=3)return `<div class="pkts">${table}</div>`;
 const runs=m=>rows.filter(r=>r.docker&&(r.docker.runs||[]).some(x=>x.mode===m&&x.result==='passed')).length,fails=m=>rows.filter(r=>r.docker&&(r.docker.runs||[]).some(x=>x.mode===m&&x.result==='failed')).length;
 const fl=m=>fails(m)?` <span class="bad">${fails(m)} ✗</span>`:'';
 const cnt={};rows.forEach(r=>[...r.bad,...r.warn].filter(p=>p!=='зависимые').forEach(p=>cnt[p]=(cnt[p]||0)+1));
 const probs=Object.entries(cnt).map(([p,k])=>`<span class="${rows.some(r=>r.bad.includes(p))?'bad':'warn'}">${k} ${esc(p)}</span>`).join(', ');
 const rd=rows.filter(r=>r.rd).map(r=>esc(r.name)+' '+r.rd);
 const sum=`<b>${plural(ents.length,'пакет','пакета','пакетов')}</b> · docker ${runs('clean')}/${ents.length} clean ✓${fl('clean')}, upgrade ${runs('upgrade')}${fl('upgrade')} · зависимых: ${t.rdeps?(rd.length?`<span class="warn">${rd.join(', ')}</span>`:'нет'):'<span class="spin"></span>'}${probs?' · проблемы: '+probs:''}`;
 return `<details class="pkts"${dk(key+':pk')}><summary>${sum}</summary>${table}</details>`}
// test rebuild of the consumers in girar: a copy of the task + rebuild subtasks, removed after the main task is DONE
// the automatic girar writes run as command jobs of the dispatcher (board_external_actions.py): what is queued,
// running or has just finished for this task, with a link to the job
function extHtml(task){task=parseInt(task,10);const L=((LASTS||{}).external||[]).filter(x=>parseInt(x.task,10)===task||((x.params||{}).tasks||[]).map(Number).includes(task)||((x.params||{}).mains||[]).map(Number).includes(task));
 if(!L.length)return '';const ST={queued:'в очереди заданий',running:'выполняется',finished:'выполнено',refused:'не выполнено',abandoned:'снято без выполнения'};
 return L.slice(0,3).map(x=>{const failed=x.state==='finished'&&x.rc!==0,bad=failed||x.state==='refused';
  return `<div class="ext ${bad?'bad':x.state==='finished'?'ok':'mute'}" title="${esc((x.output||'').slice(-400))}">${esc(x.title||x.action)}: ${esc(failed?'ошибка, rc '+x.rc:ST[x.state]||x.state)} · <a href="/agent-logs?job=${encodeURIComponent(x.job)}" title="Задание диспетчера (без модели), которое выполняет действие">задание</a></div>`}).join('')}
function rdepsTaskHtml(t){const x=t.rdeps_task,r=t.rdeps||{};const n=new Set(Object.values(r).flatMap(d=>[...(d.build||[]),...(d.runtime||[])])).size;
 if(x&&!x.removed)return `<div class="rdeps"><b>Тестовая пересборка зависимых:</b> ${taskA(x.task)} <span class="st ${esc(x.state||'')}">${esc(x.state||'')}</span> · ${(x.rebuilds||[]).length} пакетов${(x.failed||[]).length?` · <span class="bad">не собрались: ${x.failed.map(esc).join(', ')}</span>`:x.state==='TESTED'?' · <span class="ok">все собрались</span>':''}${(x.skipped||[]).length?' · <span class="mute">не скопированы: '+x.skipped.map(esc).join(', ')+'</span>':''} <span class="mute">(удалится после коммита основной задачи)</span></div>`;
 if(!n||!['TESTED','EPERM','FAILED'].includes((t.live||{}).state))return '';
 return `<div class="rdeps"><button class="sm fix" onclick="rdepsTask(${t.task},${n},this)" title="Новая test-only задача: копия этой задачи + rebuild всех зависимых (BuildRequires и Requires), сообщение «test rebuild»; удаляется автоматически после коммита основной">Пересобрать зависимых · ${n}</button></div>`}
async function rdepsTask(task,n,btn){if(!await askConfirm(`Тестовая пересборка ${n} зависимых пакетов для #${task}: новая test-only задача girar (копия + rebuild), удалится после коммита основной.`))return;
 btn.disabled=true;btn.innerHTML='<span class="spin"></span>создаю задачу…';let r=await fetch('/api/rdeps-task',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({task})}),j=await r.json();
 if(r.status===409&&j.too_many&&await askConfirm(j.error+'\nВсё равно пересобрать все?')){r=await fetch('/api/rdeps-task',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({task,force:true})});j=await r.json()}
 toast(r.ok?'Тестовая пересборка создана':'Ошибка: '+(j.error||j.output||r.status),10000);load(true)}
// a task number: link to our card (/review#card-N; a gone card - the archive), girar as a small arrow
function cardHere(t){const c=document.getElementById('card-'+t);if(!c||!c.offsetParent)return true;c.scrollIntoView({behavior:'smooth',block:'center'});c.classList.add('hl');setTimeout(()=>c.classList.remove('hl'),3000);history.replaceState(null,'','#card-'+t);return false}
function taskA(t,cls){t=parseInt(t,10);return `<a${cls?' class="'+cls+'"':''} href="/review#card-${t}" onclick="return cardHere(${t})" title="Карточка задачи на доске">#${t}</a> <a class="mute" href="${TASKURL}${t}/" target="_blank" title="Задача в girar">↗</a>`}
// a source package name as a link to its packages.altlinux.org page (dependent packages lists)
function pkgA(n){return `<a href="${PKGURL}${encodeURIComponent(n)}/" target="_blank" title="${esc(n)} на packages.altlinux.org">${esc(n)}</a>`}
function rdepsHtml(t){const r=t.rdeps||{};const names=Object.keys(r);if(!names.length)return (t.packages||[]).length?'<div class="rdeps mute"><span class="spin"></span> зависимые пакеты: загрузка из RDB…</div>':'';
 const part=(title,list)=>{const body=list.length?list.map(pkgA).join(', '):'нет';const head=`${title} · ${list.length}`;
  return list.length>12?`<details><summary>${head}</summary><div>${body}</div></details>`:`<div><span class="rdh">${head}:</span> ${body}</div>`};
 return names.map(n=>{const d=r[n];return `<div class="rdeps"><b>${names.length>1?"Зависят от "+esc(n):"Зависят от него"}:</b>${part('бинарные (Requires)',d.runtime||[])}${part('сборочные (BuildRequires)',d.build||[])}</div>`}).join('')}
function taskRestartButton(task,live,s){if((live||{}).state!=='FAILED')return '';
 const ok=((s.allowed||{}).run||[]).includes('FAILED');
 return `<button class="sm" ${ok?'':'disabled'} title="Повторить сборку задачи в girar (gita run)" onclick="act('run',${Number(task)},'${esc(live.branch||'')}',this)">Перезапустить</button>`}
function taskReturnButton(task,s){const o=(s.task_returns||{})[task];if(!o)return '';
 return `<button class="sm" ${o.reason?'disabled':''} title="${esc(o.reason||'Передать агенту для продолжения работы')}" onclick="returnTask(${Number(task)},this)">Вернуть в работу</button>`}
async function returnTask(task,btn){const o=(LASTS.task_returns||{})[task];if(!o||o.reason)return;
 let packageName=o.packages[0];if(o.packages.length>1){packageName=await askPrompt('Какой пакет вернуть в работу? '+o.packages.join(', '),packageName);if(packageName===null)return;
  if(!o.packages.includes(packageName.trim())){toast('Выберите пакет из этой задачи');return}packageName=packageName.trim()}
 if(!await askConfirm('Вернуть задачу #'+task+' ('+packageName+') в работу агента?'))return;
 btn.disabled=true;try{const r=await fetch('/api/task-return',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({task,package:packageName})});const j=await r.json();
 toast(r.ok?j.message:'Ошибка: '+j.error,10000);await load()}catch(e){toast('Ошибка возврата: '+e.message,10000)}finally{btn.disabled=false}}
const TASK_ACTIONS=new Set();
async function act(kind,task,branch,btn){if(TASK_ACTIONS.has(task))return;TASK_ACTIONS.add(task);btn.disabled=true;try{const name={run:'gita run',gcommit:'gita commit',rm:'gita rm',cancel:'gita cancel'}[kind];let message='';
 if(kind==='cancel'){if(!await askConfirm('gita cancel '+task+'? Сборка задачи будет остановлена.'))return}
 else if(kind!=='rm'){message=await askPrompt(name+' '+task+(branch&&branch!=='sisyphus'?'\nПричина (-m, нужна для '+branch+'):':'\nПричина (-m, необязательно; Отмена — не выполнять):'),'');if(message===null)return;
  if(branch&&branch!=='sisyphus'&&!message.trim()){toast('Для '+branch+' нужна причина');return}}
 else if(!await askConfirm('gita rm '+task+'? Задача будет удалена.'))return;
 btn.disabled=true;const r=await fetch('/api/'+kind,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({task,message})});const j=await r.json();
 toast((r.ok?name+' '+task+'\n':'Ошибка: ')+(j.error||j.output||'').slice(-500),10000);await load()}catch(e){toast('Ошибка: '+e.message,10000)}finally{TASK_ACTIONS.delete(task);btn.disabled=false}}
// diff rendering in the browser: diff2html (jsdelivr, pinned), loaded on first use
const D2H='https://cdn.jsdelivr.net/npm/diff2html@3.4.48/bundles/';let d2hReady=null;
function loadD2H(){return d2hReady=d2hReady||new Promise((ok,bad)=>{const l=document.createElement('link');l.rel='stylesheet';l.href=D2H+'css/diff2html.min.css';document.head.appendChild(l);
 const s=document.createElement('script');s.src=D2H+'js/diff2html-ui.min.js';s.onload=ok;s.onerror=bad;document.head.appendChild(s)})}
// a new file of the commit is shown whole, highlighted by its type (highlight.js, cdnjs, pinned)
const HLJS='https://cdnjs.cloudflare.com/ajax/libs/highlight.js/11.9.0/';let hljsReady=null;
function loadHljs(){return hljsReady=hljsReady||new Promise((ok,bad)=>{for(const [css,media] of [['github','(prefers-color-scheme: light)'],['github-dark','(prefers-color-scheme: dark)']]){const l=document.createElement('link');l.rel='stylesheet';l.media=media;l.href=HLJS+'styles/'+css+'.min.css';document.head.appendChild(l)}
 const s=document.createElement('script');s.src=HLJS+'highlight.min.js';s.onload=()=>{registerPackaging(window.hljs);ok()};s.onerror=bad;document.head.appendChild(s)})}
function registerPackaging(hljs){
 // RPM spec: sections, conditionals and definitions, commands, tags, macros, ALT's "# Source-url:", changelog
 // in %files a macro starting a line is a path (%_bindir/x), only file directives are commands
 const spec=files=>()=>({name:'RPM spec',contains:[
  {className:'meta',begin:/^#\s*Source-url:/,end:/$/},
  {className:'comment',begin:/^[ \t]*#/,end:/$/},
  {className:'section',begin:/^%(?:prep|build|install|check|files|changelog|description|package|pre|post|preun|postun|pretrans|posttrans|trigger\w*|verifyscript|clean|generate_buildrequires)\b/},
  {className:'keyword',begin:/^%(?:if\w*|elif\w*|else|endif|define|global|undefine|include|def_\w+)\b/},
  // a macro starting a line inside a section is a command: %setup, %patch, %make_build, %pyproject_install…
  files?{className:'built_in',begin:/^%(?:doc|docdir|license|config|dir|attr|defattr|exclude|ghost|lang|verify|readme)\b/}
   :{className:'built_in',begin:/^%[A-Za-z_]\w*/},
  {className:'attr',begin:/^[A-Za-z][\w().-]*:/},
  {className:'title',begin:/^\* .*$/},
  {className:'bullet',begin:/^- /},
  {className:'variable',begin:/%\{[^}\n]*\}|%[A-Za-z_]\w*|%\d|\$\{\w+\}|\$\w+/},
  hljs.QUOTE_STRING_MODE]});
 hljs.registerLanguage('rpmspec',spec(false));hljs.registerLanguage('rpmspec-files',spec(true));
 hljs.registerLanguage('gearrules',()=>({name:'gear rules',contains:[
  {className:'comment',begin:/^[ \t]*#/,end:/$/},
  {className:'keyword',begin:/^[\w?-]+:/},
  {className:'variable',begin:/@\w+@/}]}))}
const LANGS={patch:'diff',diff:'diff',py:'python',sh:'bash',bash:'bash',c:'c',h:'c',cc:'cpp',cpp:'cpp',cxx:'cpp',hh:'cpp',hpp:'cpp',
 js:'javascript',mjs:'javascript',ts:'typescript',json:'json',xml:'xml',svg:'xml',ui:'xml',policy:'xml',html:'xml',css:'css',
 desktop:'ini',service:'ini',socket:'ini',timer:'ini',path:'ini',conf:'ini',ini:'ini',cfg:'ini',toml:'ini',yml:'yaml',yaml:'yaml',
 md:'markdown',pl:'perl',pm:'perl',rs:'rust',go:'go',mk:'makefile',sql:'sql',rb:'ruby',lua:'lua',php:'php',java:'java'};
function langOf(path){const base=path.split('/').pop();
 if(base.endsWith('.spec'))return'rpmspec';if(/(^|\/)\.gear\/rules$/.test(path))return'gearrules';if(/^(GNU)?[Mm]akefile/.test(base))return'makefile';
 const lang=LANGS[(base.match(/\.([^.]+)$/)||[])[1]];return lang&&window.hljs&&hljs.getLanguage(lang)?lang:'plaintext'}
// git's chunk of one new text file -> its path and content, else null
function newFile(chunk){if(!/^new file mode/m.test(chunk)||!/^@@/m.test(chunk))return null;
 const path=(chunk.match(/^\+\+\+ b\/(.*)$/m)||chunk.match(/^diff --git a\/.* b\/(.*)$/m))[1];
 const lines=chunk.slice(chunk.search(/^@@/m)).split('\n').slice(1).filter(l=>l.startsWith('+')).map(l=>l.slice(1));
 return {path,text:lines.join('\n')}}
function newFileBlock(file){const n=file.text.split('\n').length;const box=document.createElement('div');box.className='nf';
 box.innerHTML=`<div class="nfh"><b>${esc(file.path)}</b><span class="badge">новый файл · ${n} стр.</span></div><div class="nfb"><pre class="nfn"></pre><pre class="nfc"><code class="hljs"></code></pre></div>`;
 box.querySelector('.nfn').textContent=Array.from({length:n},(_,i)=>i+1).join('\n');const code=box.querySelector('code');
 const lang=langOf(file.path);
 if(!window.hljs)code.textContent=file.text;
 else if(lang==='rpmspec')code.innerHTML=specLines(file.text);
 else code.innerHTML=hljs.highlight(file.text,{language:lang,ignoreIllegals:true}).value;
 return box}
// a spec line by line: lines inside %if…%endif are shifted right with a guide per nesting level
function specLines(text){let depth=0,files=false;return text.split('\n').map(line=>{
  const section=line.match(/^%(prep|build|install|check|files|changelog|description|package|pre|post\w*|preun|pretrans|trigger\w*|verifyscript|clean)\b/);
  if(section)files=section[1]==='files';
  const open=/^%if/.test(line),close=/^%endif\b/.test(line),middle=/^%(?:else|elif)/.test(line);
  if(close||middle)depth=Math.max(depth-1,0);
  const html=`<span class="ln" style="--d:${depth}">${hljs.highlight(line,{language:files?'rpmspec-files':'rpmspec',ignoreIllegals:true}).value}</span>`;
  if(open||middle)depth++;return html}).join('')}
function drawDiff(div,diff){if(window.Diff2HtmlUI){const ui=new Diff2HtmlUI(div,diff,{drawFileList:false,matching:'lines',outputFormat:'line-by-line',highlight:true,colorScheme:'auto',fileContentToggle:false});ui.draw();ui.highlightCode()}
 else{const p2=document.createElement('pre');p2.textContent=diff;div.appendChild(p2)}}
async function showDiff(task){$('#htitle').textContent='Diff коммита #'+task;$('#htext').style.display='none';const box=$('#hdiff');box.innerHTML='<span class="spin"></span> загрузка…';$('#hist').classList.add('wide');$('#hist').showModal();
 const [r]=await Promise.all([fetch('/api/diff?task='+task),loadD2H().catch(()=>null)]);const t=await r.text();box.innerHTML='';
 // one part per package: "### NAME TAG", commit header and message (plain text), then the diff
 for(const part of t.split(/^(?=### )/m).filter(x=>x.trim())){const k=part.search(/^diff --git /m);const head=k<0?part:part.slice(0,k),diff=k<0?'':part.slice(k);
  const pre=document.createElement('pre');pre.className='dhead';pre.textContent=head.trimEnd();box.appendChild(pre);
  if(!diff)continue;
  // files in commit order: new ones whole, runs of changed ones through diff2html
  const chunks=diff.split(/^(?=diff --git )/m);let run='';
  if(chunks.some(newFile))await loadHljs().catch(()=>null);
  const flush=()=>{if(run){const div=document.createElement('div');box.appendChild(div);drawDiff(div,run);run=''}};
  for(const chunk of chunks){const file=newFile(chunk);if(file){flush();box.appendChild(newFileBlock(file))}else run+=chunk}
  flush()}}
const SEL=new Set();
function updSel(){$('#gsel').textContent='Отмечено: '+SEL.size+(SEL.size?' ('+[...SEL].sort().map(x=>'#'+x).join(', ')+')':'');$('#gcommit').disabled=SEL.size<2}
function toggleSel(task,on){on?SEL.add(task):SEL.delete(task);updSel()}
async function selectTested(button){
 if(!LASTS)return;
 button.disabled=true;
 try{
  const tested=new Set(LASTS.review.filter(t=>t.lazy&&t.live?.state==='TESTED').map(t=>t.task));
  const visible=[...document.querySelectorAll('#review [data-lazy-task]:not(.gone)')]
   .map(el=>Number(el.dataset.lazyTask)).filter(task=>tested.has(task));
  await Promise.all(visible.map(loadCardChecks));
  renderReview();
  document.querySelectorAll('#review .sel:not(:disabled)').forEach(c=>{c.checked=true;SEL.add(+c.dataset.task)});
  updSel();
 }finally{button.disabled=false}
}
function clearSel(){SEL.clear();document.querySelectorAll('#review .sel').forEach(c=>c.checked=false);updSel()}
async function groupCommit(btn){const list=[...SEL].sort();
 const message=await askPrompt(bugDepsWarn(((LASTS||{}).review||[]).filter(x=>list.includes(parseInt(x.task,10))))+'Новая задача из '+list.length+' задач ('+list.map(x=>'#'+x).join(', ')+'):\ngita new; gita merge NEW from задачи (теги gear, src.rpm, del, copy); gita commit NEW\n\nКомментарий (-m, необязательно; Отмена — не выполнять):','');if(message===null)return;
 btn.disabled=true;btn.textContent='…';
 const r=await fetch('/api/group-commit',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({tasks:list,message})});const j=await r.json();
 btn.textContent='Commit одной задачей';
 toast(r.ok?('Запущено: новая задача из '+list.map(x=>'#'+x).join(', ')+' — ход виден в «В работе», итог — в журнале событий'):('Ошибка: '+(j.error||'')+(j.task?' (задача #'+j.task+')':'')+'\n'+(j.output||'').slice(-500)),15000);
 if(r.ok)SEL.clear();load();loadWork()}
// girar tasks (#NNNNNN) in a question text link to their cards, ALT bugs (#NNNNN) to Bugzilla
// a task without a card on the board (another user's task) links straight to girar
const hasCard=n=>[...((LASTS||{}).review||[]),...((LASTS||{}).in_work||[])].some(t=>parseInt(t.task,10)===+n)||ARCH().has(+n);
const refLinks=s=>esc(s).replace(/#(\d{4,6})\b/g,(m,n)=>n.length===6?(hasCard(n)?`<a href="/review#card-${n}" onclick="return goCard(${n})" title="карточка задачи">${m}</a>`:`<a href="${TASKURL}${n}/" target="_blank" title="задача в girar (карточки на доске нет)">${m}</a>`):`<a href="https://bugzilla.altlinux.org/${n}" target="_blank" title="баг ALT Bugzilla">${m}</a>`);
// decision texts are markdown: render them with the history renderer, flat (## sections as plain headings)
const mdHtml=s=>{try{return HX.parse(String(s).replace(/^## /gm,'### '),{has:hasCard},false)}catch(e){return refLinks(s)}};
function questionHtml(d,inCard){return `<div id="decision-${esc(d.id)}" class="rework decision"><b>Требуется решение: ${refLinks(d.title)}</b>${d.source_event?` · <a href="/events#blocked">событие</a>`:''}${d.source_job?` · <a href="/agent-logs?job=${encodeURIComponent(d.source_job)}">исходная попытка</a>`:''}${d.diagnostic_job?` · <a href="/agent-logs?job=${encodeURIComponent(d.diagnostic_job)}">проверка</a>`:''} · ${esc((d.at||'').replace('T',' ').slice(0,16))}<div class="comment md">${mdHtml(d.text||'')}</div>
  <div class="opts">${(d.options||[]).map((o,i)=>`<button ${i===0?'class="primary" title="рекомендация"':''} onclick="decide('${esc(d.id)}',this.dataset.o,this)" data-o="${esc(o)}">${esc(o)}</button>`).join('')}<button class="dsend" onclick="decide('${esc(d.id)}','',this)" title="Ctrl+Enter">Ответить комментарием</button></div>
  <textarea id="${inCard?'dtc':'dt'}-${esc(d.id)}" ${document.body.classList.contains('noauth')?'disabled title="нужен вход через Kerberos"':''} placeholder="Комментарий или свой вариант… (Ctrl+Enter — отправить)"></textarea></div>`}
function taskQuestion(d){const c=d.card,t=parseInt(c.task,10),st=(c.live||{}).state||'';
 return `<div class="card" id="dq-${esc(d.id)}"><div class="top"><a class="task" href="/review#card-${t}" onclick="return goCard(${t})" title="карточка задачи в «Задачах на проверку»">#${t}</a>${branchBadge(d.branch,true)}<span class="pkgs">${pkgsHead(c)}</span><span class="spacer"></span>${st?`<span class="st ${esc(st)}">${esc(st)}</span>`:''}</div>
  ${questionHtml(d)}<div class="actions"><a href="/review#card-${t}" onclick="return goCard(${t})">карточка задачи #${t} →</a>${(c.history||[]).map(h=>` · <a href="#" onclick="showHist('${esc(h)}');return false">история: ${esc(h)}</a>`).join('')}<span class="spacer"></span></div></div>`}
// The same decision can be answered on the home page and on its task card.
function cardQuestions(t){return ((LASTS||{}).decisions||[]).filter(d=>parseInt((d.card||{}).task||d.task,10)===parseInt(t.task,10)).map(d=>questionHtml(d,true)).join('')}
// «Требуется решение»: the filter field sits in the static header, the questions below are patched
let DF='',DLIST=[];try{DF=localStorage.getItem('rbDecisionFilter')||''}catch(e){}
function dmatch(d,f){return !f||[d.id,d.title,d.text,d.task,...(d.packages||[]),...(d.options||[])].some(x=>String(x||'').toLowerCase().includes(f))}
function renderDecisions(all,plain){DLIST=all||[];
 const cards=new Map((LASTS?.review||[]).map(t=>[Number(t.task),t]));
 if(!DQJUMPED&&location.hash.startsWith('#dq-')&&DLIST.some(d=>'#dq-'+encodeURIComponent(d.id)===location.hash&&!dmatch(d,DF.trim().toLowerCase()))){
  DF='';$('#df').value='';try{localStorage.removeItem('rbDecisionFilter')}catch(e){}}
 const put=h=>plain?$('#decisions').innerHTML=h:patch($('#decisions'),h);$('#decsec').hidden=!DLIST.length;if(!DLIST.length){$('#decisions').innerHTML='';$('#ndec').textContent='';return}
 const f=DF.trim().toLowerCase(),list=DLIST.filter(d=>dmatch(d,f));
 $('#ndec').textContent=' · '+(f?list.length+' из '+DLIST.length:DLIST.length);
 if(!list.length){put(`<div class="cards"><div class="card mute">Ничего не найдено по «${esc(DF)}».</div></div>`);return}
 put(`<div class="cards">`+list.map(d=>cards.has(Number(d.task))||d.card?.task?taskQuestion({...d,card:cards.get(Number(d.task))||d.card}):`<div class="card" id="dq-${esc(d.id)}">
  <div class="top">${branchBadge(d.branch,true)}<span class="pkgs">${esc((d.packages||[]).join(', '))}</span><span class="spacer"></span><span class="st">не в girar</span></div>
  ${d.card?pkgTableHtml(d.card,'d:'+d.id)+bugsHtml(d.card):''}${pkgTasksHtml(d.packages||[])}${questionHtml(d)}
  <div class="actions">${(d.packages||[]).map(h=>`<a href="#" onclick="showHist('${esc(h)}');return false">история: ${esc(h)}</a>`).join(' · ')}<span class="spacer"></span></div></div>`).join('')+'</div>');
 const q=location.hash.startsWith('#dq-')&&!DQJUMPED&&document.getElementById(decodeURIComponent(location.hash.slice(1)));if(q){DQJUMPED=true;q.scrollIntoView({block:'center'});q.classList.add('hl')}}
let DQJUMPED=false;
// girar tasks of all users with the question's packages (/api/package-queue), loaded once per 5 minutes:
// a question about «an open task» must show which tasks there are (the user, 2026-10-28)
const PKGQ={};
function pkgTasksHtml(names){return names.map(n=>{const e=PKGQ[n];
 if(!e||(e.d&&Date.now()-e.at>300000)){if(!e||!e.loading)loadPkgQ(n);if(!e||!e.d)return `<div class="mute sub">задачи girar с ${esc(n)}: <span class="spin"></span></div>`}
 if(!e.d)return `<div class="mute sub">задачи girar с ${esc(n)}: <span class="spin"></span></div>`;
 const g=e.d.girar||[],jobs=e.d.queued_jobs||[];
 return `<div class="sub" title="задачи girar всех пользователей с этим пакетом">${g.length?`задачи girar с <b>${esc(n)}</b>: `+g.map(t=>`<a class="badge" href="${TASKURL}${parseInt(t.task,10)}/" target="_blank" title="${esc(t.repo)} · ${esc(t.state)}${t.test_only?' · test-only':''} · try ${esc(String(t.try||''))} · ${esc(t.owner||'')}">#${parseInt(t.task,10)} ${esc(t.repo)} ${esc(t.state)} · ${esc(t.owner||'')}</a>`).join(' ')
  :`<span class="mute">задач girar с ${esc(n)} нет${e.d.error?' (ошибка: '+esc(e.d.error)+')':''}</span>`}${jobs.length?`<div class="mute">в очереди агентов: ${jobs.map(esc).join('; ')}</div>`:''}</div>`}).join('')}
async function loadPkgQ(n){PKGQ[n]={...(PKGQ[n]||{}),loading:true};let d;
 try{const r=await fetch('/api/package-queue?name='+encodeURIComponent(n));d=await r.json()}catch(x){d={error:String(x)}}
 PKGQ[n]={d,at:Date.now()};renderDecisions(DLIST)}
// the question block stays dimmed and locked (spinner on the pressed button) until the page data is reloaded
async function decide(id,answer,btn){const text=((btn.closest('.decision')||document).querySelector('textarea')||{}).value||'';if(!answer&&!text.trim()){toast('Напишите комментарий');return}
 const box=btn.closest('.decision'),ctl=[...box.querySelectorAll('button,textarea')],was=ctl.map(x=>x.disabled),label=btn.innerHTML;
 const unlock=()=>{box.classList.remove('busy');ctl.forEach((x,i)=>x.disabled=was[i]);btn.innerHTML=label};
 box.classList.add('busy');ctl.forEach(x=>x.disabled=true);btn.innerHTML='<span class="spin"></span>'+label;
 try{const r=await fetch('/api/decision',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id,answer,text})});const j=await r.json();
  toast(r.ok?'Решение передано: '+(answer||text):'Ошибка: '+(j.error||''));if(!r.ok){unlock();return}await load()}
 catch(e){toast('Ошибка сети: '+e);unlock()}}
// what a POSTPONED task waits for (gita deps): the tasks with their states, links to their cards
function taskStates(){const m={};const s=LASTS||{};[...(s.review||[]),...(s.committed||[])].forEach(x=>{if(x.live)m[parseInt(x.task,10)]=x.live.state});
 (s.other||[]).forEach(x=>m[x.task]=x.state);return m}
function depLink(x,cards,sent){return cards.has(x)?`href="/review#card-${x}" onclick="return goCard(${x})" title="карточка задачи"`
 :ARCH().has(x)?`href="/archive#card-${x}" title="задача уже не в girar: карточка в архиве"`:sent.has(x)?`href="/tasks#ctask-${x}" title="задача отправлена на коммит: «Задачи girar»"`:`href="${TASKURL}${x}/" target="_blank" title="задача в girar"`}
// folding: any card on «Задачи на проверку»; POSTPONED cards are folded unless opened (choice kept in the browser)
let CFOLD={};try{CFOLD=JSON.parse(localStorage.getItem('rbFold')||'{}')}catch(e){}
function pkgsPlain(t){return (t.packages||[]).map(p=>String(p).split(' ')[0]).slice(0,4).join(', ')+((t.packages||[]).length>4?'…':'')}
function jumpTo(task){const c=document.getElementById('card-'+task);if(c){c.scrollIntoView({behavior:'smooth',block:'start'});c.classList.add('hl');setTimeout(()=>c.classList.remove('hl'),2500)}else location.hash='#card-'+task}
function cardFolded(t){const v=CFOLD[t.task];return v===undefined?((t.live||{}).state==='POSTPONED'||!!t.test_rebuild):v}
function foldCard(task){const t=((LASTS||{}).review||[]).find(x=>x.task===task)||{task};CFOLD[task]=!cardFolded(t);
 try{localStorage.setItem('rbFold',JSON.stringify(CFOLD))}catch(e){}
 const c=document.getElementById('card-'+task);if(c){const b=c.querySelector('.cbody'),f=c.querySelector('.fold');if(b)b.hidden=CFOLD[task];if(f)f.textContent=CFOLD[task]?'▸':'▾'}}
// an ACL member: a maintainer links to his page on packages.altlinux.org, a group (@nobody...) explains itself
const ACLG={nobody:'@nobody: у пакета нет сопровождающего',everybody:'@everybody: исправлять пакет может любой сопровождающий',core:'@core: пакет базовой системы, группа сопровождающих @core'};
function aclWho(x,me){if(x[0]==='@'){const g=x.slice(1);return `<span class="acl-group" title="${esc(ACLG[g]||x+': группа сопровождающих girar, собирать пакет может любой её участник')}">${esc(x)}</span>`}
 const l=`<a href="https://packages.altlinux.org/ru/sisyphus/maintainers/${encodeURIComponent(x)}/" target="_blank" rel="noopener" title="Пакеты ${esc(x)} на packages.altlinux.org">${esc(x)}</a>`;return x===me?`<b>${l}</b>`:l}
// ACL of the card's packages (girar, branch of the task): own packages plain, others highlighted
function aclHtml(t){const a=t.acl||{},ks=Object.keys(a);if(!ks.length||((t.live||{}).branch||'sisyphus')!=='sisyphus')return '';const me=(WHO||'').split('@')[0];
 const one=(n,m)=>m==null?`<span class="mute" title="ACL ещё загружается">${ks.length>1?esc(n)+': ':''}ACL…</span>`:!m.length?(((t.live||{}).branch||'sisyphus')==='sisyphus'?`<span class="mute" title="В ACL Сизифа пакета нет: новый пакет">${ks.length>1?esc(n)+': ':''}нет (новый)</span>`:`<span class="mute" title="У пакета нет своего ACL в ветке ${esc(t.live.branch)}: в ветках это обычно, пакет не новый">${ks.length>1?esc(n)+': ':''}в ветке пусто</span>`):
  `<span class="${m[0]===me||!me?'':'acl-other'}" title="ACL ${esc(n)}: ${esc(m.join(' '))}">${ks.length>1?esc(n)+': ':''}${m.slice(0,4).map(x=>aclWho(x,me)).join(' ')}${m.length>4?' …':''}</span>`;
 return `<span class="badge acl" title="ACL пакетов в ${esc((t.live||{}).branch||'sisyphus')}">ACL: ${ks.map(n=>one(n,a[n])).join('; ')}</span>`}
function dependsHtml(t){const d=((t.live||{}).depends||[]).map(x=>parseInt(x,10)).filter(x=>x>0);if(!d.length)return '';
 const st=taskStates(),cards=new Set(((LASTS||{}).review||[]).map(x=>parseInt(x.task,10))),sent=new Set(((LASTS||{}).committed||[]).map(x=>parseInt(x.task,10)));
 return `<div class="deps">${(t.live||{}).state==='POSTPONED'?'Ждёт':'Зависит от'}: `+d.map(x=>`<a ${depLink(x,cards,sent)}>#${x}</a>${st[x]?` <span class="st ${esc(st[x])}">${esc(st[x])}</span>`:' <span class="mute">(не наша или DONE)</span>'}`).join(', ')
  +(d.every(x=>st[x]==='TESTED')?' <span class="mute">— соберётся после коммита этих задач</span>':'')+'</div>'}
// «Ждёт решения бага» (bug_deps.py): the task waits for an ALT Bugzilla bug; Commit asks while it is open
function bugDepClosed(x){return ['RESOLVED','CLOSED','VERIFIED'].includes(x.status)||!!x.resolved}
function bugDepsHtml(t){const d=t.bug_deps||[];if(!d.length)return '';
 return '<div class="deps">Ждёт решения бага: '+d.map(x=>{const n=parseInt(x.bug,10),done=bugDepClosed(x);
  return `<span><a href="https://bugzilla.altlinux.org/${n}" target="_blank">#${n}</a>${x.summary?' — '+esc(x.summary):''}${x.status?` <span class="st">${esc(x.status)}${x.resolution?' '+esc(x.resolution):''}</span>`:' <span class="mute">(статус ещё не получен)</span>'}${x.component?' <span class="mute">('+esc(x.component)+')</span>':''}${done?' <b class="ok">— решён</b>':''}${x.note?' <span class="mute">· '+esc(x.note)+'</span>':''} <button class="sm" title="Снять зависимость от бага" onclick="bugDep(${parseInt(t.task,10)},${n},true)">×</button></span>`}).join('; ')+'</div>'}
function bugDepsWarn(cards){const w=cards.flatMap(t=>(t.bug_deps||[]).filter(x=>!bugDepClosed(x)).map(x=>`#${parseInt(t.task,10)} ждёт решения бага #${parseInt(x.bug,10)}${x.status?' ('+x.status+')':''}${x.summary?': '+x.summary:''}`));
 return w.length?'⚠ '+w.join('\n⚠ ')+'\nВсё равно коммитить? Отмена — не коммитить.\n\n':''}
async function bugDep(task,bug,remove){let note='';
 if(!remove){const v=await askPrompt('#'+task+' ждёт решения бага в ALT Bugzilla.\nНомер бага или ссылка на него:','');if(v===null||!v.trim())return;bug=v.trim();
  const n=await askPrompt('Чего ждём от бага #'+bug.replace(/\D+/g,' ').trim().split(' ').pop()+' (необязательно):','');if(n===null)return;note=n.trim()}
 const r=await fetch('/api/bug-dep',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({task,bug,note,remove})});const j=await r.json();
 toast(r.ok?(remove?'Зависимость от бага снята':'#'+task+' ждёт решения бага'):'Ошибка: '+(j.error||''));load()}
function pkgsHead(t){const p=t.packages||[];return p.length>3?`<span title="${esc(p.join('\n'))}">${esc(pkgEntry(p[0]).name)} и ещё ${plural(p.length-1,'пакет','пакета','пакетов')}</span>`:pkgsDel(p)}
// a removal stands out: «NAME (delete)» in red
function pkgsDel(p){return (p||[]).map(x=>/\(delete\)/.test(x)?`<span class="pkdel" title="пакет удаляется из репозитория">${esc(x)}</span>`:esc(x)).join(', ')}
// test stands (STAPEL_DIR/bin/board-stand.py): VMs/containers in use for a task or package — seen, and removed when the work is over
function standLine(x){const ago=Math.round((Date.now()-Date.parse(x.created))/3600000);
 return `<b>${esc({vm:'ВМ',ct:'контейнер',docker:'docker'}[x.kind]||x.kind)} ${esc(x.name)}</b>${x.vmid?' · VMID '+x.vmid:''}${x.ip?' · '+esc(x.ip):''}`+
  `${x.proxmox_url?` · <a href="${escUrl(x.proxmox_url)}" target="_blank">Proxmox (gefest)</a>`:''}${x.url?` · <a href="${escUrl(x.url)}" target="_blank">открыть</a>`:''}`+
  `${x.access?` · <code>${esc(x.access)}</code>`:''}${x.script?` · <span class="mute">${esc(x.script)}</span>`:''} <span class="mute">· ${ago<48?ago+' ч':Math.round(ago/24)+' дн'}</span>${x.note?`<div class="mute">${esc(x.note)}</div>`:''}`}
function standsOf(t){const pk=new Set([...(t.history||[]),...(t.packages||[]).map(p=>String(p).split(/[ =]/)[0].replace(/\.git$/,''))]);
 return ((LASTS||{}).stands||[]).filter(x=>(x.task&&parseInt(x.task,10)===parseInt(t.task,10))||(x.packages||[]).some(p=>pk.has(p)))}
function standsHtml(t){const st=standsOf(t);return st.length?`<div class="distros stands"><b>Стенды</b> <span class="mute">(удалить по завершении работы)</span>${st.map(x=>'<div>'+standLine(x)+'</div>').join('')}</div>`:''}
function renderStands(){const el=document.getElementById('stands');if(!el)return;const st=(LASTS||{}).stands||[];
 el.innerHTML=st.length?`<header><h1>Стенды в работе · ${st.length}</h1></header><div class="card quotacard"><span class="mute">ВМ и контейнеры для проверки пакетов: удалить, когда работа закончена</span>${st.map(x=>`<div>${esc((x.packages||[]).join(' '))}${x.task?' · <a href="/review#card-'+x.task+'">#'+x.task+'</a>':''}: ${standLine(x)}</div>`).join('')}</div>`:''}
function summaryCard(t){
 const n=Number(t.task),r=t.live;
 return `<div class="card" id="card-${n}"><div class="top"><a class="task" href="${TASKURL}${n}/" target="_blank">#${n}</a>${branchBadge(r.branch)}
  <span class="pkgs">${pkgsHead(t)}</span><span class="spacer"></span><span class="st ${esc(r.state)}">${esc(r.state)}</span></div>
  <div class="sub">${esc(t.summary_only)} · ${subtasksHtml(r.subtasks)}</div>${approvalsHtml(r.subtasks)}${dependsHtml(t)}${cardQuestions(t)}
  <div class="actions"><a href="${GIRAR}${n}/logs/" target="_blank">Логи girar</a> ${taskReturnButton(n,LASTS)}</div></div>`}
function reviewCard(t,q=''){if(t.summary_only)return summaryCard(t);
 const st=(t.live||{}).state||'';const tr=t.test_rebuild;const ig=t.in_group,blockers=t.commit_blockers||[],blocked=blockers.length>0,why=blockers.join('\n');return `<div class="card${tr?' testrb':''}${ig?' ingroup':''}${t.branch_wait?' bwait':''}${!q&&location.hash==='#card-'+t.task?' hl':''}" id="${q?'dcard':'card'}-${t.task}"${!q&&t.lazy?' data-lazy-task="'+Number(t.task)+'"':''}>${t.lazy?'<div class="mute"><span class="spin"></span> загружаю проверки карточки…</div>':''}${t.branch_wait?`<div class="bw" title="Задача Сизифа выполнена (DONE); карточка уйдёт в архив, когда будут готовы копии в ветках">✓ в Сизифе · ждёт веток: ${t.branch_wait.map(w=>`${esc(w.branch)} ${taskA(w.task)} <span class="st ${esc(w.state)}">${esc(w.state)}</span>`).join(' · ')}</div>`:''}${ig?`<div class="igroup">в групповом commit → ${ig.new?`${taskA(ig.new)}`:'новая задача'} · ${esc(ig.step||'')} <span class="spin"></span></div>`:''}
  <div class="top">${tr?`<span class="badge trb" title="Тестовая пересборка зависимых: не коммитится">тестовая пересборка зависимых для <a href="#card-${tr}" onclick="jumpTo(${tr});return false">#${tr}</a>${(()=>{const m=((LASTS||{}).review||[]).find(x=>parseInt(x.task,10)===parseInt(tr,10));return m?' ('+esc(pkgsPlain(m))+')':''})()}</span>`:''}<input type="checkbox" class="sel" data-task="${t.task}" ${tr?'hidden':''} ${SEL.has(t.task)?'checked':''} ${blocked?'disabled title="'+esc(why)+'"':t.in_group?'disabled title="уже в групповом commit"':st==='TESTED'&&!(t.rework&&['requested','working'].includes(t.rework.status))?'':'disabled title="только TESTED без переделки"'} onchange="toggleSel(${t.task},this.checked)"><a class="task" href="${TASKURL}${t.task}/" target="_blank">#${t.task}</a>${(t.live||{}).branch&&t.live.branch!=='sisyphus'?`<span class="brb" title="задача в ветке ${esc(t.live.branch)}">${esc(t.live.branch)}</span>`:''}<span class="pkgs">${pkgsHead(t)}</span>
  <span class="badge lv-${esc(t.level)}">${esc(LV[t.level]||t.level)}</span>${cveBadge(t)}${aclHtml(t)}<span class="spacer"></span><span class="st ${esc(st)}">${esc(st)}${t.live.try?' · try '+esc(t.live.try):''}</span>${t.live.try?` <a class="mute" href="${GIRAR}${parseInt(t.task,10)}/logs/" target="_blank" title="Логи girar этой задачи (events.TRY.ITER.log — ход проверок и причина FAILED)">логи</a>`:''}<button class="sm fold" onclick="foldCard(${t.task})" title="Свернуть/развернуть карточку (остаётся первая строка)">${cardFolded(t)?'▸':'▾'}</button></div>
  <div class="cbody"${cardFolded(t)?' hidden':''}>${cardUsageHtml(t)}${dependsHtml(t)}${bugDepsHtml(t)}${commentHtml(t.comment,t.task)}${(t.source_warnings||[]).map(w=>`<div class="rework rw-requested" title="Пакет в Sisyphus собирается из src.rpm (самая свежая сборка в Sisyphus — srpm или rebuild .src.rpm, bin/package-source.py), а в задачу отправлен git-репозиторием. Нужно переотправить src.rpm: rpmbs -B -a ЗАДАЧА -S"><b>Отправлен git-ом, а пакет src.rpm</b><div>${esc(w)}</div></div>`).join('')}
  ${aheadHtml(t)}${t.live&&t.live.message?`<div class="distros"><b>Сообщение задачи</b> <span class="mute">(gita run -m, будет в истории репозитория)</span>: ${esc(t.live.message)}</div>`:''}${pkgTableHtml(t,t.task)}${findingsHtml(t)}${extHtml(t.task)}${rdepsTaskHtml(t)}${standsHtml(t)}${branchLinkHtml(t)}${branchCopiesHtml(t)}
  ${bugsHtml(t)}
  ${upstreamHtml(t)}${screenshotSlot('task',t.task)}${(t.screenshot_warnings||[]).map(w=>`<div class="rework">${esc(w)}</div>`).join('')}
  ${t.rework?`<div class="rework rw-${esc(t.rework.status)}"><b>Переделка: ${esc({requested:'запрошена',working:'в работе',done:'готово'}[t.rework.status]||t.rework.status)}</b> · ${esc((t.rework.at||'').replace('T',' ').slice(0,16))}${rwExec(t.rework.execution)}<div>${esc(t.rework.text||'')}</div>${t.rework.note?`<div class="rwans"><b>Ответ:</b> ${esc(t.rework.note)}</div>`:''}</div>`:''}${rwLog(t)}
  ${q||cardQuestions(t)}<div class="actions">${(t.packages||[]).length>3?`<a href="${GIRAR}${t.task}/logs/" target="_blank">события</a> <span class="mute">· логи сборки и истории пакетов — в таблице пакетов</span>`:`${(t.subtask_ids||[]).map(i=>`<a href="${GIRAR}${t.task}/build/${i}/x86_64/log" target="_blank">лог ${i}</a>`).join(' · ')}${(t.subtask_ids||[]).length?` · <a href="${GIRAR}${t.task}/logs/" target="_blank">события</a> · `:''}${(t.history||[]).map(h=>`<a href="#" onclick="showHist('${esc(h)}');return false">история: ${esc(h)}</a>`).join(' · ')}`}
  <span class="spacer"></span>${(t.dirs||[]).length||(t.packages||[]).length?`<button onclick="showDiff(${t.task})" title="Коммиты релиза после предыдущего тега и диффы спека, .gear и патчей (обновление исходников только перечислено)">Diff коммита</button>`:''}${tr?'':`<button onclick="bugDep(${t.task},'',false)" title="Задача ждёт решения бага в ALT Bugzilla (не своего): баг и его статус видны в карточке, Commit спросит подтверждение, пока баг открыт">Ждёт бага</button>`}${tr?'':`<button onclick="rework(${t.task})" title="Вернуть задачу на переделку: комментарий уйдёт агенту, Commit блокируется до отметки «готово»">Переделать</button>`}
  ${taskRestartButton(t.task,t.live,LASTS||{})}
  ${(()=>{const al=(LASTS||{}).allowed||{},[k,label,cls]=stopBtn(al,st,'Удалить');const ok=(al[k]||[]).includes(st);
   return `<button class="${cls.trim()}" title="${ok?ACT_TIPS[k]:'недоступно в состоянии '+esc(st)}" ${ok?'':'disabled'} onclick="act('${k}',${t.task},'${esc((t.live||{}).branch||'')}',this)">${k==='cancel'?'Отменить':label}</button>`})()}
  ${tr?'':`<span class="commit-control"${blocked?` tabindex="0" title="${esc(why)}" aria-label="Commit недоступен: ${esc(why)}"`:''}><button class="primary" ${blocked?'disabled style="pointer-events:none"':''} onclick="commit(${t.task},this)">Commit</button></span>`}${blocked?`<div class="mute commit-blockers">До Commit: ${blockers.map(esc).join('; ')}</div>`:''}</div></div></div>`}
async function commit(task,btn){const card=((LASTS||{}).review||[]).find(x=>parseInt(x.task,10)===task)||{live:{}},cur=card.live.message||'';
 const message=await askPrompt(bugDepsWarn([card])+'gita commit '+task+'\nСообщение задачи для -m (в историю репозитория; без имени и версии пакета: «security fixes», «fix CVE-…»; пусто — без -m):',cur);if(message===null)return;btn.disabled=true;btn.textContent='…';
 const r=await fetch('/api/commit',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({task,message:message.trim()})});const j=await r.json();
 toast(r.ok?('#'+task+' отправлена на commit\n'+(j.output||'').slice(-400)):('Ошибка: '+(j.error||j.output)),10000);load()}
let rwTask=0,rwHold=false;function rework(task){rwTask=task;rwPkg='';rwHold=false;$('#rwtitle').textContent='Переделать';$('#rwtask').textContent='#'+task;$('#rwtext').value='';$('#rework').showModal()}
function holdPkg(n){rwPkg=n;rwTask=0;rwHold=true;$('#rwtitle').textContent='Отложить (hold)';$('#rwtask').textContent=n;$('#rwtext').value='';$('#rework').showModal()}
$('#rework').addEventListener('close',async()=>{if($('#rework').returnValue!=='send')return;const text=$('#rwtext').value.trim();if(!text)return;
 const r=rwHold?await fetch('/api/package-hold',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({package:rwPkg,text})})
  :rwTask?await fetch('/api/rework',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({task:rwTask,text})})
  :await fetch('/api/package-rework',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({package:rwPkg,text})});
 toast(r.ok?(rwHold?'Отложено: '+rwPkg:'Передано агенту: '+(rwTask?'#'+rwTask:rwPkg)):'Ошибка отправки');rwPkg='';if(rwHold){rwHold=false;loadQueue();load();loadWork()}});
const HX=(()=>{
 const E=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
 let CARDS=null,toks=[],ST={name:'',md:'',K:new Set(),raw:false};
 const getCards=()=>CARDS||(CARDS=fetch('/api/card-ids').then(r=>r.ok?r.json():{tasks:[]}).then(j=>new Set((j.tasks||[]).map(Number))).catch(()=>new Set()));
 const stash=h=>{toks.push(h);return '\u0001'+(toks.length-1)+'\u0002'};
 const taskL=(n,K)=>stash(K.has(+n)?`<a class="ht" href="/review#card-${n}" title="карточка задачи на доске">#${n}</a><a class="hg" href="https://git.altlinux.org/tasks/${n}/" target="_blank" rel="noopener" title="задача в girar">↗</a>`:`<a class="ht" href="https://git.altlinux.org/tasks/${n}/" target="_blank" rel="noopener" title="задача в girar">#${n}</a>`);
 const bugL=n=>stash(`<a class="hb" href="https://bugzilla.altlinux.org/${n}" target="_blank" rel="noopener" title="баг ${n} в ALT Bugzilla">#${n}</a>`);
 const SC={FAILED:'bad',TESTED:'ok',DONE:'ok',EPERM:'perm',POSTPONED:'warn',AWAITING:'warn',BUILDING:'acc'};
 function inl(raw,K){
  toks=[];let s=E(raw);
  s=s.replace(/`([^`]+)`/g,(m,c)=>stash(`<code>${c}</code>`));
  // [label](url): an absolute link becomes an anchor, a relative one (a repo path) just its label
  s=s.replace(/\[([^\]\n]+)\]\(([^)\s]+)\)/g,(m,t,u)=>/^https?:\/\//.test(u)?stash(`<a class="hu-link" href="${u.replace(/&amp;/g,'&').replace(/&/g,'&amp;')}" target="_blank" rel="noopener">${t}</a>`):t);
  s=s.replace(/https?:\/\/[^\s<>\u0001]+/g,u=>{let t='';for(;;){const m=u.match(/(&quot;|[.,;:!?\]»'])$/)||(!u.includes('(')&&u.match(/\)$/));if(!m)break;t=m[0]+t;u=u.slice(0,-m[0].length)}
   const g=u.match(/^https?:\/\/github\.com\/([^\/]+\/[^\/]+)\/(?:pull|issues)\/(\d+)/);const lab=g?g[1]+'#'+g[2]:u.replace(/^https?:\/\//,'');
   return stash(`<a class="hu-link" href="${u.replace(/&amp;/g,'&').replace(/&/g,'&amp;')}" target="_blank" rel="noopener">${lab}</a>`)+t});
  s=s.replace(/\*\*([^*\n]+)\*\*/g,(m,c)=>stash(`<b>${c}</b>`));
  s=s.replace(/(баг[иаов]*|bugs?|closes:?)(\s*)((?:\(?#?\d{4,6}\)?)(?:\s*(?:,|и|and)\s*#?\d{4,6})*)/gi,(m,k,sp,l)=>k+sp+l.replace(/#?(\d{4,6})/g,(x,n)=>bugL(n)));
  s=s.replace(/(задач[аиуе]?|tasks?|таск[а-я]*)(\s+)((?:#?\d{6})(?:(?:,|\s+и|\s+and|\s*\/)\s*#?\d{6})*)/gi,(m,k,sp,l)=>k+sp+l.replace(/#?(\d{6})/g,(x,n)=>taskL(n,K)));
  s=s.replace(/(?<![\w&;\/])#(\d{6})\b/g,(m,n)=>taskL(n,K));
  s=s.replace(/(?<![\w&;\/])#(\d{5})\b/g,(m,n)=>bugL(n));
  s=s.replace(/\b(FAILED|TESTED|DONE|EPERM|POSTPONED|AWAITING|BUILDING)\b/g,(m,w)=>stash(`<span class="hs hs-${SC[w]}">${w}</span>`));
  s=s.replace(/(не удалось|Не удалось|ошибка сборки|failed to|Error:|error:|FTBFS|упал[а-я]*)/g,m=>stash(`<span class="herr">${m}</span>`));
  s=s.replace(/(?<![\w\/.~-])((?:~|\/[\w.@+-]+)(?:\/[\w.@+-]+)+\/?)/g,(m,p)=>stash(`<code class="hpath">${p}</code>`));
  s=s.replace(/(?<![\w\/.-])(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])([0-9a-f]{7,12}|[0-9a-f]{40})(?![\w.-])/g,m=>stash(`<code class="hhash">${m}</code>`));
  return s.replace(/\u0001(\d+)\u0002/g,(m,i)=>toks[+i]);
 }
 const DATE=/^(\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2})?)?(?:\s*UTC)?)(?=$|[\s:,;.)-])/;
 function itemHtml(txt,K){
  let m;
  if(m=txt.match(/^Решение пользователя\s*(.*?)\s*на «(.*?)»:\s*(.*)$/s)){
   const own=m[3].match(/^свой ответ\s*[—-]\s*(.*)$/s);
   return {cls:' hdec',html:`<span class="hdl">Решение пользователя</span> <span class="mute">${E(m[1])}</span><div class="hdq">«${E(m[2])}»</div><div class="hda">${own?'<span class="mute">свой ответ:</span> ':''}${inl(own?own[1]:m[3],K)}</div>`};
  }
  if(txt.startsWith('Решение пользователя'))return {cls:' hdec',html:inl(txt,K)};
  if(m=txt.match(/^Стенд #(\d+) (заведён|удалён)(.*)$/s))return {cls:'',html:`<span class="hbadge ${m[2]==='заведён'?'hb-new':'hb-del'}">${m[2]==='заведён'?'+':'−'} стенд #${m[1]}</span> <span class="mute">${m[2]}</span>${inl(m[3],K)}`};
  let d='';const dm=txt.match(DATE);let dated=false;
  if(dm){d=`<span class="hdate">${E(dm[1])}</span>`;txt=txt.slice(dm[0].length);dated=true}
  return {cls:'',html:d+inl(txt,K),dated};
 }
 function parse(md,K,newest){
  const L=md.replace(/\r/g,'').split('\n'),secs=[{h:null,units:[]}];let cur=secs[0],item=null,para=null,stack=[],i=0;
  const add=(html,o={})=>{const u={html,dated:!!o.dated,item:!!o.item};cur.units.push(u);return u};
  const lvl=ind=>{while(stack.length&&stack[stack.length-1]>ind)stack.pop();if(!stack.length||stack[stack.length-1]<ind)stack.push(ind);return stack.length-1};
  while(i<L.length){
   const line=L[i];let m;
   if(!line.trim()){item=null;para=null;stack=[];i++;continue}
   if(m=line.match(/^\s*```/)){const b=[];i++;while(i<L.length&&!/^\s*```/.test(L[i]))b.push(L[i++]);i++;add(`<pre class="hcode">${E(b.join('\n'))}</pre>`);item=para=null;continue}
   if(/^\s*\|/.test(line)){const rows=[];while(i<L.length&&/^\s*\|/.test(L[i]))rows.push(L[i++]);
    const cells=r=>r.trim().replace(/^\|/,'').replace(/\|$/,'').split('|').map(c=>c.trim());
    const sep=rows.length>1&&/^[\s|:-]+$/.test(rows[1]);const head=sep?cells(rows[0]):null,body=rows.slice(sep?2:0).map(cells);
    add(`<div class="htw"><table class="ht-tab">${head?`<thead><tr>${head.map(c=>`<th>${inl(c,K)}</th>`).join('')}</tr></thead>`:''}<tbody>${body.map(r=>`<tr>${r.map(c=>`<td>${inl(c,K)}</td>`).join('')}</tr>`).join('')}</tbody></table></div>`);item=para=null;continue}
   if(m=line.match(/^(#{1,6})\s+(.*)$/)){
    const n=m[1].length,o=itemHtml(m[2],K);
    if(n===2){cur={h:o.html,units:[]};secs.push(cur)}else add(`<h${Math.min(n+1,6)} class="hh hh${n}">${o.html}</h${Math.min(n+1,6)}>`);
    item=para=null;stack=[];i++;continue}
   if(m=line.match(/^(\s*)([-*+]|\d+[.)])\s+(.*)$/)){
    const ind=m[1].replace(/\t/g,'    ').length,n=lvl(ind),o=itemHtml(m[3],K),mk=/\d/.test(m[2])?m[2]:'';
    const h=`<div class="hli l${Math.min(n,6)}${o.cls}" style="--l:${Math.min(n,6)}">${mk?`<span class="hnum">${E(mk)}</span> `:''}${o.html}</div>`;
    if(n>0&&item)item.html+=h;else item=add(h,{dated:o.dated,item:true});
    para=null;i++;continue}
   if(m=line.match(/^>\s?(.*)$/)){add(`<blockquote class="hq">${inl(m[1],K)}</blockquote>`);i++;continue}
   const ind=line.match(/^\s*/)[0].length;
   if(item&&ind>0){item.html+=`<div class="hcont" style="--l:${Math.max(stack.length-1,0)+1}">${inl(line.trim(),K)}</div>`;i++;continue}
   if(para)para.html=para.html.replace(/<\/p>$/,'<br>'+inl(line.trim(),K)+'</p>');else para=add(`<p>${inl(line.trim(),K)}</p>`);
   i++;
  }
  const rev=us=>{const out=[];let run=[];const fl=()=>{out.push(...run.reverse());run=[]};for(const u of us){if(u.dated)run.push(u);else{fl();out.push(u)}}fl();return out};
  let list=secs;
  if(newest){list=[secs[0],...secs.slice(1).reverse()];list.forEach(s=>s.units=rev(s.units))}
  const many=list.length>8;
  return list.filter(s=>s.units.length||s.h).map((s,k)=>{const body=s.units.map(u=>`<div class="hu">${u.html}</div>`).join('');
   if(s.h===null)return `<div class="hpre">${body}</div>`;
   return `<details class="hsec"${!many||k<=3?' open':''}><summary><span class="hst">${s.h}</span><span class="hcnt">${s.units.filter(u=>u.item).length||''}</span></summary><div class="hbody">${body}</div></details>`}).join('');
 }
 let newest=true;try{newest=localStorage.getItem('rbHistNewest')!=='0'}catch(e){}
 async function draw(){
  const out=$('#hout');if(!out)return;
  if(ST.raw){out.innerHTML=`<pre class="hraw">${E(ST.md)}</pre>`;return}
  out.innerHTML=parse(ST.md,ST.K,newest);filter();
 }
 function filter(){
  const q=($('#hq')||{value:''}).value.trim().toLowerCase(),out=$('#hout');if(!out||ST.raw)return;
  out.querySelectorAll('.hu').forEach(u=>u.hidden=!!q&&!u.textContent.toLowerCase().includes(q));
  out.querySelectorAll('details.hsec').forEach(d=>{const any=!!d.querySelector('.hu:not([hidden])'),hm=d.querySelector('summary').textContent.toLowerCase().includes(q);
   if(q){d.hidden=!any&&!hm;if(hm&&!any)d.querySelectorAll('.hu').forEach(u=>u.hidden=false);if(any||hm)d.open=true}else d.hidden=false});
 }
 async function show(name,md){
  const box=$('#htext');
  if(md===null){box.innerHTML='<div class="mute">нет истории</div>';return}
  ST={name,md,K:await getCards(),raw:false};
  box.innerHTML=`<div class="hbar"><input type="search" id="hq" placeholder="поиск по истории" autocomplete="off"><label class="hnl" title="Свежие записи сверху: секции и датированные пункты в обратном порядке"><input type="checkbox" id="hnew"${newest?' checked':''}> сначала новые</label><button class="sm" id="hfold" title="Свернуть/развернуть все секции">свернуть</button><button class="sm" id="hraw" title="Исходный текст markdown — для копирования">Как текст</button><button class="sm" id="hcopy" hidden>Копировать</button></div><div id="hout"></div>`;
  $('#hq').oninput=filter;
  $('#hnew').onchange=e=>{newest=e.target.checked;try{localStorage.setItem('rbHistNewest',newest?'1':'0')}catch(x){}draw()};
  $('#hfold').onclick=e=>{const ds=[...document.querySelectorAll('#hout details.hsec')],open=ds.some(d=>d.open);ds.forEach(d=>d.open=!open);e.target.textContent=open?'развернуть':'свернуть'};
  $('#hraw').onclick=e=>{ST.raw=!ST.raw;e.target.textContent=ST.raw?'Разметка':'Как текст';$('#hcopy').hidden=!ST.raw;$('#hq').disabled=ST.raw;$('#hnew').disabled=ST.raw;$('#hfold').disabled=ST.raw;draw()};
  $('#hcopy').onclick=async e=>{try{await navigator.clipboard.writeText(ST.md);e.target.textContent='Скопировано'}catch(x){const r=document.createRange();r.selectNodeContents($('#hout pre'));getSelection().removeAllRanges();getSelection().addRange(r);e.target.textContent='Выделено'}setTimeout(()=>e.target.textContent='Копировать',1500)};
  draw();
 }
 return {show,parse,inl};
 })();
async function showHist(n){$('#htext').style.display='';$('#hdiff').innerHTML='';$('#hist').classList.remove('wide');$('#htitle').textContent=n;$('#htext').innerHTML='<span class="spin"></span> загрузка истории…';if(!$('#hist').open)$('#hist').showModal();const r=await fetch('/history/'+encodeURIComponent(n));HX.show(n,r.ok?await r.text():null)}
let WHO='',AUTH={};function authHelp(){const p=AUTH.principal||'ИМЯ@REALM',d=AUTH.domain||location.hostname;showInfo('Действия доступны только после входа через Kerberos.\n\n1. Проверьте билет: klist\n2. Если билета нет: kinit '+p+'\n3. Firefox: about:config -> network.negotiate-auth.trusted-uris = '+d+'\n4. Откройте страницу по полному имени: http://'+(AUTH.fqdn||location.hostname)+':'+location.port+'/ и обновите её')}
async function checkAuth(){const a=document.getElementById('auth');let j={};try{const r=await fetch('/api/whoami',{credentials:'include'});j=await r.json()}catch(e){}
 WHO=j.user||'';AUTH=j.help||{};const ok=!j.kerberos||(j.authenticated&&j.allowed);document.body.classList.toggle('noauth',!ok);
 document.querySelectorAll('.decision textarea,#rwtext,#addname').forEach(x=>x.disabled=!ok);
 a.innerHTML=!j.kerberos?'':j.authenticated?`<span class="auth-user ${j.allowed?'auth-allowed':'auth-denied'}" title="${j.allowed?'Kerberos: действия разрешены':'Kerberos: этому пользователю действия запрещены'}">${esc(j.user)}</span>`
  :'<span class="auth-help" onclick="authHelp()" title="Нажмите, чтобы узнать, как войти через Kerberos">Не вошли</span>'}
checkAuth().then(()=>load());
const QST={'in-progress':'в работе','ready':'готовы к сборке','built':'собраны','needs-review':'на ревью','pending':'задача girar уже есть','tested':'TESTED/отправлены','needs-disambiguation':'неясна цель','blocked':'заблокированы','held':'отложены','done':'готово','up-to-date':'актуальны','ignored':'не проверять','current-version-unavailable':'нет текущей версии в Sisyphus'};
let QOPEN=new Set(['in-progress','ready','built','needs-review','pending']);
let QDATA=null,QF='';try{QF=localStorage.getItem('rbQueueFilter')||''}catch(e){}
let BDATA=null,BF='',BSTATE='';try{BF=localStorage.getItem('rbBugFilter')||'';BSTATE=localStorage.getItem('rbBugState')||''}catch(e){}
// «Мои баги» by state: not taken yet (К решению), a reply draft waits for «Ответить» (Готов черновик),
// our comment is in the bug (Ответ дан), the rest is in work
function bugReplyPosted(r){const rp=r.reply||{};return !['requested','after-commit'].includes(rp.status)&&!!(r.replied||rp.status==='posted')}
function bugBucket(r){return !r?'todo':bugReplyPosted(r)?'replied':r.draft?'draft':'work'}
const BSTATES={todo:'К решению',work:'В работе',draft:'Готов черновик',replied:'Ответ дан'};
function setBugState(k){BSTATE=BSTATE===k?'':k;try{localStorage.setItem('rbBugState',BSTATE)}catch(e){}renderMyBugs()}
async function loadMyBugs(){try{const r=await fetch('/api/my-bugs');BDATA=await r.json();renderMyBugs();if(LASTS)renderReview()}catch(e){}}
// the reply draft of a bug is shown on the task card too: «Мои баги» are not on /review (the user, 2026-10-20)
// what this build does with an open bug: fix it here («Решить» reworks the task on review), leave it for a separate
// task (bugs-addressed.py lets the send pass), or answer it (draft buttons); chosen before or after the worker runs
function cardBugChoice(x){const r=((BDATA||{}).requested||{})[x.id]||{};const p=esc(x.pkg);
 if(r.status==='separate')return ` <span class="badge" title="${esc((r.user||'')+' '+(r.at||'').slice(0,16).replace('T',' '))}">отдельной задачей</span> <button class="sm" onclick="separateBug('${p}',${x.id},true,this)" title="Вернуть баг в эту сборку: отправка снова потребует его решить">вернуть в сборку</button>`;
 const pending=['requested','after-commit'].includes((r.reply||{}).status);
 // «нужно решение» with a draft reply: the user still chooses between a fix, a separate task and the reply
 if(r.replied||r.closed||pending||(r.status&&!['needs-user','open'].includes(r.status)))return ' <span class="badge">'+bugStateHtml(r)+'</span>';
 return (r.status?' <span class="badge">'+bugStateHtml(r)+'</span>':'')+` <button class="sm fix" onclick="fixBugs('${p}',[${x.id}],this)" title="Исправить в этом релизе: переделка задачи на проверке, в changelog closes: #${x.id}">Решить в этом релизе</button> <button class="sm" onclick="separateBug('${p}',${x.id},false,this)" title="Эта сборка идёт без бага (проверка отправки его не требует); баг остаётся открытым, «Решить» — позже отдельной задачей">Отдельной задачей</button>`}
async function separateBug(name,bug,undo,btn){btn.disabled=true;const r=await fetch('/api/bug-separate',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({package:name,bug,undo})});const j=await r.json().catch(()=>({}));
 if(!r.ok||j.ok===false){btn.disabled=false;toast(j.error||'Не удалось');return}
 const q=((BDATA||{}).requested=(BDATA||{}).requested||{});if(undo){if(q[bug])delete q[bug].status}else q[bug]={...(q[bug]||{}),package:name,status:'separate',at:new Date().toISOString()};
 toast(undo?'Баг возвращён в сборку':'Баг #'+bug+' — отдельной задачей');if(LASTS)renderReview()}
function cardDraft(x,task){const r=((BDATA||{}).requested||{})[x.id]||{};return r.draft?draftHtml({component:x.pkg,id:x.id},r,task):''}
let BGROUP=false;try{BGROUP=localStorage.getItem('rbBugGroup')==='1'}catch(e){}
function bugState(r){const t=r.task?' #'+r.task:'';const rp=r.reply||{};
 const cl=r.closed?', закрыт '+(r.closed.resolution||''):'';
 if(bugReplyPosted(r))return 'ответ в баге'+cl;  // replied: posted through lavtomate, board-record --replied
 if(rp.status)return {requested:'ответ отправляется','after-commit':'ответ после коммита #'+(rp.task||''),declined:'не отправлять — выбран отказ'}[rp.status]||rp.status;
 return ({separate:'отдельной задачей',requested:'решается',sent:'в задаче'+t,'fixed-in-task':'в задаче'+t,fixed:'уже исправлено','not-reproduced':'не воспроизводится','not-a-bug':'не баг пакета','needs-user':'нужно решение',open:'открыт'})[r.status]||r.status||'решается'}
function bugStateHtml(r){const s=esc(bugState(r)),t=parseInt(r.task,10);if(!(t>0)||!s.endsWith('#'+t))return s;
 return s.slice(0,-String(t).length-1)+`<a href="/review#card-${t}" onclick="return goCard(${t})" title="карточка задачи в «Задачах на проверку» (нет карточки — задача в girar)">#${t}</a>`}
// the card of a task: on this page, on /review, or in /archive once the task left girar (DONE, removed)
const ARCH=()=>new Set(((LASTS||{}).archived||[]).map(x=>parseInt(x,10)));
function goCard(t){t=parseInt(t,10);if(!document.getElementById('card-'+t)&&LASTS?.review?.some(c=>Number(c.task)===t)){location.href='/review#card-'+t;return false}const c=document.getElementById('card-'+t);if(!c){if(ARCH().has(t))location.href='/archive#card-'+t;else window.open(TASKURL+t+'/','_blank');return false}if(!c.offsetParent){location.href='/review#card-'+t;return false}c.scrollIntoView({behavior:'smooth',block:'center'});c.classList.add('hl');setTimeout(()=>c.classList.remove('hl'),3000);history.replaceState(null,'','#card-'+t);return false}
function draftHtml(b,r,task){if(bugReplyPosted(r))return '';const rp=r.reply||{},pending=['requested','after-commit'].includes(rp.status),state=rp.status==='after-commit'?'отправка после коммита #'+(rp.task||'?')+' (задача DONE)':rp.status==='requested'?'ответ отправляется':rp.status==='declined'?'не отправлять — выбран отказ':'отправка не запланирована',closing=pending?(rp.close?' · с закрытием бага':' · без закрытия бага'):'';task=parseInt(task||r.task,10)||0;return `<details class="draft"><summary>черновик ответа · <strong>${esc(state)}</strong>${closing}</summary><div class="dt">${esc(r.draft)}</div>${screenshotSlot('bug',b.id)}</details>${pending?(rp.status==='after-commit'&&task&&String(rp.task)!==String(task)?`<button class="sm" onclick="declineBug('${esc(b.component)}',${b.id},this)">Не отправлять</button>`:''):`<button class="sm fix" onclick="replyBug('${esc(b.component)}',${b.id},false,this)" title="Отправить (можно поправить) текст комментарием в баг, не закрывая">Ответить</button> <button class="sm fix" onclick="replyBug('${esc(b.component)}',${b.id},true,this)" title="Отправить (можно поправить) текст в баг и закрыть его${r.resolution?' как '+esc(r.resolution):''}">Ответить и закрыть${r.resolution?' ('+esc(r.resolution)+')':''}</button>${task?` <button class="sm" onclick="replyBug('${esc(b.component)}',${b.id},${r.resolution&&r.status!=='needs-info'?'true':'false'},this,${task})" title="Ответ подождёт, пока задача #${task} станет DONE (пакет в репозитории), и тогда уйдёт в баг${r.resolution?' с закрытием '+esc(r.resolution):''}">Ответить после коммита #${task}</button>`:''}${rp.status==='declined'?'':` <button class="sm" onclick="declineBug('${esc(b.component)}',${b.id},this)" title="Сохранить черновик, но не отправлять сообщение в баг">Не отправлять</button>`}`}`}
async function declineBug(name,bug,btn){if(!await askConfirm('Не отправлять сообщение в баг #'+bug+'? Черновик сохранится.'))return;btn.disabled=true;try{const x=await fetch('/api/bug-reply-decline',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({package:name,bug})});const j=await x.json();toast(x.ok?'Баг #'+bug+': сообщение не будет отправлено':'Ошибка: '+(j.error||x.status));await loadMyBugs();await load()}finally{btn.disabled=false}}
async function replyBug(name,bug,close,btn,after){const r=((BDATA||{}).requested||{})[bug]||{};const text=await askPrompt(`Ответ в баг #${bug}${close?' (и закрыть)':''}${after?' — уйдёт после коммита #'+after+' (задача DONE)':''} — можно поправить:`,r.draft||'');if(text===null||!text.trim())return;
 btn.disabled=true;const x=await fetch('/api/bug-reply',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({package:name,bug,text,close,after:after||null})});const j=await x.json();
 toast(x.ok?(after?'Ответ в #'+bug+' уйдёт после коммита #'+after:'Передано: ответ в #'+bug):'Ошибка: '+(j.error||x.status));await loadMyBugs();await load()}
function revTask(n){const t=parseInt(((BDATA||{}).review||{})[n],10);return t>0?` <a class="badge" href="/review#card-${t}" onclick="return goCard(${t})" title="пакет уже в «Задачах на проверку» (карточка): «Решить» доделает эту сборку">в #${t}</a>`:''}
function bugRow(b,f,req,btn){const r=req[b.id];return `<div class="bi"><span class="c">${hl(b.component||'',f)}</span>${btn?revTask(b.component):''} <a href="https://bugzilla.altlinux.org/${b.id}" target="_blank">#${b.id}</a> <span class="st ${esc(b.status)}">${esc(b.status)}</span>${b.product?' <span class="badge br" title="продукт в Bugzilla">'+esc(b.product.replace(/^Branch /,''))+'</span>':''}${r?' <span class="badge" title="'+esc((r.user||'')+' '+(r.at||'').slice(0,16).replace('T',' ')+(r.text?': '+r.text:'')+(r.note?'\n'+r.note:''))+'">'+bugStateHtml(r)+'</span>':''}${btn&&(!r||r.status==='separate')?` <button class="sm fix" onclick="fixBugs('${esc(b.component)}',[${b.id}],this)" title="Решить баг: план (bug-fix-plan.py) → обновление или патч в отдельной задаче; если пакет уже на проверке — в той же сборке">Решить</button>`:''}<div>${hl(b.summary||'',f)}</div>${r&&r.draft?draftHtml(b,r):''}<div class="r">${esc(b.severity||'')} · ${esc((b.last_changed||'').slice(0,10))}${b.assignee&&b.assignee!==BDATA.maintainer?' · '+esc(b.assignee):''}</div></div>`}
// «Мои / За других / Все» as on /ftbfs: items of UPDATE_ALSO_FOR maintainers carry 'for' (bugs, queue)
const OWNM={q:'mine',b:'mine'};try{OWNM.q=localStorage.getItem('rbQueueMode')||'mine';OWNM.b=localStorage.getItem('rbBugMode')||'mine'}catch(e){}
function ownIn(k,x){return OWNM[k]==='all'||(OWNM[k]==='also')===!!x.for}
function ownChips(k,items,also){const n={mine:items.filter(x=>!x.for).length,also:items.filter(x=>x.for).length,all:items.length};
 also=also&&also.length?also:[...new Set(items.map(x=>x.for).filter(Boolean))];
 return [['mine','Мои'],['also','За других'+(also.length?' ('+also.join(', ')+')':'')],['all','Все']].map(([m,l])=>`<button class="badge filt${OWNM[k]===m?' on':''}" onclick="setOwnMode('${k}','${m}')" title="${m==='also'?'пакеты сопровождающих из UPDATE_ALSO_FOR':m==='mine'?'мои пакеты':'все'}">${esc(l)} · ${n[m]}</button>`).join('')}
function setOwnMode(k,m){OWNM[k]=m;try{localStorage.setItem(k==='q'?'rbQueueMode':'rbBugMode',m)}catch(e){}k==='q'?renderQueue():renderMyBugs()}
function renderMyBugs(){if(!BDATA)return;const f=BF.trim().toLowerCase(),every=BDATA.bugs||[],req=BDATA.requested||{};
 $('#bmode').innerHTML=ownChips('b',every,BDATA.also);const all=every.filter(b=>ownIn('b',b));
 const inwork=new Set(((QDATA&&QDATA.groups)||[]).filter(g=>!['up-to-date','ignored','done'].includes(g.status)).flatMap(g=>g.items.map(i=>i.name)));
 const counts={};all.forEach(b=>{const k=bugBucket(req[b.id]);counts[k]=(counts[k]||0)+1});
 $('#bstate').innerHTML=Object.keys(BSTATES).map(k=>`<button class="badge filt${BSTATE===k?' on':''}" onclick="setBugState('${k}')" title="показать только «${BSTATES[k]}» (ещё раз — все)">${BSTATES[k]} · ${counts[k]||0}</button>`).join('');
 const list=all.filter(b=>(!BSTATE||bugBucket(req[b.id])===BSTATE)&&(!f||(b.component+' #'+b.id+' '+b.summary+' '+b.status).toLowerCase().includes(f))).sort((a,b)=>b.id-a.id);
 const pk=new Set(all.map(b=>b.component));
 $('#btitle').innerHTML=`Мои баги · ${all.length} · ${pk.size} пакетов <button class="sm" style="float:right" onclick="toggleBugGroup()" title="Переключить вид: плоский список багов или группировка по пакетам («Решить» на группу)">${BGROUP?'плоский список':'по пакетам'}</button>`;
 $('#bmeta').textContent=(BDATA.maintainer?'сопровождающий '+BDATA.maintainer+' (ACL)':'')+(BDATA.at?' · RDB '+BDATA.at:' · загрузка из RDB…');
 let html=(f||BSTATE)&&!list.length?'<div class="mute">ничего не найдено</div>':'';
 if(BGROUP){const g=new Map();for(const b of list){if(!g.has(b.component))g.set(b.component,[]);g.get(b.component).push(b)}
  const groups=[...g.entries()].sort((a,b)=>b[1][0].id-a[1][0].id);  // by the newest bug number of the package
  html+=groups.map(([n,bs])=>{const open=bs.filter(b=>!req[b.id]).map(b=>b.id);return `<details class="bg${inwork.has(n)?' hot':''}"${f?' open':''}><summary><span class="c">${hl(n,f)}</span> · ${bs.length}${revTask(n)}${inwork.has(n)?' <span class="badge" title="пакет в очереди обновлений">в очереди</span>':''}${open.length?` <button class="sm fix" onclick="event.preventDefault();fixBugs('${esc(n)}',[${open.join(',')}],this)" title="Решить все ещё не взятые баги этого пакета одним агентом и одной задачей">Решить${bs.length>1?' '+open.length:''}</button>`:' <span class="badge">решается</span>'}</summary>${bs.map(b=>bugRow(b,f,req,false)).join('')}</details>`}).join('')}
 else html+=list.slice(0,f?500:200).map(b=>bugRow(b,f,req,true).replace('class="bi"',`class="bi${inwork.has(b.component)?' hot':''}"`)).join('')+(!f&&list.length>200?`<div class="mute">ещё ${list.length-200} — используйте поиск</div>`:'');
 patch($('#blist'),html)}
function toggleBugGroup(){BGROUP=!BGROUP;try{localStorage.setItem('rbBugGroup',BGROUP?'1':'0')}catch(e){}renderMyBugs()}
async function fixBugs(name,ids,btn){const t=((BDATA||{}).review||{})[name];const text=await askPrompt(`Решить ${ids.length>1?'баги':'баг'} ${ids.map(i=>'#'+i).join(', ')} пакета ${name}`+(t?`\nПакет уже в задаче #${t} на проверке: исправление войдёт в эту сборку (переделка задачи), новая не создаётся.`:'')+`\nКомментарий агенту (необязательно):`,'');if(text===null)return;
 btn.disabled=true;const r=await fetch('/api/bug-fix',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({package:name,bugs:ids,text})});const j=await r.json();
 toast(r.ok?'Передано агенту: '+name+' '+ids.map(i=>'#'+i).join(', '):'Ошибка: '+(j.error||r.status));loadMyBugs()}
async function loadQueue(){const r=await fetch('/api/queue');QDATA=await r.json();renderQueue();renderMyBugs()}
function qmatch(i,f){return !f||[i.name,i.for?'за '+i.for:'',i.reason,i.category,i.task,i.current,i.target,i.stage,...(i.tasks||[]).map(t=>t.task+' '+t.owner)].join(' ').toLowerCase().includes(f)}
function hl(t,f){t=esc(t);if(!f)return t;const k=t.toLowerCase().indexOf(f);return k<0?t:t.slice(0,k)+'<mark>'+t.slice(k,k+f.length)+'</mark>'+t.slice(k+f.length)}
function renderQueue(){if(!QDATA)return;const f=QF.trim().toLowerCase();
 $('#qmode').innerHTML=ownChips('q',QDATA.groups.flatMap(g=>g.items));const q={...QDATA,groups:QDATA.groups.map(g=>({...g,items:g.items.filter(i=>ownIn('q',i))}))};
 const rf=q.refresh||{};$('#qrefresh').innerHTML=(rf.running?'<span class="spin"></span>обновляется… ':'')+'манифест: '+esc((rf.last_success||'—').replace('T',' ').slice(0,16))+(rf.error?' · <span class="bad" title="'+esc(rf.error)+'">ошибка</span>':'')+((rf.skipped||[]).length?' · <span style="color:#a60" title="'+esc(rf.skipped.join('\n'))+'">пропущено: '+rf.skipped.length+'</span>':'')+' <button class="sm" onclick="refreshManifest(this)" title="Пересобрать манифест очереди сейчас (RDB: watch, версии, ACL, задачи; может занять десятки минут)">Обновить манифест</button>';
 const groups=q.groups.map(g=>({...g,items:g.items.filter(i=>qmatch(i,f))})).filter(g=>!f||g.items.length);
 const total=q.groups.reduce((n,g)=>n+g.items.length,0),shown=groups.reduce((n,g)=>n+g.items.length,0);
 $('#qtitle').textContent='Очередь обновлений · '+(f?shown+' из '+total:total);
 patch($('#qlist'),(q.error?`<div class="mute">${esc(q.error)}</div>`:'')+(f&&!shown?'<div class="mute">ничего не найдено</div>':'')+groups.map(g=>`<div class="${QOPEN.has(g.status)||f?'qopen':''}"><h3 onclick="toggleQ('${esc(g.status)}')">${esc(QST[g.status]||g.status)} · ${g.items.length}${g.hidden?` <span class="mute" title="показаны задачи последних ${g.days} дн., не больше ${g.max}; более старые готовые не выводятся">(+${g.hidden} раньше)</span>`:''}</h3><div class="qc">${g.items.map(i=>`<div class="qi"><span class="n"><a href="${PKGURL}${encodeURIComponent(i.name)}/" target="_blank" title="packages.altlinux.org">${hl(i.name,f)}</a></span>${i.history?` <button class="sm" onclick="showHist('${esc(i.name)}')" title="История сборки пакета: решения, сборки, ревью, задачи">история</button>`:''} <span class="v">${esc(i.current||'')}${i.target?' → '+esc(i.target):''}${i.newer?' <span class="badge" title="в upstream уже новее; возьмём после DONE задачи">потом '+esc(i.newer)+'</span>':''}${i.for?` <span class="badge" title="обновляю за сопровождающего ${esc(i.for)} (UPDATE_ALSO_FOR)">за ${esc(i.for)}</span>`:''}${i.ftbfs?` <span class="badge ftbfs" title="FTBFS в Sisyphus: ${esc(i.ftbfs.evr)}, ${esc(i.ftbfs.weeks)} нед.">FTBFS${i.ftbfs.weeks?' '+esc(i.ftbfs.weeks)+' нед.':''}</span>`:''}</span>${i.stage?` <span class="st BUILDING">${esc(i.stage)}</span>`:''}${i.level?` <span class="badge lv-${esc(i.level)}">${esc(LV[i.level]||i.level)}</span>`:''}${i.task?` ${taskA(i.task,"r")}`:''}${i.taskinfo&&i.taskinfo.owner?` <span class="r">${esc(i.taskinfo.state||'')} · ${esc(i.taskinfo.owner)} · создана ${esc(i.taskinfo.created||'')}</span>`:''}<div class="r">${esc(i.category||'')}${i.reason?' — '+esc(i.reason):''}</div>${(i.tasks||[]).map(t=>`<div class="r${t.stale?' stale':''}">задача ${taskA(t.task)} ${esc(t.state)} · ${esc(t.owner)} · ${esc(t.evr)}${t.stale?' — '+esc(t.stale):''}</div>`).join('')}${QRW.has(i.status)?`<button class="sm" onclick="reworkPkg('${esc(i.name)}')" title="Переделать пакет в очереди: комментарий уйдёт агенту (например, «обновляй до X» или «перейти на новый апстрим»)">Переделать</button>`:''}${QHOLD.has(i.status)?` <button class="sm" onclick="holdPkg('${esc(i.name)}')" title="Отложить пакет: в очереди станет held с вашей причиной">Отложить</button>`:''}${QIGN.has(i.status)?` <button class="sm" onclick="ignorePkg('${esc(i.name)}')" title="Больше не проверять пакет на обновления (с причиной в истории)">Не проверять</button>`:''}${i.order?` <a class="badge" href="/orders#order-${i.order.id}" title="${esc(i.order.note||'')}">заказ #${i.order.id}: ${esc({requested:'в очереди',attached:'добавлен к работе',working:'в работе',sent:'отправлен в girar',waiting:'ждёт','needs-user':'нужен ответ'}[i.order.status]||i.order.status)}</a>`:''}${(i.mismatches||[]).map(m=>` <span class="badge" title="${esc((m.reason||'')+(m.candidate_url?'\n'+m.candidate_url:'')+(m.reported?'\nсообщено: '+m.reported:''))}">ложная ${esc(m.version)}</span>`).join('')}${i.watch_url&&i.target&&QORD.has(i.status)?` <button class="sm" onclick="falseVersion('${esc(i.name)}','${esc(i.target)}','${esc(i.watch_url)}')" title="Версия от watch не этого пакета (другой проект, нумерация дистрибутива): записать в watch-mismatches, очередь её больше не предложит">Ложная версия</button>`:''}${QORD.has(i.status)&&!i.order?` <button class="sm fix" onclick="orderPkg('${esc(i.name)}',this)" title="Заказ на сборку: агент обновит пакет обычным путём (сборка, тесты, ревью, отправка); статус — на вкладке «Заказы»">В сборку</button>`:''}</div>`).join('')}</div></div>`).join(''))}
const QRW=new Set(['pending','held','blocked','needs-disambiguation','current-version-unavailable']);
const QHOLD=new Set(['in-progress','ready','built','needs-review','pending']);
const QIGN=new Set(['held','blocked']);
const QORD=new Set(['ready','held','blocked','needs-disambiguation','current-version-unavailable','needs-approval']);
// a build order; a busy package is offered as an addition to the work already going on (attach)
async function submitOrder(n,text,source,kind="build-order"){const post=(attach,separate=false)=>fetch('/api/orders',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({package:n,text,source,attach,separate,kind})});
 let r=await post(false),j=await r.json();
 if(r.status===409&&j.busy){const a=await ask('',false,'',false,{html:`<b>${esc(n)} уже в работе:</b><ul>${j.busy.map(b=>'<li>'+esc(b)+'</li>').join('')}</ul>Добавить заказ к этой работе? Агент учтёт комментарий в текущей сборке (задача на проверке — переделка в тот же релиз). Или отдельным заказом — он начнётся после текущей работы.`,buttons:[['cancel','Отмена',''],['separate','Отдельным заказом',''],['attach','Добавить к текущей работе','primary']]});
  if(!a)return false;r=await post(a.value!=='separate',a.value==='separate');j=await r.json()}
 toast(r.ok?(j.status==='attached'?'Дополнение #'+j.id+' к работе над '+n+' передано агенту':j.after?'Отдельный заказ #'+j.id+' на '+n+' — после текущей работы':'Заказ #'+j.id+' на '+n+' передан агенту'):'Ошибка: '+(j.error||r.status));return r.ok&&j}
// «В сборку» orders at once, without a comment dialog (lav 2026-12-03: orders were lost when the dialog was
// dismissed); the item shows its order right away, a comment goes on the Заказы page («Прокомментировать»)
async function orderPkg(n,btn){btn.disabled=true;btn.textContent='заказываю…';const j=await submitOrder(n,'','queue');
 if(!j){btn.disabled=false;btn.textContent='В сборку';return}
 for(const g of (QDATA&&QDATA.groups)||[])for(const i of g.items)if(i.name===n)i.order={id:j.id,status:j.status||'requested',note:null};
 renderQueue();setTimeout(loadQueue,3000)}
async function refreshManifest(btn){if(!await askConfirm('Обновить манифест очереди сейчас (watch из RDB, версии, задачи)? Это займёт несколько минут.'))return;btn.disabled=true;
 const r=await fetch('/api/queue-refresh',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});toast(r.ok?'Обновление манифеста запущено':'Ошибка');setTimeout(loadQueue,3000)}
async function falseVersion(n,v,url){const reason=await askPrompt('Ложная версия '+v+' для '+n+'\n'+url+'\nПочему (другой проект, своя нумерация дистрибутива…)?','');if(!reason)return;
 const r=await fetch('/api/watch-mismatch',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({package:n,version:v,url,reason})});
 const j=await r.json().catch(()=>({}));toast(r.ok?'Записано: '+n+' '+v+' — ложная версия':'Ошибка: '+(j.error||r.status));setTimeout(loadQueue,3000)}
async function ignorePkg(n){const text=await askPrompt('Не проверять '+n+'?\nКомментарий (необязательно):','');if(text===null)return;
 const r=await fetch('/api/package-ignore',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({package:n,text})});
 toast(r.ok?'Больше не проверяется: '+n:'Ошибка');loadQueue()}
let rwPkg='';function reworkPkg(n){rwPkg=n;rwTask=0;rwHold=false;$('#rwtitle').textContent='Переделать';$('#rwtask').textContent=n;$('#rwtext').value='';$('#rework').showModal()}
function toggleQ(st){QOPEN.has(st)?QOPEN.delete(st):QOPEN.add(st);renderQueue()}
$('#qf').value=QF;$('#qf').oninput=e=>{QF=e.target.value;try{localStorage.setItem('rbQueueFilter',QF)}catch(e){};renderQueue()};
let PENDING=[],WORK={work:[],at:''};
const pkgOf=t=>((t.history||[])[0]||((t.packages||[''])[0]||'').split(' ')[0]);
async function agentBump(id,btn){btn.disabled=true;const r=await fetch('/api/agent-bump',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id})});const j=await r.json().catch(()=>({}));
 toast(r.ok?'Задание '+id+' первое в очереди':'Ошибка: '+(j.error||r.status));loadWork()}
let WORKACT={jobs:[],live:{}},WORKOPEN=new Set();
function workToggle(el){if(el.open)WORKOPEN.add(el.dataset.job);else WORKOPEN.delete(el.dataset.job)}
function usageTotals(jobs){
 const sum=key=>{const values=jobs.map(j=>j.usage?.[key]).filter(Number.isFinite);return values.length?values.reduce((a,b)=>a+b,0):null};
 const uncached=jobs.map(j=>j.usage).filter(u=>Number.isFinite(u?.input_tokens)&&Number.isFinite(u?.cached_input_tokens)).map(u=>u.input_tokens-u.cached_input_tokens);
 return {input:sum('input_tokens'),output:sum('output_tokens'),fresh:uncached.length?uncached.reduce((a,b)=>a+b,0):null}
}
function workUsageHtml(names,task){
 const all=(WORKACT.jobs||[]).filter(j=>(j.packages||[]).some(p=>names.includes(p)));
 // a card counts the work of its own girar task (and the other jobs of the same board events); the package total separately
 const events=new Set(task?all.filter(j=>(j.tasks||[]).includes(Number(task))).map(j=>j.event):[]);
 const jobs=task?all.filter(j=>events.has(j.event)):all;
 const total=task&&all.length>jobs.length?usageTotals(all):null;
 const totalHtml=total?`<div class="work-tokens sub mute" title="Все работы с пакетами карточки за всё время, включая прошлые обновления">Всего по пакету: вход ${(total.input??0).toLocaleString('ru-RU')} · без кэша ${(total.fresh??0).toLocaleString('ru-RU')} · выход ${(total.output??0).toLocaleString('ru-RU')} · работ: ${all.length}</div>`:'';
 if(!jobs.length)return totalHtml;
 const sum=key=>{const values=jobs.map(j=>j.usage?.[key]).filter(Number.isFinite);return values.length?values.reduce((a,b)=>a+b,0):null};
 const input=sum('input_tokens'),output=sum('output_tokens');
 const calls=jobs.filter(j=>j.cli_calls>0).sort((a,b)=>(a.started||'').localeCompare(b.started||''));
 const missing=jobs.filter(j=>!Number.isFinite(j.usage?.input_tokens)||!Number.isFinite(j.usage?.output_tokens)).length;
 const uncached=jobs.map(j=>j.usage).filter(u=>Number.isFinite(u?.input_tokens)&&Number.isFinite(u?.cached_input_tokens)).map(u=>u.input_tokens-u.cached_input_tokens);
 const fresh=uncached.length?uncached.reduce((a,b)=>a+b,0):null;
 const fmt=n=>n===null?'—':n.toLocaleString('ru-RU');
 const shared=jobs.some(j=>(j.packages||[]).length>1);
 return `<div class="work-cli-count">Запусков CLI: <b>${calls.length}</b></div><details class="work-cli-list" data-dk="cli:${esc(names.join(','))}"><summary>Запуски CLI</summary><ol>${calls.map((j,i)=>`<li class="work-cli"><b>Запуск CLI #${i+1}</b> · ${esc(j.started?new Date(j.started).toLocaleString('ru-RU'):'время неизвестно')} · ${esc(j.status||'')} <a href="/agent-logs?job=${encodeURIComponent(j.id)}">журнал</a></li>`).join('')}</ol></details><div class="work-tokens sub" title="Без кэша — входные токены минус кэшированные. ${task?'Работы этой задачи girar (и другие попытки тех же событий доски)':'Сумма по всем работам с пакетами карточки'}; каждая попытка учтена один раз.">${task?'Токены задачи':'Токены'}: вход ${missing?'≥ ':''}${fmt(input)} · без кэша ${uncached.length<jobs.length?'≥ ':''}${fmt(fresh)} · выход ${missing?'≥ ':''}${fmt(output)}<span class="mute"> · работ: ${jobs.length}${missing?' · без полного расхода: '+missing:''}${shared?' · есть общие работы с другими пакетами':''}</span></div>${totalHtml}`
}
function cardUsageHtml(t){
 const names=[...new Set([...(t.history||[]),...(t.packages||[]).map(p=>String(p).split(' ')[0])])];
 return `<div data-usage-packages="${esc(JSON.stringify(names))}" data-usage-task="${esc(t.task||'')}">${workUsageHtml(names,t.task)}</div>`
}
function refreshCardUsage(){document.querySelectorAll('[data-usage-packages]').forEach(el=>{
 try{patch(el,workUsageHtml(JSON.parse(el.dataset.usagePackages),el.dataset.usageTask))}catch(e){}
})}
function workActivityHtml(a){
 if(a.waiting)return workUsageHtml(a.packages||[]);
 const live=WORKACT.live?.[a.id];
 if(!live)return workUsageHtml(a.packages||[]);
 const age=live.updated_at?Math.max(0,Math.floor((Date.now()-Date.parse(live.updated_at))/1000)):null;
 const states={running:'выполняется',completed:'готово',failed:'ошибка'};
 return `<div class="work-activity" data-activity="${esc(a.id)}"><div class="work-stage" role="status"><span class="work-pulse" aria-hidden="true"></span><b>${esc(live.stage)}</b>${age===null?'':`<span class="mute">(${age} с назад)</span>`}</div>
 ${live.last_action?`<div class="sub mute">Последнее: ${esc(live.last_action.label)} · ${states[live.last_action.status]||''}</div>`:''}
 <details data-dk="activity:${esc(a.id)}" data-job="${esc(a.id)}" ontoggle="workToggle(this)"${WORKOPEN.has(a.id)?' open':''}><summary>Действия · ${(live.actions||[]).length}</summary><ol class="work-timeline"><li class="work-cli"><b>Запуск CLI</b> · ${esc(a.started?new Date(a.started).toLocaleString('ru-RU'):'время неизвестно')}</li>${(live.actions||[]).map(e=>`<li class="${e.status==='failed'?'bad':''}"><span>${esc(e.label)}</span> <span class="mute">${states[e.status]||''}${e.exit_code===null?'':' · код '+e.exit_code}</span>${e.detail?'<pre class="work-action-detail">'+esc(e.detail)+'</pre>':''}</li>`).join('')}</ol>${live.truncated?'<div class="mute sub">Последние действия; полный журнал — по ссылке «Полные логи».</div>':''}</details></div>`+workUsageHtml(a.packages||[])
}
let AGENTS=[],TASK_EVENTS=[];
const MAIN_VIEW=document.body.dataset.view==='main';
const WORK_REQUESTS=new Map();
async function loadWorkData(path,apply,timeout){
 if(document.hidden)return;
 if(WORK_REQUESTS.has(path))return WORK_REQUESTS.get(path);
 const request=fetch(path,{signal:AbortSignal.timeout(timeout)})
  .then(async r=>{if(r.ok)await apply(await r.json())})
  .catch(()=>{})
  .finally(()=>WORK_REQUESTS.delete(path));
 WORK_REQUESTS.set(path,request);
 return request;
}
function loadWork(){
 if(!MAIN_VIEW)return;
 return Promise.all([
  loadWorkData('/api/work',data=>{WORK=data;renderWork()},10000),
  loadWorkData('/api/agents',data=>{AGENTS=data;renderWork()},10000)
 ]);
}
function loadWorkEvents(){
 if(!MAIN_VIEW)return;
 return loadWorkData('/api/events?status=pending&limit=500&compact=1',data=>{
  TASK_EVENTS=data.events||[];renderWork();
 },60000);
}
function loadWorkActivity(){
 if(!MAIN_VIEW&&document.body.dataset.view!=='review')return;
 return loadWorkData('/api/work-activity',async data=>{
  WORKACT=data;
  if(MAIN_VIEW)renderWork();
  refreshCardUsage();
  if(!MAIN_VIEW||document.body.classList.contains('noauth'))return;
  await Promise.all([...WORKOPEN].filter(id=>data.live?.[id]).slice(0,8).map(async id=>{
   try{const r=await fetch('/api/agent-activity?job='+encodeURIComponent(id),{credentials:'include',signal:AbortSignal.timeout(5000)});
   if(r.ok)data.live[id]=await r.json()}catch(e){}
  }));
  renderWork();
 },60000);
}

function repairOwner(e){const r=e.execution?.triage?.repair||{};
 if(r.owner==='coordinator'||r.status==='awaiting-coordinator')return 'coordinator';
 if((r.owner&&r.owner!=='user')||['intent','queued'].includes(e.execution?.triage?.status)||e.execution?.pending_work?.status)return 'internal';
 return ''}
function repairLabel(e){const x=e.execution||{},r=x.triage?.repair||{},p=x.pending_work||{};
 if(p.status==='running')return 'Внутренняя проверка выполняется';
 if(p.status==='queued')return 'Внутренняя проверка в очереди';
 if(repairOwner(e)==='coordinator')return 'Ждёт разбора основной сессией';
 if(repairOwner(e)==='internal')return r.status==='waiting-package'?'Ждёт завершения работы по пакету':'Ждёт внутреннего агента';
 return ''}
function renderWork(){const live=WORK.work||[],names=new Set(live.map(i=>i.package));
 const note=n=>PENDING.find(t=>pkgOf(t)===n);
 const waiting=PENDING.filter(t=>!names.has(pkgOf(t)));
 const active=AGENTS.filter(a=>!a.waiting),allQueued=AGENTS.filter(a=>a.waiting);
 const queued=allQueued.filter(a=>!a.prerequisite_task),dependent=allQueued.filter(a=>a.prerequisite_task);
 const registered=new Set(AGENTS.map(a=>a.id));
 const waitingForOperator=e=>e.execution?.triage?.status==='question'||DLIST.some(d=>!d.answer&&(
  d.source_event&&d.source_event===e.execution?.sha256||d.source_job&&d.source_job===e.execution?.job_id||d.id===e.execution?.triage?.decision_id));
 const allRequests=TASK_EVENTS.filter(e=>!registered.has(e.execution?.job_id)&&!registered.has(e.execution?.pending_work?.job_id));
 const decisions=allRequests.filter(waitingForOperator);
 const dependencies=allRequests.filter(e=>!waitingForOperator(e)&&e.execution?.prerequisite_task);
 const repairs=allRequests.filter(e=>!waitingForOperator(e)&&!e.execution?.prerequisite_task&&['blocked','failed','reserved','running'].includes(e.status)&&!e.execution?.pending_work?.status);
 const requests=allRequests.filter(e=>!decisions.includes(e)&&!dependencies.includes(e)&&!repairs.includes(e));
 const coordinatorRepairs=repairs.filter(e=>repairOwner(e)==='coordinator');
 const internalRepairs=repairs.filter(e=>repairOwner(e)==='internal');
 const unassignedRepairs=repairs.filter(e=>!repairOwner(e));
 const n=live.length+waiting.length+active.length;
 const inWork=(LASTS||{}).in_work||[];
 const mins=at=>Math.max(0,Math.round((Date.now()-Date.parse(at))/60000));
 const agentRows=agents=>agents.map(a=>`<tr><td><b>${esc((a.packages||[]).join(', ')||a.description)}</b>${(a.packages||[]).length&&a.description&&(a.packages||[]).join(', ')!==a.description?`<div class="mute sub">${esc(a.description)}</div>`:''}${a.agent_identity?`<div class="mute sub agent-identity">${esc(a.agent_identity)}</div>`:''}${a.task_preview&&a.task_preview!==a.description&&a.task_preview!==(a.packages||[]).join(', ')?`<div class="sub agent-task-preview">${esc(a.task_preview)}</div>`:''}${['codex-cli','runtime-preflight-script'].includes(a.executor)?`<div class="sub"><a href="/agent-logs?job=${encodeURIComponent(a.id)}">Полные логи</a></div>`:''}${a.decision?`<div class="sub" title="${esc('Вопрос: '+a.decision.title+'\nОтвет: '+a.decision.answer+(a.decision.text?'\n'+a.decision.text:''))}">по решению: <b>${esc(a.decision.answer.length>60?a.decision.answer.slice(0,58)+'…':a.decision.answer)}</b></div>`:''}${(a.ahead||[]).map(x=>`<div class="bad sub" title="Версия из кэша RDB против спека локального каталога">в Sisyphus уже ${esc(x.have)} (в каталоге ${esc(x.version)})</div>`).join('')}</td><td>${a.waiting?`<span class="st PENDING" title="Ожидает исполнителя; предел одновременной работы — ${a.limit} агентов (AGENT_CONCURRENCY)">В очереди</span>`:(a.stale?`<span class="st FAILED" title="Нет признаков жизни с ${esc((a.stale.since||'').slice(0,16).replace('T',' '))} UTC (история пакета, git каталога, docker-тест): сессия получила событие agent-stale и проверит агента">агент молчит ${mins(a.stale.since)} мин</span>`:`<span class="st BUILDING">${a.kind==='commit'?'commit':'агент'}</span>`)}</td><td class="mute">${esc(a.kind||'')}</td><td class="mute">${mins(a.waiting?a.queued:a.started)} мин</td><td class="mute sub">${esc(a.note||'')}${workActivityHtml(a)}</td><td>${a.waiting?`<button class="sm" onclick="agentBump(${esc(JSON.stringify(a.id))},this)" title="Поставить это задание первым в очереди агентов: его возьмут следующим">↑ приоритет</button>`:''}</td></tr>`).join('');
 const taskLabels={unprocessed:'Ожидает разбора',queued:'В очереди',blocked:'Требует доработки',failed:'Требует доработки',reserved:'Проверка исполнителя',running:'Выполняется'};
 const requestRows=(events,mode='')=>events.map(e=>{
  const x=e.execution||{},t=x.triage||{},d=DLIST.find(d=>d.id===t.decision_id||(d.source_event&&d.source_event===x.sha256)||(d.source_job&&d.source_job===x.job_id)),task=d?.task||e.task||x.prerequisite_task;
  const label=mode==='decision'?'Ждёт решения':mode==='dependency'?'Ждёт задачу #'+x.prerequisite_task:repairLabel(e)||taskLabels[e.status]||e.status;
  const reason=mode==='decision'?'':t.diagnosis?.reason||x.reason||'';
  const title=(x.packages||[]).join(', ')||e.summary||e.kind;
  const href=mode==='dependency'?'/review#card-'+Number(x.prerequisite_task):mode==='decision'?(task?'/review#card-'+Number(task):'/#dq-'+encodeURIComponent(t.decision_id||d?.id||'')):'/events#'+encodeURIComponent(e.status);
  return `<tr><td><b>${esc(title)}</b><div class="mute sub">${esc(e.kind)}${e.task?' · #'+esc(e.task):''}</div></td><td><span class="st PENDING">${esc(label)}</span></td><td class="sub">${esc(reason)}</td><td><a href="${esc(href)}">${mode==='dependency'?'Исходная задача #'+x.prerequisite_task:mode==='decision'?(task?'Вопрос в карточке #'+task:'Открыть вопрос'):'Событие '+Number(e.line)}</a></td></tr>`
 }).join('');
 const group=(key,title,count,body,empty='')=>count||empty?`<section data-task-group="${key}"><header><h1>${title} · ${count}</h1></header><div class="card work">${count?'<table>'+body+'</table>':'<p class="mute">'+empty+'</p>'}</div></section>`:'';

 const rows=live.map(i=>{const t=note(i.package);return `<tr><td><b>${esc(i.package)}</b>${t?`<div class="mute sub">${esc(t.waiting||'')}</div>`:''}${(i.ahead||[]).map(x=>`<div class="bad sub" title="Версия из кэша RDB">в ${esc(x.branch==='sisyphus'?'Sisyphus':x.branch)} уже ${esc(x.have)} (собираем ${esc(x.version)})</div>`).join('')}</td><td><span class="st BUILDING">${esc(i.stage)}</span>${i.rpm_stage?' <span class="mute">'+esc(i.rpm_stage)+'</span>':''}</td><td class="mute">${esc((i.slot||'').replace('hasher-',''))}</td><td class="mute">${i.minutes} мин</td><td class="mute sub">${esc(i.last||'')}${workUsageHtml([i.package])}</td><td><button class="sm" onclick="holdPkg('${esc(i.package)}')" title="Отложить пакет: в очереди станет held с вашей причиной">Отложить</button></td></tr>`}).join('');
 const cards=waiting.map(t=>`<div class="card">
  <div class="top"><span class="pkgs">${esc((t.packages||[]).join(', '))}</span>${t.level?`<span class="badge lv-${esc(t.level)}">${esc(LV[t.level]||t.level)}</span>`:''}<span class="spacer"></span><span class="st">${esc(t.waiting||'ждёт')}</span></div>
  ${workUsageHtml((t.history||[]).length?t.history:[pkgOf(t)])}
  ${commentHtml(t.comment,'w:'+pkgOf(t))}
  ${aheadHtml(t)}${pkgTableHtml(t,'w:'+pkgOf(t))}
  ${bugsHtml(t)}
  <div class="actions">${(t.history||[]).map(h=>`<a href="#" onclick="showHist('${esc(h)}');return false">история: ${esc(h)}</a>`).join(' · ')}<span class="spacer"></span><button onclick="holdPkg('${esc(pkgOf(t))}')" title="Отложить пакет: в очереди станет held с вашей причиной, агенты его не берут">Отложить</button>${(t.history||[]).length?`<button onclick="reworkPkg('${esc(t.history[0])}')" title="Отправить пакет на переделку: комментарий уйдёт агенту, он доработает и пересоберёт">Переделать</button>`:''}</div></div>`).join('');
 patch($('#work'),group('queue','Очередь заданий',queued.length+requests.length,agentRows(queued)+requestRows(requests),'Нет ожидающих заданий')
 +group('coordinator-repair','Ждут разбора основной сессией',coordinatorRepairs.length,requestRows(coordinatorRepairs))
 +group('internal-repair','Ждут внутреннего агента',internalRepairs.length,requestRows(internalRepairs))
 +group('repair','Требуют доработки',unassignedRepairs.length,requestRows(unassignedRepairs))
 +group('dependency','Ждут другую задачу',dependent.length+dependencies.length,requestRows(dependencies,'dependency')+requestRows(dependent.map(a=>({kind:a.description,status:'queued',execution:{prerequisite_task:a.prerequisite_task,packages:a.packages}})),'dependency'))
 +group('decision','Ждут решения',decisions.length,requestRows(decisions,'decision'))
 +group('in-work','Собираются в girar или на переделке',inWork.length,inWork.map(t=>`<tr><td><b>${esc((t.packages||[]).map(p=>String(p).split('=')[0].replace(/\.git$/,'')).join(', '))}</b></td><td><span class="st ${t.why==='переделка'?'PENDING':'BUILDING'}">${esc(t.why)}</span></td><td><a href="${TASKURL}${parseInt(t.task,10)}/" target="_blank">#${parseInt(t.task,10)}</a> <span class="mute sub"><a href="/review#card-${Number(t.task)}">карточка на проверке</a></span></td></tr>`).join(''))+(n?`<header><h1>В работе · ${n}</h1><span class="mute">${esc(WORK.at||'')}</span></header>`:'')+(live.length||active.length?`<div class="card work"><table>${agentRows(active)}${rows}</table></div>`:'')+(waiting.length?`<div class="cards">${cards}</div>`:''));}
$('#refresh').onclick=async e=>{const b=e.currentTarget;b.disabled=true;b.innerHTML='<span class="spin"></span>обновляю…';loadWorkEvents();loadWorkActivity();try{await Promise.all([load(true),loadQueue(),loadWork()]);toast('Обновлено',2500)}catch(x){toast('Ошибка обновления: '+x)}finally{b.disabled=false;b.textContent='Обновить'}};$('#rf').value=RF;if($('#tf')){$('#tf').value=TF;$('#tf').oninput=e=>{TF=e.target.value;try{localStorage.setItem('rbTasksFilter',TF)}catch(x){}clearTimeout(window._tft);window._tft=setTimeout(()=>{TPLAIN=true;load()},300)}}$('#rf').oninput=e=>{RF=e.target.value;try{localStorage.setItem('rbReviewFilter',RF)}catch(x){}renderReview(true)};$('#df').value=DF;$('#df').oninput=e=>{DF=e.target.value;try{localStorage.setItem('rbDecisionFilter',DF)}catch(x){}renderDecisions(DLIST,true)};load();loadQueue();loadWork();loadWorkEvents();loadWorkActivity();loadMyBugs();setInterval(loadMyBugs,300000);$('#bf').value=BF;$('#bf').oninput=e=>{BF=e.target.value;try{localStorage.setItem('rbBugFilter',BF)}catch(x){}renderMyBugs()};setInterval(loadWork,3000);setInterval(loadWorkEvents,10000);setInterval(loadWorkActivity,MAIN_VIEW?3000:30000);setInterval(loadQueue,30000);setInterval(load,30000);
</script></body></html>'''


BRANCH_PAGE = PAGE[:PAGE.index('</style>')].replace('<title>Задачи на проверку</title>', '<title>Бранчи</title>') + r"""
.bw td{vertical-align:top;font-size:14px}.bw td{overflow-wrap:anywhere}.bw .ver{overflow-wrap:anywhere;min-width:6em}.bw tr.sec td:first-child{border-left:4px solid var(--bad)}
.bw .secb{background:var(--l3);color:var(--l3i)}.bw li.sec{color:var(--bad)}.bw ul{margin:4px 0 0;padding-left:18px}.bw details summary{cursor:pointer}
.bw .ok{color:var(--ok)}.bw .behind{color:var(--warn)}.bw .grp{font-size:12px}.bw .bt{margin-top:4px}
dialog#ask{width:min(760px,96vw)}.chk-ok{color:var(--ok)}.chk-bad{color:var(--bad)}.chk-warn{color:var(--warn)}
.chk ul{margin:4px 0 8px;padding-left:20px}.chk li{margin:2px 0}.chk .mute{font-size:13px}
body[data-bview=tasks] .pk-only,body:not([data-bview=tasks]) .bt-only{display:none}
</style></head><body><main>
@@NAV /branches Перечитать данные страницы (задачи, очередь, баги) без перезагрузки@@
<header class="pk-only"><h1>Бранчи: отслеживаемые пакеты<span id="n"></span></h1><span class="spacer"></span><label><input type="checkbox" id="fb" checked> только отстающие</label>
<label><input type="checkbox" id="fs"> только security</label></header>
<p class="mute pk-only">Ушедшие в Сизиф пакеты (карточки «Отправлены на коммит») и добавленные вручную. Отправка: gita new ВЕТКА; gita add build ИМЯ.git=ТЕГ (вся группа по порядку); gita deps на задачу Sisyphus, если она ещё не в репозитории; gita commit -m причина.</p>
<div id="batches" class="pk-only"></div><div id="sent" class="bt-only"></div>
<div class="pk-only" style="margin:0 0 12px"><input id="addname" placeholder="пакет"> <button onclick="watch($('#addname').value,'add')" title="Добавить пакет в список отслеживаемых для стабильных веток">Отслеживать</button></div>
<table class="bw pk-only"><thead><tr id="bwhead"><th>Пакет</th><th>Наша</th><th>Sisyphus</th></tr></thead><tbody id="rows"><tr><td colspan="7" class="mute"><span class="spin"></span> сбор данных (пакеты, спеки, задачи)…</td></tr></tbody></table>
</main><dialog id="ask"><form method="dialog"><div class="q chk" style="white-space:pre-wrap;margin:0 0 10px"></div><textarea class="a" style="width:100%;min-height:60px"></textarea><div class="actions" style="margin-top:12px"></div></form></dialog>
<div id="toast"></div>
<script>
const $=s=>document.querySelector(s), esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));const escUrl=u=>esc(/^\s*(https?:\/\/|\/(?!\/)|#)/i.test(String(u??''))?u:'#');
const TASKURL='https://packages.altlinux.org/ru/tasks/', PKGURL='https://packages.altlinux.org/ru/sisyphus/srpms/';
function toast(t,ms=8000){const e=$('#toast');e.textContent=t;e.style.display='block';clearTimeout(e._t);e._t=setTimeout(()=>e.style.display='none',ms)}
// in-page dialogs: window.confirm/prompt are suppressed by the browser when the tab is not active
// opts.html: markup instead of text; opts.buttons: [[value,label,class]] -> resolves {value,text} or null (cancel)
function ask(text,input,def,info,opts){opts=opts||{};return new Promise(res=>{const d=document.getElementById('ask'),a=d.querySelector('.a'),q=d.querySelector('.q');
 if(opts.html)q.innerHTML=opts.html;else q.textContent=text;a.style.display=input?'':'none';a.value=def||'';
 const btns=(opts.buttons||[['cancel','Отмена',''],['ok','OK','primary']]).filter(b=>!(info&&b[0]==='cancel'));
 d.querySelector('.actions').innerHTML='<span class="spacer"></span>'+btns.map(([v,l,c])=>`<button value="${esc(v)}" class="${esc(c||'')}">${esc(l)}</button>`).join('');d.returnValue='';
 d.onclose=()=>{const v=d.returnValue;res(opts.buttons?(v&&v!=='cancel'?{value:v,text:a.value}:null):v==='ok'?(input?a.value:true):(input?null:false))};d.showModal();if(input){a.style.height='auto';a.style.height=Math.min(Math.max(a.scrollHeight+4,60),innerHeight*0.6)+'px';a.focus()}})}
const askConfirm=t=>ask(t,false), askPrompt=(t,v)=>ask(t,true,v), showInfo=t=>ask(t,false,'',true);
// Ctrl+Enter (Cmd+Enter) sends a form: the primary button of the dialog, or the answer of a decision card
document.addEventListener('keydown',e=>{if(e.key!=='Enter'||!(e.ctrlKey||e.metaKey)||document.body.classList.contains('noauth'))return;
 const d=e.target.closest&&e.target.closest('dialog');const b=d?d.querySelector('button.primary'):e.target.closest&&e.target.closest('.decision')?.querySelector('.dsend');
 if(b){e.preventDefault();b.click()}});
// the stop button: cancel for a running or queued task, remove otherwise
const stopBtn=(allowed,state,label)=>(allowed.cancel||[]).includes(state)?['cancel','cancel',' danger']:['rm',label,' danger'];
const ACT_TIPS={cancel:'gita cancel: остановить сборку запущенной задачи',run:'gita run: проверочная сборка (test-only) — в репозиторий НЕ попадёт; отправить — commit',crun:'gita commit: повторить отправку в репозиторий (не test-only) — после approve или сбоя',gcommit:'gita commit: отправить задачу на сборку в репозиторий (для веток нужна причина -m)',rm:'gita rm: удалить задачу (с подтверждением)'};let DATA={rows:[],branches:[]};
try{$('#fb').checked=localStorage.getItem('bwBehind')!=='0';$('#fs').checked=localStorage.getItem('bwSec')==='1'}catch(e){}
$('#fb').onchange=$('#fs').onchange=()=>{try{localStorage.setItem('bwBehind',$('#fb').checked?'1':'0');localStorage.setItem('bwSec',$('#fs').checked?'1':'0')}catch(e){};render()};
function cell(r,b){const i=r.branches[b]||{};const miss=i.missing||[];
 const tasks=(i.tasks||[]).map(t=>`${taskA(t.task)} <span class="st ${esc(t.state)}">${esc(t.state)}</span>`).join('<br>');
 const list=miss.length?`<details><summary class="${i.security?'bad':'behind'}">${miss.length} записей changelog${i.security?' · security':''}</summary><ul>${miss.map(m=>`<li class="${m.security?'sec':''}"><b>${esc(m.evr)}</b>${m.lines.map(l=>'<br>'+esc(l)).join('')}</li>`).join('')}</ul></details>`:'<span class="ok">актуально</span>';
 const grp=r.group?r.group.order.filter(n=>DATA.rows.some(x=>x.name===n)):[r.name];
 const can=miss.length&&!(i.tasks||[]).some(t=>!['DONE','FAILED'].includes(t.state));
 return `<div class="ver">${i.version?esc(i.version):'<span class="mute">нет в ветке</span>'}</div>${list}${tasks?'<div class="bt">'+tasks+'</div>':''}
  ${can?`<div class="bt"><button class="sm" onclick="send('${b}',${esc(JSON.stringify(grp))},this)" title="Отправить в ветку: проверка зависимостей, затем gita new + build по тегам + gita commit с причиной">→ ${b}${grp.length>1?' (группа '+grp.length+')':''}</button></div>`:''}`}
function renderSent(){const s=DATA.sent||[];if(!s.length){$('#sent').innerHTML=document.body.dataset.bview==='tasks'?'<h2>Задачи в ветках</h2><p class="mute">Открытых задач в ветках нет.</p>':'';return}
 const GIR='https://git.altlinux.org/tasks/';
 $('#sent').innerHTML=`<h2 style="margin:8px 0">Задачи в ветках · ${s.length}${s.some(x=>x.state==='FAILED')?' · <span class="bad">упало: '+s.filter(x=>x.state==='FAILED').length+'</span>':''}</h2><table class="bw"><thead><tr><th>Задача</th><th>Ветка</th><th>Пакеты</th><th>Состояние</th><th>Причина</th><th></th></tr></thead><tbody>`+
  s.map(x=>`<tr class="${x.state==='FAILED'?'sec':''}"><td>${taskA(x.task)}<br><a class="mute" href="${GIR}${x.task}/logs/" target="_blank">логи</a></td><td>${esc(x.branch)}</td><td>${linksHtml(x)}</td><td><span class="st ${esc(x.state)}">${esc(x.state)}</span>${x.try?' · try '+esc(x.try):''}</td><td class="mute">${esc(x.message||'')}<br>${esc((x.at||'').replace('T',' ').slice(0,16))}</td>
  <td class="acts">${[['gcommit','Commit',''],stopBtn(DATA.allowed||{},x.state,'Remove')].map(([k,label,cls])=>{const ok=((DATA.allowed||{})[k==='gcommit'?'commit':k]||[]).includes(x.state);return `<button class="sm${cls}" title="${ok?ACT_TIPS[k]:'недоступно в состоянии '+esc(x.state)}" ${ok?'':'disabled'} onclick="branchAct('${k}',${x.task},'${esc(x.branch)}',this)">${label}</button>`}).join('')}</td></tr>`).join('')+'</tbody></table>'}
// which Sisyphus build each branch copy came from; a newer Sisyphus-side release (fix) makes it stale
function linksHtml(x){const l=x.links;if(!l)return esc((x.packages||[]).join(', '));
 const rows=l.packages.map(p=>`${esc(p.name)} <span class="mute">${esc(p.evr||'?')}${p.source?` ← ${taskA(p.source)}`:''}</span>${p.newer?` <span class="behind" title="В Сизифе (или в нашей задаче на Сизиф) уже новее: копию в ветке надо обновить">→ ${esc(p.newer.evr)}${p.newer.retagged?' <span title="тот же релиз, но тег пересоздан (gamend + rpmbs -t -f): в ветке старый коммит">(тег пересоздан)</span>':''} ${p.newer.task==='sisyphus'?'в Сизифе':`<a href="/review#card-${p.newer.task}">#${p.newer.task}</a>`}</span>`:''}`).join('<br>');
 return rows+(l.stale.length?`<div class="bt"><button class="sm primary" onclick="branchResync(${x.task},this)" title="gita add ${x.task} с новым тегом, gita deps на задачу Сизифа, gita run; коммит — как обычно">Обновить из Сизифа (${l.stale.length})</button></div>`:'')}
async function branchResync(task,btn){if(!await askConfirm('Обновить устаревшие пакеты задачи #'+task+' до релиза из Сизифа (gita add + deps + run)?'))return;
 btn.disabled=true;btn.innerHTML='<span class="spin"></span>обновляю…';const r=await fetch('/api/branch-resync',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({task})});const j=await r.json();
 toast(r.ok?'Обновлено: #'+task:'Ошибка: '+(j.output||j.error||r.status),8000);btn.disabled=false;btn.textContent='Обновить из Сизифа';load(true)}
async function branchAct(kind,task,branch,btn){let message='';
 if(kind==='rm'){if(!await askConfirm('gita rm '+task+'? Задача будет удалена.'))return}
 else if(kind==='cancel'){if(!await askConfirm('gita cancel '+task+'? Сборка задачи будет остановлена.'))return}
 else{message=await askPrompt('gita commit '+task+' ('+branch+')\nПричина (-m, обязательна для '+branch+'):','');if(message===null)return;if(!message.trim()){toast('Для '+branch+' нужна причина');return}}
 btn.disabled=true;const r=await fetch('/api/'+kind,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({task,message})});const j=await r.json();
 toast((r.ok?'gita '+({rm:'rm',cancel:'cancel'}[kind]||'commit')+' '+task+'\n':'Ошибка: ')+(j.error||j.output||'').slice(-500),10000);load(true)}
// multi-package Sisyphus tasks (with the tasks they waited for): copy to a branch as one task, deletions included
function renderBatches(){const s=DATA.batches||[];if(!s.length){$('#batches').innerHTML='';return}
 $('#batches').innerHTML=`<h2 style="margin:8px 0">Пачки · ${s.length}</h2><table class="bw"><thead><tr><th>Задача Сизифа</th><th>Состав</th>${DATA.branches.map(b=>'<th>'+esc(b)+'</th>').join('')}</tr></thead><tbody>`+
  s.map((x,i)=>`<tr><td>${x.tasks.map(t=>`<a href="/review#card-${t}" title="карточка задачи">#${t}</a>`).join(' + ')}<div class="grp mute">${esc(x.comment)}</div></td>
  <td><details><summary>${x.packages.length} пакетов${x.deletes.length?' · удаление '+x.deletes.length:''}</summary><div class="mute">${x.packages.map(esc).join('<br>')}${x.deletes.length?'<br><b>удалить:</b><br>'+x.deletes.map(esc).join('<br>'):''}</div></details></td>
  ${DATA.branches.map(b=>{const t=x.branches[b]||[];const open=t.some(y=>!['DONE','FAILED'].includes(y.state));
   return `<td>${t.map(y=>`${taskA(y.task)} <span class="st ${esc(y.state)}">${esc(y.state)}</span>`).join('<br>')}
   ${open?'':`<div class="bt"><button class="sm" onclick="send('${b}',DATA.batches[${i}].packages,this,DATA.batches[${i}].deletes)" title="Одной задачей ветки: проверка зависимостей, gita new + build по тегам в порядке задачи Сизифа + удаления + gita commit с причиной">→ ${b} пачкой</button></div>`}</td>`}).join('')}</tr>`).join('')+'</tbody></table>'}
function render(){renderSent();renderBatches();const B=DATA.branches;$('#bwhead').innerHTML='<th>Пакет</th><th>Наша</th><th>Sisyphus</th>'+B.map(b=>'<th>'+esc(b)+'</th>').join('');
 const rows=DATA.rows.filter(r=>(!$('#fb').checked||B.some(b=>(r.branches[b]||{}).missing?.length))&&(!$('#fs').checked||r.security));
 $('#n').textContent=' · '+rows.length+' из '+DATA.rows.length;
 $('#rows').innerHTML=rows.length?rows.map(r=>`<tr class="${r.security?'sec':''}"><td><a href="${PKGURL}${esc(r.name)}/" target="_blank"><b>${esc(r.name)}</b></a>${r.security?' <span class="badge secb">security</span>':''}
  ${r.group?`<div class="grp mute">группа ${esc(r.group.name)}: ${esc(r.group.order.join(' → '))}</div>`:''}
  ${r.sisyphus_task?`<div class="grp">${taskA(r.sisyphus_task)} в Sisyphus</div>`:''}
  <div class="grp"><a href="#" onclick="watch('${esc(r.name)}','exclude');return false">не отслеживать</a></div></td>
  <td class="ver">${esc(r.ours)}</td><td class="ver">${esc(r.sisyphus||'—')}</td>${B.map(b=>`<td>${cell(r,b)}</td>`).join('')}</tr>`).join('')
  :`<tr><td colspan="${3+B.length}" class="mute">Нет пакетов по фильтру.</td></tr>`}
function stagesHtml(st){return (st||[]).map(x=>`<div>${x.took==null?'<span class="spin"></span>':'✓'} ${esc(x.text)} <span class="mute">${x.took==null?x.running+' с…':x.took+' с'}</span></div>`).join('')}
async function load(force){const r=await fetch('/api/branches'+(force?'?force=1':''));DATA=await r.json();
 $('#upd').textContent=(DATA.busy?'обновляется: '+(((DATA.stages||[]).slice(-1)[0]||{}).text||'')+'… ':'')+(DATA.updated?'данные '+DATA.updated:'')+(DATA.error?' · ошибка: '+DATA.error:'');
 if(DATA.busy){setTimeout(()=>load(),1500);if(!(DATA.rows||[]).length){$('#rows').innerHTML=`<tr><td colspan="7" class="mute"><b>Сбор данных</b>${stagesHtml(DATA.stages)}</td></tr>`;return}}
 render()}
function depItem(where,i,branch){const s=i.sisyphus||{};
 return `<li><b>${esc(i.dep)}</b> <span class="mute">(${where==='build'?'сборка':'установка'})</span> — ${i.need?'нужно '+esc(i.need)+', ':''}в ${esc(branch)} ${i.have?esc(i.have):'нет'}`+
  (s.package?`; Sisyphus: ${esc(s.package)} ${esc(s.version)} из <b>${esc(s.source||'?')}</b>${s.ok?'':' <span class="chk-bad">(не подходит)</span>'}`:'; в Sisyphus тоже нет')+
  (i.via&&i.via.length?`<div class="mute">${i.via.map(esc).join('<br>')}</div>`:'')+'</li>'}
// dependency pre-check (POST /api/branch-check) before the send dialog; unmet deps -> send anyway or add `copy` subtasks
async function send(branch,names,btn,deletes){deletes=deletes||[];const label=btn.innerHTML;btn.disabled=true;btn.innerHTML='<span class="spin"></span>проверка зависимостей…';
 let chk=null,err='';try{const r=await fetch('/api/branch-check',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({branch,packages:names})});const j=await r.json();if(r.ok)chk=j;else err=j.error||('HTTP '+r.status)}catch(e){err=String(e)}
 btn.disabled=false;btn.innerHTML=label;
 let html=`<div class="mute">gita new ${esc(branch)}; gita add build ${esc(names.join(' '))}${deletes.length?'; gita add del '+esc(deletes.join(' ')):''}; gita commit -m …</div>`,buttons;
 const notes=chk?Object.entries(chk.packages).flatMap(([n,p])=>(p.notes||[]).map(x=>esc(n)+': '+esc(x))):[];
 if(!chk){html+=`<p class="chk-warn"><b>Проверка зависимостей не удалась:</b> ${esc(err)}</p>`;buttons=[['cancel','Отмена',''],['send','Отправить без проверки','danger']]}
 else if(chk.ok){html+=`<p class="chk-ok"><b>зависимости в ${esc(branch.toUpperCase())}: всё есть</b></p>`;buttons=[['cancel','Отмена',''],['send','Отправить','primary']]}
 else{html+=`<p class="chk-bad"><b>В ${esc(branch)} не хватает зависимостей — задача упадёт при сборке/установке:</b></p>`+
  Object.entries(chk.packages).filter(([n,p])=>p.build.length||p.runtime.length).map(([n,p])=>`<div class="chk-bad"><b>${esc(n)} ${esc(p.evr||'')}</b><ul>${p.build.map(i=>depItem('build',i,branch)).join('')}${p.runtime.map(i=>depItem('runtime',i,branch)).join('')}</ul></div>`).join('')+
  (chk.copies&&chk.copies.length?`<p>Можно добавить в ту же задачу перед пакетами: <b>${chk.copies.map(c=>'copy '+esc(c)).join(', ')}</b> (текущие версии Sisyphus подходят).</p>`:'<p class="chk-bad">Не для всех зависимостей в Sisyphus есть подходящая версия — copy не поможет.</p>');
  buttons=[['cancel','Отмена',''],['send','Отправить всё равно','danger']].concat(chk.copies&&chk.copies.length?[['copy','Добавить недостающие (copy из Sisyphus)','primary']]:[])}
 if(notes.length)html+=`<div class="mute">${notes.join('<br>')}</div>`;
 const foreign=chk?Object.entries(chk.packages).flatMap(([n,p])=>(p.foreign||[]).map(x=>esc(x))):[];
 if(foreign.length)html+=`<p class="chk-warn"><b>В ${esc(branch)} уже есть чужие открытые задачи с этими пакетами</b> — отправка всё равно создаст вторую:<br>${foreign.join('<br>')}</p>`;
 html+=`<p>Причина (обязательна для ${esc(branch)}):</p>`;
 const ans=await ask('',true,'',false,{html,buttons});if(!ans)return;const reason=ans.text;if(!reason.trim()){toast('Нужна причина');return}
 const copies=ans.value==='copy'?chk.copies:[];
 btn.disabled=true;btn.textContent='…';const r=await fetch('/api/branch-send',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({branch,packages:names,copies,deletes,message:reason,foreign_ok:true})});const j=await r.json();
 toast(r.ok?'Задача #'+j.task+' в '+branch+'\n'+(j.output||'').slice(-500):'Ошибка: '+(j.error||'')+(j.task?' (задача #'+j.task+')':'')+'\n'+(j.output||'').slice(-500),15000);load(true)}
async function watch(name,action){if(!name)return;const r=await fetch('/api/branch-watch',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({package:name,action})});
 toast(r.ok?(action==='add'?'Отслеживается: ':'Не отслеживается: ')+name:'Ошибка');load(true)}
let WHO='',AUTH={};function authHelp(){const p=AUTH.principal||'ИМЯ@REALM',d=AUTH.domain||location.hostname;showInfo('Действия доступны только после входа через Kerberos.\n\n1. Проверьте билет: klist\n2. Если билета нет: kinit '+p+'\n3. Firefox: about:config -> network.negotiate-auth.trusted-uris = '+d+'\n4. Откройте страницу по полному имени: http://'+(AUTH.fqdn||location.hostname)+':'+location.port+'/ и обновите её')}
async function checkAuth(){const a=document.getElementById('auth');let j={};try{const r=await fetch('/api/whoami',{credentials:'include'});j=await r.json()}catch(e){}
 WHO=j.user||'';AUTH=j.help||{};const ok=!j.kerberos||(j.authenticated&&j.allowed);document.body.classList.toggle('noauth',!ok);
 document.querySelectorAll('.decision textarea,#rwtext,#addname').forEach(x=>x.disabled=!ok);
 a.innerHTML=!j.kerberos?'':j.authenticated?`<span class="auth-user ${j.allowed?'auth-allowed':'auth-denied'}" title="${j.allowed?'Kerberos: действия разрешены':'Kerberos: этому пользователю действия запрещены'}">${esc(j.user)}</span>`
  :'<span class="auth-help" onclick="authHelp()" title="Нажмите, чтобы узнать, как войти через Kerberos">Не вошли</span>'}
checkAuth();$('#refresh').onclick=async e=>{const b=e.currentTarget;b.disabled=true;b.innerHTML='<span class="spin"></span>обновляю…';try{await load(true);toast('Обновлено',2500)}catch(x){toast('Ошибка обновления: '+x)}finally{b.disabled=false;b.textContent='Обновить'}};load();setInterval(()=>load(),60000);
</script></body></html>"""


def js_blocks(page, starts):
    """Top-level JS statements of a page script (a line at column 0 plus its indented continuation lines)."""
    script = page[page.index('<script>') + 8:page.rindex('</script>')].split('\n')
    out = []
    for i, line in enumerate(script):
        if any(line.startswith(start) for start in starts):
            block = [line]
            for more in script[i + 1:]:
                if more.startswith(' ') or not more.strip():
                    block.append(more)
                else:
                    break
            out.append('\n'.join(block).rstrip())
    return '\n'.join(out)


MENTEE_PAGE = PAGE[:PAGE.index('</style>')].replace('<title>Задачи на проверку</title>', '<title>Подопечные</title>') + r"""
.mt .subs{margin:4px 0 8px;padding-left:18px;font-size:14px}.mt .ap{color:var(--ok)}.mt .dap{color:var(--bad)}.mt .me{font-weight:700}
.mt .rv{font-size:13px;margin:0 0 10px;padding:8px 10px;border-radius:8px;background:var(--bg);border-left:4px solid var(--line)}.mt .rv.ok{border-left-color:var(--ok)}.mt .rv.bad{border-left-color:var(--bad)}.mt .rv .rvs{white-space:pre-wrap;color:var(--ink);margin-top:4px}.mt .rv.ok{color:var(--ok)}.mt .rv.bad{color:var(--bad)}
#mentees span.m{display:inline-block;margin:0 8px 6px 0;padding:2px 8px;border:1px solid var(--line);border-radius:12px;cursor:pointer;background:var(--btn)}
#mentees span.m:hover{background:var(--btnh)}#mentees span.m.on{border-color:var(--accent);color:var(--accent);font-weight:600}#mentees span.m a{color:var(--mute);text-decoration:none;margin-left:2px}
dialog#ask{width:min(760px,96vw)}body.noauth .mt button.fix,body.noauth #mentees a.fix,body.noauth #addname+button{opacity:.45;pointer-events:none}
</style></head><body><main>
@@NAV /mentees Перечитать данные страницы (задачи, очередь, баги) без перезагрузки@@
<header><h1>Задачи подопечных<span id="n"></span></h1></header>
<div id="mentees" style="margin:0 0 12px"></div>
<div style="margin:0 0 16px"><input id="addname" placeholder="ник подопечного"> <button onclick="mentee($('#addname').value,'add')" title="Добавить ник в подопечные: его задачи (кроме DONE) появятся на этой странице">Добавить</button></div>
<div class="mute" id="errors"></div>
<div class="cards mt" id="tasks"><div class="card mute"><span class="spin"></span> загрузка задач из girar…</div></div>
<details id="updbox" style="margin-top:16px"><summary id="updh" style="cursor:pointer;font-weight:600" title="Пакеты UPDATE_ALSO_FOR с новой версией в апстриме: автоматически не обновляются, только по кнопке «Обновить» (дальше обычная процедура: агент, сборка, тесты, задача на проверку)">Обновления пакетов подопечных</summary>
<table class="mt" style="margin-top:8px"><thead><tr><th>Пакет</th><th>За кого</th><th>Версия</th><th>Состояние</th><th></th></tr></thead><tbody id="updates"></tbody></table></details>
</main>
<dialog id="hist"><h3 style="margin:0 0 8px" id="htitle"></h3><div id="htext" class="hmd"></div><div id="hdiff"></div><div class="actions"><span class="spacer"></span><button onclick="hist.close()" title="Закрыть окно">Закрыть</button></div></dialog>
<dialog id="ask"><form method="dialog"><div class="q" style="white-space:pre-wrap;margin:0 0 10px"></div><textarea class="a" style="width:100%;min-height:60px"></textarea><div class="actions" style="margin-top:12px"></div></form></dialog>
<div id="toast"></div>
<script>
""" + js_blocks(BRANCH_PAGE, ('const $=', 'const TASKURL', 'function toast', 'function ask(', 'const askConfirm', 'document.addEventListener')) + """
const GIRAR='https://git.altlinux.org/tasks/';
""" + js_blocks(PAGE, ('function ftbfsHtml', 'function handledHtml', 'function securityMissingHtml', 'function branchBugMissingHtml', 'function branchBugsHtml', 'function bugsHtml', 'function bugsList', 'function pkgA', 'function rdepsHtml', 'const D2H', 'function loadD2H', 'async function showDiff')) + r"""
let DATA={tasks:[],mentees:[]},MF='';try{MF=localStorage.getItem('rbMenteeFilter')||''}catch(e){}
function setMF(n){MF=MF===n?'':n;try{localStorage.setItem('rbMenteeFilter',MF)}catch(e){}render()}
function subHtml(x,me){const who=(l,c)=>l.map(n=>`<span class="${c}${n===me?' me':''}">${esc(n)}</span>`).join(', ');
 return `<li>${x.id}: <a href="https://packages.altlinux.org/ru/sisyphus/srpms/${encodeURIComponent(x.package)}/" target="_blank">${esc(x.package)}</a> ${esc(x.tag)} <span class="mute">${esc(x.type||'')}</span>${x.approved.length?' · одобрили: '+who(x.approved,'ap'):''}${x.disapproved.length?' · против: '+who(x.disapproved,'dap'):''}</li>`}
const T16=x=>esc((x||'').slice(0,16).replace('T',' '));
function prevHtml(r){const p=r.previous;return p?` <span class="mute">· прошлое ревью: try ${esc(p.try)}, ${esc(p.verdict||'')}${p.sent?', отправлено '+T16(p.sent.at):''}</span>`:''}
function reviewHtml(r){if(!r)return '';
 if(r.status==='requested')return `<div class="rv mute">${r.auto?'Проверка запрошена автоматически':'Проверка запрошена'} ${T16(r.at)} (try ${esc(r.try)})${r.reason?' — '+esc(r.reason):''}; ждёт агента…${prevHtml(r)}</div>`;
 if(r.status==='working')return `<div class="rv mute"><span class="spin"></span> Агент проверяет try ${esc(r.try)} с ${T16(r.started)}${r.auto?' (автоматически: '+esc(r.reason||'')+')':''}${prevHtml(r)}</div>`;
 const ok=/ГОТОВ|READY/i.test(r.verdict||'');return `<div class="rv ${ok?'ok':'bad'}"><b>Ревью (try ${esc(r.try)}, ${esc((r.at||'').slice(0,16).replace('T',' '))}): ${esc(r.verdict||'')}</b><div class="rvs">${esc(r.summary||'')}</div>${r.message?`<details open><summary>Замечания для сопровождающего</summary><div class="rvs" style="white-space:pre-wrap">${esc(r.message)}</div></details>`:''}${r.sent?`<div class="mute">Отправлено сопровождающему ${esc((r.sent.at||'').slice(0,16).replace('T',' '))} (черновик письма)</div>`:''}${r.auto?`<div class="mute">Проверено автоматически: ${esc(r.reason||'')}</div>`:''}${r.previous?`<div>${prevHtml(r)}</div>`:''}</div>`}
function sinceHtml(c,t){if(!c||!t.review||t.review.status!=='done')return '';const parts=[];if(String(c.try_from)!==String(c.try_to))parts.push(`try ${esc(c.try_from)} → ${esc(c.try_to)}`);
 if(c.changed.length)parts.push('новые теги: '+c.changed.map(esc).join(', '));if(c.removed.length)parts.push('убраны подзадачи: '+c.removed.map(esc).join(', '));
 return `<div class="rv bad" title="Задача перезапущена или перезалита после ревью: замечания ниже относятся к прошлой попытке; «Проверить» — ревью текущей">Перезалито после ревью: ${parts.join(' · ')}${c.tags_known?'':' <span class="mute">(теги в старом ревью не записаны — сравнивается только try)</span>'}<div class="mute">${['TESTED','EPERM','FAILED'].includes(t.state)?'Повторная проверка запустится сама в течение 10 минут':'Ждём окончания сборки ('+esc(t.state)+'), потом проверка запустится сама'}</div></div>`}
function taskCard(t){const me=DATA.me;const mine=t.subtasks.filter(x=>x.package||x.dir||x.tag).every(x=>x.approved.includes(me));
 return `<div class="card"><div class="top"><a href="${TASKURL}${t.task}/" target="_blank"><b>#${t.task}</b></a> <b>${esc(t.owner)}</b> · ${esc(t.repo)}${t.test_only?' · test-only':''} <span class="mute" title="последнее изменение задачи / время последней сборки">· ${esc(t.updated)}${t.build_time&&t.build_time!==t.updated?' · сборка '+esc(t.build_time):''}</span><span class="spacer"></span><span class="st ${esc(t.state)}">${esc(t.state)} · try ${esc(t.try)}</span></div>
  ${t.message?'<div class="comment">'+esc(t.message)+'</div>':''}<ul class="subs">${t.subtasks.map(x=>subHtml(x,me)).join('')}</ul>
  ${sinceHtml(t.since_review,t)}${reviewHtml(t.review)}${rdepsHtml(t)}${bugsHtml(t,false)}
  <div class="actions">${t.subtasks.map(x=>`<a href="${GIRAR}${t.task}/build/${x.id}/x86_64/log" target="_blank">лог ${x.id}</a>`).join(' · ')}<span class="spacer"></span>
  <button onclick="showDiff(${t.task})" title="Коммиты релиза после предыдущего тега и диффы спека, .gear и патчей (обновление исходников только перечислено)">Diff коммита</button>${t.review&&t.review.status==='done'?`<button onclick="sendReview(${t.task},this)" ${t.review.message?'':'disabled'} title="${t.review.message?'Показать и отправить сопровождающему (владельцу задачи) текст ревью с конкретными замечаниями: письмо в черновики от lav@altlinux.ru':'В ревью нет текста для сопровождающего: запустите «Проверить» ещё раз'}">Отправить ревью сопровождающему</button>`:''}<button class="fix" onclick="review(${t.task},this)" title="Запустить ревьювера (агент review): вердикт, найденные проблемы и предложенный текст одобрения появятся на карточке">Проверить</button>${mine?'<span class="badge">одобрено мной</span>':`<button class="primary fix" onclick="approve(${t.task},this)" title="gita approve на все подзадачи, ещё не одобренные вами; спросит текст -m (что проверено)">Approve</button>`}</div></div>`}
function render(){if(MF&&!DATA.mentees.includes(MF))MF='';const shown=MF?DATA.tasks.filter(t=>t.owner===MF):DATA.tasks;
 $('#n').textContent=' · '+shown.length+(MF?' из '+DATA.tasks.length:'');$('#upd').textContent=DATA.updated?'обновлено '+DATA.updated:'';
 const cnt=n=>DATA.tasks.filter(t=>t.owner===n).length;
 $('#mentees').innerHTML=DATA.mentees.length?`<span class="m${MF?'':' on'}" onclick="setMF('')">все · ${DATA.tasks.length}</span>`+DATA.mentees.map(n=>`<span class="m${MF===n?' on':''}" onclick="setMF('${esc(n)}')" title="показать только задачи ${esc(n)}">${esc(n)} · ${cnt(n)} <a href="#" class="fix" title="удалить из подопечных" onclick="event.preventDefault();event.stopPropagation();mentee('${esc(n)}','remove')">×</a></span>`).join(''):'<span class="mute">подопечных нет — добавьте ник</span>';
 $('#errors').textContent=(DATA.errors||[]).join('; ');
 $('#tasks').innerHTML=shown.length?shown.map(taskCard).join(''):'<div class="card mute">открытых задач нет</div>';
 const ups=(DATA.updates||[]).filter(u=>!MF||u.for===MF);$('#updh').textContent='Обновления пакетов подопечных · '+ups.length;
 $('#updates').innerHTML=ups.length?ups.map(u=>`<tr><td><a href="https://packages.altlinux.org/ru/sisyphus/srpms/${encodeURIComponent(u.name)}/" target="_blank"><b>${esc(u.name)}</b></a></td><td>${esc(u.for)}</td><td>${esc(u.current||'')} → ${esc(u.target||'')}</td><td><span class="badge">${esc(u.status)}</span>${u.task?' <a href="'+TASKURL+esc(u.task)+'/" target="_blank">#'+esc(u.task)+'</a>':''}${u.requested?'<div class="mute">обновление запрошено</div>':''}</td><td>${u.requested||u.status!=='held'?'':`<button class="sm fix" title="Обновить пакет ${esc(u.name)} до ${esc(u.target)} обычным путём: агент, сборка в hasher, docker-тест, задача girar и карточка на проверку" onclick="updatePkg('${esc(u.name)}',this)">Обновить</button>`}</td></tr>`).join(''):'<tr><td colspan="5" class="mute">нет пакетов с новыми версиями</td></tr>'}
let loading=null,loaded=false;
function load(force){if(loading)return loading;
 loading=(async()=>{const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),15000);const previous=DATA;
  try{const r=await fetch('/api/mentees'+(force?'?force=1':''),{signal:controller.signal});if(!r.ok)throw new Error('HTTP '+r.status);
   DATA=await r.json();render();loaded=true;return true}
  catch(e){DATA=previous;$('#errors').textContent='Не удалось загрузить задачи: '+(e.name==='AbortError'?'сервер не ответил за 15 секунд':e.message)+(loaded?'. Показаны ранее загруженные данные.':'')+' Повторите кнопкой «Обновить».';
   if(!loaded)$('#tasks').innerHTML='<div class="card mute">Задачи не загружены</div>';return false}
  finally{clearTimeout(timer);loading=null}
 })();return loading}

async function mentee(nick,action){nick=(nick||'').trim();if(!nick)return;if(action==='remove'&&!await askConfirm('Удалить подопечного '+nick+'?'))return;
 const r=await fetch('/api/mentee',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({nick,action})});
 toast(r.ok?(action==='add'?'Добавлен ':'Удалён ')+nick:'Ошибка');$('#addname').value='';load(true)}
async function approve(task,btn){const t=DATA.tasks.find(x=>x.task===task);
 const msg=await askPrompt(`gita approve ${task} (все подзадачи: ${t.packages.join(', ')})\nТекст одобрения (-m):`,'approved');if(msg===null)return;if(!msg.trim()){toast('Нужен текст');return}
 btn.disabled=true;const r=await fetch('/api/mentee-approve',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({task,message:msg})});const j=await r.json();
 toast((r.ok?'Одобрено #'+task+'\n':'Ошибка: ')+(j.error||j.output||'').slice(-600),12000);load(true)}
async function updatePkg(name,btn){if(!await askConfirm('Обновить '+name+' обычным путём (агент → сборка → тесты → задача на проверку)?'))return;btn.disabled=true;
 const r=await fetch('/api/mentee-update',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({package:name})});const j=await r.json();
 toast(r.ok?'Передано агенту: '+name:'Ошибка: '+(j.error||r.status));load(true)}
async function sendReview(task,btn){const t=DATA.tasks.find(x=>x.task===task);const r=t&&t.review||{};
 const text=await askPrompt(`Ревью #${task} для ${t.owner} (письмо ${t.owner}@altlinux.org, в черновики):`,r.sent?r.sent.text:r.message||'');if(text===null)return;if(!text.trim()){toast('Нужен текст');return}
 btn.disabled=true;const q=await fetch('/api/mentee-review-send',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({task,text})});const j=await q.json();
 toast(q.ok?'Текст ревью #'+task+' передан: письмо будет в черновиках':'Ошибка: '+(j.error||q.status));load(true)}
async function review(task,btn){if(!await askConfirm('Запустить ревьювера для задачи #'+task+'?'))return;btn.disabled=true;
 const r=await fetch('/api/mentee-review',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({task})});const j=await r.json();
 toast(r.ok?'Ревьювер запрошен для #'+task:'Ошибка: '+(j.error||r.status));load(true)}
""" + js_blocks(BRANCH_PAGE, ("let WHO=", "async function checkAuth")) + r"""
checkAuth();$('#refresh').onclick=async e=>{const b=e.currentTarget;b.disabled=true;b.innerHTML='<span class="spin"></span>обновляю…';try{if(await load(true))toast('Обновлено',2500)}catch(x){toast('Ошибка: '+x)}finally{b.disabled=false;b.textContent='Обновить'}};
load();setInterval(load,60000);
</script></body></html>"""


FTBFS_PAGE = PAGE[:PAGE.index('</style>')].replace('<title>Задачи на проверку</title>', '<title>FTBFS</title>') + r"""
.fb td{vertical-align:top;font-size:14px}.fb pre{white-space:pre-wrap;font-size:12px;margin:4px 0;max-height:260px;overflow:auto;background:var(--bg);padding:6px;border-radius:6px}
.fb details summary{cursor:pointer;color:var(--accent);font-size:13px}.fb .acl{font-size:12px;color:var(--mute)}.fb .me{font-weight:700;color:var(--ink)}
.chips span{display:inline-block;margin:0 8px 6px 0;padding:2px 10px;border:1px solid var(--line);border-radius:12px;cursor:pointer;background:var(--btn)}
.chips span.on{border-color:var(--accent);color:var(--accent);font-weight:600}#ff{padding:6px 10px;border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--ink);font:inherit;font-size:14px;width:280px}
dialog#ask{width:min(760px,96vw)}body.noauth .fb button.fix,body.noauth #fbrefresh,body.noauth #asksend,body.noauth #askq{opacity:.45;pointer-events:none}
.askbox{margin:0 0 14px;padding:10px;border:1px solid var(--line);border-radius:10px;background:var(--card)}.askbox textarea{width:100%;min-height:60px;font:inherit;padding:6px;border:1px solid var(--line);border-radius:6px;background:var(--bg);color:var(--ink)}
.askbox .actions{display:flex;gap:10px;align-items:center;margin-top:6px}.aq{border-top:1px solid var(--line);padding:8px 0;font-size:14px}.aq .q{font-weight:600}.aq .a{white-space:pre-wrap;margin-top:4px}.aq .m{color:var(--mute);font-size:12px}
</style></head><body><main>
@@NAV /ftbfs Перечитать данные страницы (задачи, очередь, баги) без перезагрузки@@
<header><h1>FTBFS Sisyphus<span id="n"></span></h1><span class="spacer"></span><button id="fbrefresh" onclick="refreshData(this)" title="Перечитать ftbfs-joined, ftbfs-since и списки логов с beehive сейчас (иначе раз в час); логи своих пакетов скачиваются заранее">Обновить с beehive</button></header>
<p class="mute">Данные beehive (git.altlinux.org/beehive: stats/Sisyphus-x86_64 ftbfs-joined, ftbfs-since; логи logs/Sisyphus/{x86_64,i586}/latest/error) с локальным кешем ~/.cache/alt-packaging-agents/beehive: статистика обновляется раз в час, логи скачиваются по запросу (свои пакеты — заранее). «Исправить» отправляет пакет на обновление/исправление обычным путём: сначала новая версия, затем патч.</p>
<div class="askbox"><textarea id="askq" placeholder="Вопрос агенту про FTBFS: например «сгруппируй мои падения по причинам», «какие падают из-за gcc 15 / C23 и чем лечить разом», «что общего у perl-пакетов»… (Ctrl+Enter — отправить)"></textarea>
<div class="actions"><label title="Передать агенту только пакеты, видимые сейчас с учётом переключателя и поиска"><input type="checkbox" id="askshown" checked> только показанные пакеты</label><span class="spacer"></span><button class="primary fix" id="asksend" title="Отправить вопрос агенту: он разберёт логи beehive (кеш) указанных пакетов и ответит здесь; ответ появится в списке ниже" onclick="sendAsk(this)">Спросить агента</button></div>
<div id="asks"></div></div>
<div class="chips" id="chips"></div><input id="ff" type="search" placeholder="поиск: пакет, сопровождающий, причина…" autocomplete="off">
<table class="fb" style="margin-top:10px"><thead><tr><th>Пакет</th><th>Недель</th><th>Сопровождающие</th><th>Причина / логи</th><th></th></tr></thead><tbody id="rows"><tr><td colspan="5" class="mute"><span class="spin"></span> загрузка…</td></tr></tbody></table>
</main>
<dialog id="ask"><form method="dialog"><div class="q" style="white-space:pre-wrap;margin:0 0 10px"></div><textarea class="a" style="width:100%;min-height:60px"></textarea><div class="actions" style="margin-top:12px"></div></form></dialog>
<div id="toast"></div>
<script>
""" + js_blocks(BRANCH_PAGE, ('const $=', 'const TASKURL', 'function toast', 'function ask(', 'const askConfirm', 'document.addEventListener')) + r"""
let DATA={rows:[]},MODE='mine',FF='';try{MODE=localStorage.getItem('rbFtbfsMode')||'mine';FF=localStorage.getItem('rbFtbfsFilter')||''}catch(e){}
function setMode(m){MODE=m;try{localStorage.setItem('rbFtbfsMode',m)}catch(e){}render()}
function inMode(r){return MODE==='all'||(MODE==='mine'?r.mine===DATA.me:MODE==='also'?r.mine&&r.mine!==DATA.me:true)}
function ftbfsRdepsButton(r){const branch=r.branch||DATA.branch||'sisyphus';
 return `<div class="rdeps"><button class="sm" type="button" aria-expanded="false" data-package="${esc(r.name)}" data-branch="${esc(branch)}" onclick="toggleFtbfsRdeps(this)">Кто зависит</button><div hidden role="status" aria-live="polite"></div></div>`}
function ftbfsRdepsHtml(d){const repo=encodeURIComponent(d.branch||'sisyphus');
 // each source package links to its page in the branch the list was built for
 const link=n=>`<a href="https://packages.altlinux.org/ru/${repo}/srpms/${encodeURIComponent(n)}/" target="_blank" title="${esc(n)} на packages.altlinux.org">${esc(n)}</a>`;
 const part=(title,items)=>`<h4>${title} · ${items.length}</h4>${items.length?'<ul>'+items.map(n=>`<li>${link(n)}</li>`).join('')+'</ul>':'<p>Не найдены в RDB.</p>'}`;
 return `<p>Ветка: <b>${esc(d.branch)}</b>. Все архитектуры RDB; прямые зависимости, сгруппированные по исходным пакетам. Кэш: 12 часов. Проверено: ${esc(d.checked_at||'—')}.</p>${d.stale?'<p class="warn">RDB недоступен: показаны устаревшие данные из кэша.</p>':''}${part('Сборочные (BuildRequires)',d.build||[])}${part('Бинарные (Requires)',d.runtime||[])}<p class="mute">Бинарные: исходные пакеты, чьи бинарные подпакеты требуют хотя бы один бинарный подпакет выбранного исходника.</p>`}
async function toggleFtbfsRdeps(btn){const panel=btn.nextElementSibling,open=btn.getAttribute('aria-expanded')!=='true';btn.setAttribute('aria-expanded',String(open));panel.hidden=!open;if(!open)return;
 panel.innerHTML='<span class="spin"></span> Загрузка зависимых пакетов…';
 try{const r=await fetch('/api/package-rdeps?'+new URLSearchParams({name:btn.dataset.package,branch:btn.dataset.branch}));const d=await r.json();if(!r.ok)throw new Error(d.error||r.status);panel.innerHTML=ftbfsRdepsHtml(d)}
 catch(e){panel.textContent='Ошибка загрузки: '+e.message+'. Закройте и откройте список, чтобы повторить.'}}
function ftbfsQuestion(d){if(!d)return '<span class="mute sub" title="вопроса о пакете на доске нет">вопроса нет</span>';
 if(!d.answer)return `<a class="sub" href="/#dq-${encodeURIComponent(d.id)}" title="${esc(d.title)}">вопрос на главной</a>`;
 return `<span class="sub" title="${esc(d.title+'\nотвечено '+d.answered_at.slice(0,16).replace('T',' '))}">решено: ${esc(d.answer)}</span>`}
function row(r){const q=r.request;const st={requested:'исправление запрошено',working:'в работе',sent:'отправлено',fixed:'исправлено',held:'ждёт решения'};
 return `<tr><td><a href="${PKGURL}${encodeURIComponent(r.name)}/" target="_blank"><b>${esc(r.name)}</b></a> <a class="mute" href="https://repology.org/tools/project-by?repo=altsisyphus&name_type=srcname&target_page=project_versions&name=${encodeURIComponent(r.name)}" target="_blank" title="Repology: версии во всех дистрибутивах (проект находится по нашему имени исходника)">repology</a><div class="mute">${esc(r.evr)}</div>${ftbfsRdepsButton(r)}${r.tasks.map(t=>`<div><a href="/review#card-${t.task}" title="Карточка задачи на доске">#${t.task}</a> <a class="mute" href="${TASKURL}${t.task}/" target="_blank" title="Задача в girar">↗</a> <span class="st ${esc(t.state)}">${esc(t.state)}</span> ${esc(t.branch)}</div>`).join('')}</td>
 <td>${esc(r.weeks)}<div class="mute">${esc(r.since)}</div></td>
 <td class="acl">${r.acl.map(a=>`<span class="${a===r.mine?'me':''}">${esc(a)}</span>`).join(', ')}</td>
 <td>${r.reason?`<details><summary>${esc((r.reason.split('\n').pop()||'').slice(0,110))}</summary><pre>${esc(r.reason)}</pre></details>`:Object.keys(r.logs).length?`<details ontoggle="loadReason(this,'${esc(Object.keys(r.logs)[0])}','${esc(Object.values(r.logs)[0].file)}')"><summary title="скачать лог с beehive в кеш и показать строки с ошибками">причина (загрузить лог)</summary><pre class="mute">…</pre></details>`:'<span class="mute">лога в beehive нет</span>'}<div class="mute">${Object.entries(r.logs).map(([a,l])=>`<a href="https://git.altlinux.org/beehive/logs/Sisyphus/${a}/latest/error/${encodeURIComponent(l.file)}" target="_blank" title="полный лог ${a} на beehive">${a}</a>`).join(' · ')||'—'}</div></td>
 <td>${q?`<span class="badge" title="${esc((q.user||'')+' '+(q.at||'').slice(0,16).replace('T',' ')+(q.note?'\n'+q.note:''))}">${esc(st[q.status]||q.status)}</span>${q.task?` <a href="/review#card-${parseInt(q.task,10)}" title="карточка задачи на доске">#${parseInt(q.task,10)}</a> <a class="mute" href="${TASKURL}${parseInt(q.task,10)}/" target="_blank" title="задача в girar">↗</a>`:''}${q.status==='held'?`${q.note?`<div class="mute sub">${esc(q.note)}</div>`:''}${ftbfsQuestion(r.question)} · <a class="sub" href="/events" title="события доски и задания по ним">события</a> <button class="sm fix" onclick="fix('${esc(r.name)}','${esc(r.evr)}',this)" title="Продолжить исправление: новый запрос агенту (комментарий — что делать дальше)">Продолжить</button>`:''}`:`<button class="sm fix" onclick="fix('${esc(r.name)}','${esc(r.evr)}',this)" title="Отправить FTBFS-пакет на исправление обычным путём: сначала новая версия, затем патч; своя задача girar">Исправить</button>`}</td></tr>`}
function render(){const f=FF.trim().toLowerCase();const all=DATA.rows||[];
 const cnt={mine:all.filter(r=>r.mine===DATA.me).length,also:all.filter(r=>r.mine&&r.mine!==DATA.me).length,all:all.length};
 $('#chips').innerHTML=[['mine','Мои'],['also','За других'+(DATA.also&&DATA.also.length?' ('+DATA.also.join(', ')+')':'')],['all','Все']].map(([m,l])=>`<span class="${MODE===m?'on':''}" onclick="setMode('${m}')">${esc(l)} · ${cnt[m]}</span>`).join('');
 const list=all.filter(inMode).filter(r=>!f||[r.name,r.evr,r.acl.join(' '),r.reason].join(' ').toLowerCase().includes(f));
 $('#n').textContent=' · '+list.length;$('#upd').textContent=(DATA.refreshing?'обновляется с beehive… ':'')+(DATA.updated?'данные beehive: '+DATA.updated:'');
 $('#rows').innerHTML=DATA.error?`<tr><td colspan="5" class="bad">${esc(DATA.error)}</td></tr>`:list.length?ACATS.map(([k,l,tip])=>{const g=list.filter(r=>acat(r)===k);if(!g.length)return '';const shut=FCLOSED.has(k);
  return `<tr class="cat"><th colspan="5" onclick="toggleCat('${k}')" title="${esc(tip)}" style="cursor:pointer;text-align:left;padding-top:14px">${shut?'▸':'▾'} ${esc(l)} · ${g.length}</th></tr>`+(shut?'':g.map(row).join(''))}).join(''):'<tr><td colspan="5" class="mute">ничего нет</td></tr>'}
// ACL categories: @core first (its packages stay in @core even with other groups), then @nobody, @everybody, the rest
const ACATS=[['nobody','@nobody','ACL с @nobody: пакет без сопровождающего'],['everybody','@everybody','ACL с @everybody: исправлять может любой'],['other','Остальные (кроме @core)','ACL без @nobody, @everybody и @core'],['core','@core','ACL с @core: базовая система']];
function acat(r){const a=r.acl||[];return a.includes('@core')?'core':a.includes('@nobody')?'nobody':a.includes('@everybody')?'everybody':'other'}
let FCLOSED=new Set();try{FCLOSED=new Set(JSON.parse(localStorage.getItem('rbFtbfsClosed')||'[]'))}catch(e){}
function toggleCat(k){FCLOSED.has(k)?FCLOSED.delete(k):FCLOSED.add(k);try{localStorage.setItem('rbFtbfsClosed',JSON.stringify([...FCLOSED]))}catch(e){}render()}
async function load(){const r=await fetch('/api/ftbfs');DATA=await r.json();render();renderAsks()}
function renderAsks(){const a=DATA.asks||[];$('#asks').innerHTML=a.map(x=>`<div class="aq"><div class="q">${esc(x.text)}</div><div class="m">#${x.id} · ${esc((x.at||'').slice(0,16).replace('T',' '))} · пакетов: ${(x.packages||[]).length} · ${x.status==='done'?'ответ готов':x.status==='requested'?'<span class="spin"></span>агент разбирает…':esc(x.status)}</div>${x.answer?`<div class="a">${esc(x.answer)}</div>`:''}</div>`).join('')}
async function sendAsk(btn){const text=$('#askq').value.trim();if(!text){toast('Введите вопрос');return}
 const f=FF.trim().toLowerCase();const pk=$('#askshown').checked?(DATA.rows||[]).filter(inMode).filter(r=>!f||[r.name,r.evr,r.acl.join(' '),r.reason].join(' ').toLowerCase().includes(f)).map(r=>r.name):[];
 btn.disabled=true;const r=await fetch('/api/ftbfs-ask',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({text,packages:pk})});const j=await r.json();btn.disabled=false;
 if(r.ok){$('#askq').value='';toast('Вопрос передан агенту');load()}else toast('Ошибка: '+(j.error||r.status))}
async function loadReason(d,arch,file){if(!d.open||d.dataset.done)return;d.dataset.done=1;const pre=d.querySelector('pre');pre.innerHTML='<span class="spin"></span> загрузка лога с beehive…';
 try{const r=await fetch('/api/ftbfs-reason/'+arch+'/'+encodeURIComponent(file));const j=await r.json();pre.textContent=j.reason||'строк с ошибками не найдено — откройте полный лог';pre.classList.remove('mute')}catch(e){pre.textContent='ошибка: '+e}}
async function fix(name,evr,btn){const text=await askPrompt(`Исправить FTBFS ${name} ${evr}\nПакет уйдёт на обновление/исправление обычным путём (сначала новая версия, затем патч).\nКомментарий агенту (необязательно):`,'');if(text===null)return;
 btn.disabled=true;const r=await fetch('/api/ftbfs-fix',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({package:name,evr,text})});const j=await r.json();
 toast(r.ok?'Передано агенту: '+name:'Ошибка: '+(j.error||r.status));load()}
async function refreshData(btn){btn.disabled=true;await fetch('/api/ftbfs-refresh',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});toast('Обновление с beehive запущено');setTimeout(()=>{btn.disabled=false;load()},5000)}
$('#askq').addEventListener('keydown',e=>{if(e.key==='Enter'&&(e.ctrlKey||e.metaKey)&&!document.body.classList.contains('noauth')){e.preventDefault();$('#asksend').click()}});
$('#ff').value=FF;$('#ff').oninput=e=>{FF=e.target.value;try{localStorage.setItem('rbFtbfsFilter',FF)}catch(x){}render()};
""" + js_blocks(BRANCH_PAGE, ("let WHO=", "async function checkAuth")) + r"""
checkAuth();$('#refresh').onclick=async e=>{const b=e.currentTarget;b.disabled=true;b.innerHTML='<span class="spin"></span>обновляю…';try{await load();toast('Обновлено',2500)}catch(x){toast('Ошибка: '+x)}finally{b.disabled=false;b.textContent='Обновить'}};
load();setInterval(load,60000);
</script></body></html>"""


PRS_PAGE = PAGE[:PAGE.index('</style>')].replace('<title>Задачи на проверку</title>', '<title>Мои PR</title>') + r"""
.pr td{vertical-align:top;font-size:14px}.pr .repo{color:var(--mute);font-size:12px}.pr .act{color:var(--warn);font-weight:600}
.prpkg{font-size:17px;font-weight:700;margin-bottom:2px}.prrw{margin-top:6px;padding:6px 8px;border-radius:6px;background:var(--bg);font-size:13px}.prrw .ans{white-space:pre-wrap;margin-top:4px}.prrw-requested,.prrw-working{border-left:3px solid var(--warn)}.prrw-done{border-left:3px solid var(--ok)}.prpkg a{color:var(--ink);text-decoration:none}.prpkg a:hover{text-decoration:underline}
#pf{padding:6px 10px;border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--ink);font:inherit;font-size:14px;width:280px}
.pr .st-open{color:var(--accent)}.pr .st-merged{color:var(--ok)}.pr .st-closed{color:var(--bad)}
#upstream table td{vertical-align:top;font-size:14px}#upstream .q{display:block;font-size:13px;margin-top:4px}
dialog#ask{width:min(760px,96vw)}
/* /prs: wider than the other pages (long PR titles, package lists), up to ~1480px of content */
body:not([data-view=main]){--side:clamp(0px,calc((100vw - 1480px)/2),300px)}
.chips{display:flex;flex-wrap:wrap;gap:6px;margin:0 0 10px}.chips button{margin:0;padding:3px 12px;border:1px solid var(--line);border-radius:999px;background:var(--btn);color:var(--ink);font:inherit;font-size:14px;cursor:pointer}
.chips button.on{border-color:var(--accent);color:var(--accent);font-weight:600}.chips button:focus-visible{outline:2px solid var(--accent);outline-offset:2px}.chips .sep{width:1px;background:var(--line);margin:2px 6px}
.chips button.unsent b{color:var(--warn)}.chips button.unsent.on b{color:inherit}
/* status badges: one tone per meaning (in progress, needs you, done, will not be sent) */
.sb{display:inline-block;font-size:12px;line-height:1.5;padding:1px 9px;border-radius:999px;font-weight:600;white-space:nowrap;background:color-mix(in srgb,var(--mute) 14%,transparent);color:var(--mute)}
.sb.t-info{background:color-mix(in srgb,var(--accent) 13%,transparent);color:var(--accent)}.sb.t-warn{background:color-mix(in srgb,var(--warn) 16%,transparent);color:var(--warn)}
.sb.t-ok{background:color-mix(in srgb,var(--ok) 14%,transparent);color:var(--ok)}.sb.t-bad{background:color-mix(in srgb,var(--bad) 13%,transparent);color:var(--bad)}
.why{font-size:12px;color:var(--mute);margin-top:3px;overflow-wrap:anywhere}
table.fx{width:100%;table-layout:fixed}table.fx col.c1{width:210px}table.fx col.c3{width:250px}table.fx td{overflow-wrap:anywhere}
.pk{display:block;font-weight:700;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
/* long notes and agent answers: a few lines, the rest on «показать полностью» */
.clamp{display:-webkit-box;-webkit-box-orient:vertical;-webkit-line-clamp:var(--l,2);overflow:hidden}.clamp.open{display:block}
button.more{background:none;border:0;padding:0;margin:2px 0 0;color:var(--accent);font:inherit;font-size:12px;cursor:pointer}button.more:hover{text-decoration:underline}
.prpkg .plus{font-size:13px;font-weight:600;color:var(--mute)}details.pkmore{display:inline}details.pkmore summary{display:inline;cursor:pointer;color:var(--accent);font-size:13px;list-style:none}details.pkmore summary::-webkit-details-marker{display:none}
table.pr{width:100%;table-layout:fixed}.pr col.c-st{width:130px}.pr col.c-dt{width:170px}.pr col.c-pk{width:290px}.pr col.c-ac{width:250px}.pr td{overflow-wrap:anywhere}.pr .pl{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.pr .cp .mute{white-space:nowrap}.pr .cp details.pkmore{display:block}.pr td.stc .sb{margin-bottom:3px}.pr td.dt{white-space:nowrap;font-size:13px}.pr td.dt .mute{font-size:12px}
.pr .acts div{display:flex;flex-wrap:wrap;gap:4px;width:222px}.pr .acts button{margin:0}
@media (max-width:900px){.pr col.c-ac{width:140px}.pr col.c-st{width:105px}.pr col.c-pk{width:180px}.pr .acts div{flex-direction:column;width:118px}.pr .cd{display:none}table.fx col.c1{width:170px}table.fx col.c3{width:160px}}
</style></head><body><main>
@@NAV /prs Перечитать список PR с GitHub сейчас (иначе раз в час)@@
<header><h1>Мои PR и issues в апстрим<span id="n"></span></h1><span class="spacer"></span><input id="pf" placeholder="фильтр: репозиторий, заголовок, пакет" aria-label="Фильтр"></header>
<p class="mute"><span id="about"></span> <span id="prcache" role="timer" aria-live="off"></span></p>
<div class="chips" id="chips" role="tablist"></div>
<section id="upstream" hidden></section>
<table class="pr" id="prtable"><colgroup><col><col class="c-st"><col class="cd c-dt"><col class="c-pk"><col class="c-ac"></colgroup><thead><tr><th>PR</th><th>Состояние</th><th class="cd">Обновлён</th><th>Пакеты ALT</th><th></th></tr></thead><tbody id="rows"><tr><td colspan="5" class="mute"><span class="spin"></span> загрузка с GitHub…</td></tr></tbody></table>
</main><dialog id="ask"><form method="dialog"><div class="q chk" style="white-space:pre-wrap;margin:0 0 10px"></div><textarea class="a" style="width:100%;min-height:60px"></textarea><div class="actions" style="margin-top:12px"></div></form></dialog>
<div id="toast"></div>
<script>
""" + js_blocks(BRANCH_PAGE, ('const $=', 'const TASKURL', 'function toast', 'function ask(', 'const askConfirm', 'document.addEventListener')) + r"""
""" + js_blocks(PAGE, ('const LV=', 'function branchBadge', 'function upstreamHtml', 'async function upstreamAct', 'function plural',
                       'function pkgEntry', 'function pkgsHead', 'function pkgsDel')) + r"""
// the unsent fixes: the package the fix is about (its name in the title), where the task is now, the open question
// status of a fix → [label, tone]; a status «word: reason» (written by the session) shows the word as the badge, the reason under it
const UST={proposed:['предлагается PR','info'],'pr-requested':['PR готовится','info'],prepared:['готов, ждёт решения','warn'],
 'needs-user':['нужно решение','warn'],'not-sent':['PR не будет','mute'],declined:['отклонено','mute'],
 'link-requested':['ссылка отправляется в баг','info'],linked:['ссылка в баге','ok'],sent:['PR отправлен','ok'],pr:['PR отправлен','ok'],
 merged:['принят','ok'],closed:['закрыт','bad'],'already-fixed-upstream':['уже исправлено в апстриме','ok'],
 'not-needed':['апстриму не нужно','mute'],archived:['апстрим заброшен','mute']};
const WAITW={'ждёт':'warn','ждет':'warn',waiting:'warn',blocked:'warn'};
function fixStatus(s){s=String(s||'proposed');if(UST[s])return {label:UST[s][0],tone:UST[s][1],why:''};
 const m=s.match(/^([^:]{1,24}):\s*([\s\S]+)$/);if(m){const k=m[1].trim();return {label:(UST[k]||[k])[0],tone:(UST[k]||[0,WAITW[k.toLowerCase()]||'warn'])[1],why:m[2]}}
 return {label:s.length>28?s.slice(0,26)+'…':s,tone:'mute',why:s.length>28?s:''}}
const sbHtml=(label,tone,title)=>`<span class="sb t-${tone}"${title?` title="${esc(title)}"`:''}>${esc(label)}</span>`;
// a long text: first lines only, the rest on «показать полностью»
function moreHtml(text,cls,lines,limit){const t=String(text||'');if(!t)return '';
 if(t.length<=limit)return `<div class="${cls}">${esc(t)}</div>`;
 return `<div class="${cls} clamp" style="--l:${lines}">${esc(t)}</div><button type="button" class="more" aria-expanded="false" onclick="toggleMore(this)">показать полностью</button>`}
// «показать полностью» only where the text really is cut at this width
function fitMore(){document.querySelectorAll('.clamp:not(.open)').forEach(e=>{const b=e.nextElementSibling;if(b&&b.classList.contains('more'))b.hidden=e.scrollHeight<=e.clientHeight+1})}
addEventListener('resize',()=>fitMore());
function toggleMore(b){const o=b.previousElementSibling.classList.toggle('open');b.textContent=o?'свернуть':'показать полностью';b.setAttribute('aria-expanded',o)}
function fixPkg(x){const n=x.packages||[],t=((x.title||'')+' '+(x.project||'')).toLowerCase();
 return n.find(p=>t.includes(p.toLowerCase().split('-').pop()))||(n.length>1?n[0]+' и ещё '+(n.length-1):n[0]||'')}
function taskLink(x){const t=parseInt(x.task,10);
 return x.where==='archive'?`<a href="/archive#card-${t}" title="карточка в архиве (задачи нет в girar)">#${t}</a> <span class="mute">архив</span>`
  :x.where==='tasks'?`<a href="/tasks#ctask-${t}" title="задача отправлена на коммит: «Задачи girar»">#${t}</a> <span class="mute">на коммите</span>`
  :`<a href="/review#card-${t}" title="карточка в «Задачах на проверку»">#${t}</a> <span class="mute">на проверке</span>`}
const fixText=x=>[(x.packages||[]).join(' '),x.title,x.project,x.note,x.status,fixStatus(x.status).label,'#'+x.task,(x.bugs||[]).join(' ')].join(' ').toLowerCase();
function renderUnsent(list){const all=DATA.unsent||[];
 $('#upstream').innerHTML=list.length?`<table class="fx"><colgroup><col class="c1"><col><col class="c3"></colgroup><thead><tr><th>Пакет, задача</th><th>Исправление</th><th>Статус</th></tr></thead><tbody>`
  +list.map(x=>{const s=fixStatus(x.status),pk=fixPkg(x);return `<tr><td><span class="pk" title="${esc((x.packages||[]).join(', '))}">${esc(pk)}</span>${taskLink(x)}</td><td>${x.patch?`<a href="/api/upstream-patch?task=${Number(x.task)}&index=${Number(x.index)}" target="_blank" rel="noopener" title="Посмотреть предлагаемый патч">${esc(x.title||'')}</a>`:esc(x.title||'')}<div class="mute">${esc(x.project||'')}${(x.bugs||[]).length?' · баги '+x.bugs.map(b=>`<a href="https://bugzilla.altlinux.org/${b}" target="_blank">#${b}</a>`).join(', '):''}</div>${moreHtml(x.note,'why',2,160)}${screenshotSlot('upstream',x.title,x.task)}</td>
  <td>${sbHtml(s.label,s.tone,x.status)}${s.why?moreHtml(s.why,'why',2,90):''}${!x.status||x.status==='proposed'?`<div><button class="sm fix" style="margin-top:6px" onclick="upstreamAct(${parseInt(x.task,10)},${parseInt(x.index,10)},'pr',this)" title="Подготовить и отправить PR с этим исправлением в апстрим (через lavtomate, с вашим подтверждением)">Отправить PR</button></div>`:''}${(x.questions||[]).map(q=>`<a class="q" href="/#dq-${encodeURIComponent(q.id)}" title="вопрос в «Требуется решение» на главной">вопрос: ${esc(q.title||q.id)} →</a>`).join('')}</td></tr>`}).join('')+'</tbody></table>'
  :`<p class="mute">${all.length?'Нет исправлений по фильтру.':'Все исправления для апстрима из карточек отправлены или не нужны.'}</p>`}
const ST={open:'открыт',merged:'принят',closed:'закрыт без слияния',completed:'решён'},STT={open:'info',merged:'ok',closed:'bad',completed:'ok'};
// an issue closed without «completed» is «not planned» or a duplicate, not «without merge»
const stLabel=p=>p.kind==='issue'&&p.state==='closed'?'закрыт':ST[p.state]||p.state;
// dependencies between PRs: this one waits for others / others wait for it
const prRef=d=>`<a href="${escUrl(d.url)}" target="_blank">${esc(d.repo?d.repo+'#'+d.number:d.url.replace('https://github.com/','').replace('/pull/','#'))}</a>${d.state?' <span class="st-'+esc(d.state)+'">'+esc(ST[d.state]||d.state)+'</span>':''}`;
function depsHtml(p){const w=(p.depends_on||[]).map(d=>prRef(d)+` <a href="#" title="Убрать зависимость" onclick="prDep('${esc(p.url)}','${esc(d.url)}',true);return false">×</a>`).join(', ');
 const n=(p.needed_by||[]).map(prRef).join(', ');
 return (w?`<div class="${(p.blocked||[]).length?'act':'mute'}">${(p.blocked||[]).length?'ждёт':'зависел от'}: ${w}</div>`:'')+(n?`<div class="mute">нужен для: ${n}</div>`:'')}
async function prDep(url,on,remove){if(!remove){on=await askPrompt('Этот PR ('+url.replace('https://github.com/','')+') зависит от PR:\nURL или OWNER/REPO#N','');if(!on)return}
 const r=await fetch('/api/pr-dep',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({url,on,remove})});const j=await r.json();
 toast(r.ok?(remove?'Зависимость убрана':'Зависимость добавлена'):'Ошибка: '+(j.error||r.status));if(r.ok)load()}
async function prRework(url,title){const text=await askPrompt('Переделать PR: '+title+'\nЧто сделать (агент доработает ветку PR, ответит на замечания, перебазирует):','');if(!text)return;
 const r=await fetch('/api/pr-rework',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({url,text})});const j=await r.json();
 toast(r.ok?'Передано агенту':'Ошибка: '+(j.error||r.status))}let DATA={prs:[]},MODE='open',PF='';
try{MODE=localStorage.getItem('rbPrMode')||'open';PF=localStorage.getItem('rbPrFilter')||''}catch(e){}
if(location.hash==='#upstream')MODE='unsent';
const ncom=p=>(p.comments||0)+(p.review_comments||0);
const active=p=>p.state==='open'&&ncom(p)>0&&p.updated>p.created;
// open and nothing new for more than a week (no comment, push or review since)
const silent=p=>p.state==='open'&&Date.now()-Date.parse(p.updated)>7*86400e3;
// «В архив»: only in the «Архив» category, «Все» and the rest do not count it
// issues: their own tab, also in «С активностью» (a maintainer answered), «Все» and «Архив»
const isIssue=p=>p.kind==='issue';
const inMode=(p,k)=>k==='archive'?!!p.archived:!p.archived&&(k==='all'||(k==='active'?active(p):k==='issues'?isIssue(p):!isIssue(p)&&(k==='silent'?silent(p):p.state===k)));
const histA=n=>`<a href="/history/${encodeURIComponent(n)}" target="_blank" title="История пакета">${esc(n)}</a>`;
// many packages (a PR for a whole family): the first few, the rest on «ещё N»
function pkgsHtml(names,show,item,sep){if(names.length<=show+1)return names.map(item).join(sep);
 return names.slice(0,show).map(item).join(sep)+`${sep}<details class="pkmore"><summary title="${esc(names.slice(show).join(', '))}">ещё ${names.length-show}</summary>${names.slice(show).map(item).join(sep)}</details>`}
const ABOUT={unsent:'Исправления для апстрима из карточек задач (и на проверке, и в архиве), по которым PR ещё нет: что предложено, что готовится, что ждёт решения.',
 pr:'Все pull request-ы автора на GitHub (поиск author), с пакетами ALT и задачами, к которым они относятся. «С активностью» — открытый PR или issue с комментариями после создания: стоит посмотреть ответ мейнтейнера.',
 issues:'Issues автора на GitHub (поиск author): сообщения об ошибках в апстрим, с пакетами ALT из истории сборок. Открытые с ответом мейнтейнера видны и в «С активностью».'};
let cacheReceivedAt=0;
function updatePrCache(){const node=$('#prcache'),c=DATA.cache;node.hidden=MODE==='unsent'||!DATA.user;
 if(!c){node.textContent='Кэш GitHub недоступен.';return}
 const upd=c.updated_at?'Данные GitHub обновлены '+new Date(c.updated_at*1000).toLocaleString('ru-RU')+'. ':'';
 if(c.expires_at===null){node.textContent=upd+'Кэш GitHub без срока действия.';return}
 const seconds=Math.max(0,Math.ceil(c.expires_at-c.server_time-(performance.now()-cacheReceivedAt)/1000));
 node.textContent=upd+(seconds?'Кэш GitHub истечёт через '+Math.floor(seconds/3600)+':'+String(Math.floor(seconds%3600/60)).padStart(2,'0')+':'+String(seconds%60).padStart(2,'0')+'.'
  :'Кэш GitHub истёк; обновление при следующем запросе.')}
function render(){const all=DATA.prs||[],f=PF.trim().toLowerCase(),un=DATA.unsent||[];
 const cnt=k=>all.filter(p=>inMode(p,k)).length,chip=([k,l,n,cls])=>`<button type="button" role="tab" aria-selected="${MODE===k}" class="${MODE===k?'on':''} ${cls||''}" onclick="setMode('${k}')">${l} · <b>${n}</b></button>`;
 $('#chips').innerHTML=chip(['open','Открытые',cnt('open')])+chip(['unsent','Не отправлено',un.length,'unsent'])+chip(['issues','Issues',cnt('issues')])+'<span class="sep" aria-hidden="true"></span>'
  +[['active','С активностью'],['silent','Не отвечают больше недели'],['merged','Принятые'],['closed','Закрытые'],['all','Все'],['archive','Архив']].map(([k,l])=>chip([k,l,cnt(k)])).join('');
 const unsent=MODE==='unsent';$('#upstream').hidden=!unsent;$('#prtable').hidden=unsent;$('#about').textContent=unsent?ABOUT.unsent:MODE==='issues'?ABOUT.issues:ABOUT.pr;updatePrCache();
 if(unsent){const list=un.filter(x=>!f||fixText(x).includes(f));$('#n').textContent=f?' · найдено '+list.length:'';renderUnsent(list);fitMore();return}
 const rows=all.filter(p=>inMode(p,MODE)).filter(p=>!f||[p.repo,p.title,(p.packages||[]).join(' ')].join(' ').toLowerCase().includes(f))
  .sort((a,b)=>(a.state==='open'?0:1)-(b.state==='open'?0:1)||(b.updated>a.updated?1:-1));
 $('#n').textContent=f?' · найдено '+rows.length:'';
 $('#rows').innerHTML=rows.length?rows.map(p=>{const pk=p.packages||[];return `<tr><td>${pk.length?`<div class="prpkg">${pk.length>3?pk.slice(0,2).map(histA).join(', ')+` <span class="plus" title="${esc(pk.join(', '))}">+${pk.length-2}</span>`:pk.map(histA).join(', ')}</div>`:''}${isIssue(p)?'<span class="badge" title="Issue, не PR">issue</span> ':''}<a href="${escUrl(p.url)}" target="_blank"><b>${esc(p.title)}</b></a>${p.draft?' <span class="badge">черновик</span>':''}${ncom(p)?` <span class="badge${active(p)?' act':''}" title="Комментарии: ${p.comments||0} в обсуждении, ${p.review_comments||0} замечаний к коду">💬 ${ncom(p)}</span>`:''}<div class="repo">${esc(p.repo)} ${p.host&&!isIssue(p)?'!':'#'}${p.number}${p.host?' <span class="mute">'+esc(p.host)+'</span>':''}</div>${depsHtml(p)}${screenshotSlot('pr',p.url)}${p.rework?`<div class="prrw prrw-${esc(p.rework.status)}"><b>${p.rework.status==='done'?'Ответ агента':p.rework.status==='working'?'Агент работает':'Переделка запрошена'}</b> <span class="mute">${esc((p.rework.answered_at||p.rework.at||'').slice(0,16).replace('T',' '))}</span>${moreHtml('Вы: '+(p.rework.text||''),'mute',2,200)}${p.rework.answer?moreHtml(p.rework.answer,'ans',3,240):''}</div>`:''}</td>
  <td class="stc">${sbHtml(stLabel(p),STT[p.state]||'mute')}${active(p)?'<div class="act">активность</div>':''}</td>
  <td class="dt cd">${esc(p.updated||'')}${p.created&&p.created!==p.updated?`<div class="mute">создан ${esc(p.created)}</div>`:''}</td>
  <td class="cp">${pk.length?pkgsHtml(pk,3,n=>`<div class="pl" title="${esc(n)}">${histA(n)} <a class="mute" href="${PKGURL}${encodeURIComponent(n)}/" target="_blank" title="Пакет на packages.altlinux.org">↗</a></div>`,''):'<span class="mute">—</span>'}${(p.tasks||[]).length?'<div class="mute">карточки: '+p.tasks.map(t=>`<a href="/review#card-${t}" title="Карточка задачи на доске: переделать пакет там">#${t}</a> <a class="mute" href="${TASKURL}${t}/" target="_blank" title="Задача в girar">↗</a>`).join(', ')+'</div>':''}${(p.bugs||[]).length?'<div class="mute">баги: '+p.bugs.map(b=>`<a href="https://bugzilla.altlinux.org/${b}" target="_blank">#${b}</a>`).join(', ')+'</div>':''}</td>
  <td class="acts"><div>${isIssue(p)?'':`<button class="sm" onclick="prRework(${esc(JSON.stringify(p.url))},${esc(JSON.stringify(p.title))})" title="Доработать PR: агент правит ветку, отвечает на замечания, перебазирует">Переделать</button><button class="sm" onclick="prDep(${esc(JSON.stringify(p.url))})" title="Этот PR требует другого PR (сначала тот)">+ зависимость</button>`}<button class="sm" onclick="prArchive(${esc(JSON.stringify(p.url))},${!p.archived})" title="${p.archived?'Вернуть PR из архива в обычные категории':'Убрать PR в архив: виден только в категории «Архив», «Все» его не считают'}">${p.archived?'Из архива':'В архив'}</button></div></td></tr>`}).join('')
  :`<tr><td colspan="5" class="mute">${DATA.user?(MODE==='issues'?'Нет issues по фильтру.':'Нет PR по фильтру.'):'GITHUB_USER не задан в config.local.md: список PR с GitHub не загружается.'}</td></tr>`;fitMore()}
async function prArchive(url,archive){const r=await fetch('/api/pr-archive',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({url,archive})});
 if(!r.ok){toast('Ошибка: '+r.status);return}const p=(DATA.prs||[]).find(x=>x.url===url);if(p)p.archived=archive?{at:new Date().toISOString()}:null;toast(archive?'PR в архиве':'PR возвращён из архива');render()}
// the tab is remembered; #upstream (links from the main page and the archive) opens «Не отправлено»
function setMode(k){MODE=k;try{localStorage.setItem('rbPrMode',k)}catch(e){}
 if(k==='unsent'?location.hash!=='#upstream':location.hash==='#upstream')history.replaceState(null,'',location.pathname+(k==='unsent'?'#upstream':''));render()}
addEventListener('hashchange',()=>{if(location.hash==='#upstream'&&MODE!=='unsent')setMode('unsent')});
async function load(force){const r=await fetch('/api/prs'+(force?'?force=1':''));DATA=await r.json();cacheReceivedAt=performance.now();$('#upd').textContent=DATA.user?'автор '+DATA.user:'GITHUB_USER не задан';render()}
$('#pf').value=PF;$('#pf').oninput=e=>{PF=e.target.value;try{localStorage.setItem('rbPrFilter',PF)}catch(x){}render()};
""" + js_blocks(BRANCH_PAGE, ("let WHO=", "async function checkAuth")) + r"""
checkAuth();$('#refresh').onclick=async e=>{const b=e.currentTarget;b.disabled=true;b.innerHTML='<span class="spin"></span>обновляю…';try{await load(true);toast('Обновлено',2500)}catch(x){toast('Ошибка: '+x)}finally{b.disabled=false;b.textContent='Обновить'}};
load();setInterval(load,600000);setInterval(updatePrCache,1000);
</script></body></html>"""


ORDERS_PAGE = PAGE[:PAGE.index('</style>')].replace('<title>Задачи на проверку</title>', '<title>Заказы</title>') + r"""
.ord td{vertical-align:top;font-size:14px}.oq{margin:8px 0 0;padding:8px 10px;border:1px solid var(--warn,#c80);border-radius:8px;background:var(--card)}.oq .txt{margin:4px 0;font-size:13px}.oq textarea{width:100%;min-height:48px;margin:6px 0 4px}.oqo{display:flex;flex-wrap:wrap;gap:6px}.ord .txt{white-space:pre-wrap}.ord .m{color:var(--mute);font-size:12px}
.ord tr.hl>td{background:color-mix(in srgb,var(--accent) 22%,var(--card));border-top:3px solid var(--accent);border-bottom:3px solid var(--accent)}
.ord tr.hl>td:first-child{border-left:5px solid var(--accent);font-weight:800}
.ord tr.hl>td:last-child{border-right:3px solid var(--accent)}
.orderform{margin:0 0 18px;padding:12px;border:1px solid var(--line);border-radius:10px;background:var(--card);display:grid;gap:8px;max-width:760px}
.orderform input,.orderform textarea,.orderform select{font:inherit;padding:7px 10px;border:1px solid var(--line);border-radius:8px;background:var(--bg);color:var(--ink)}
.orderform textarea{min-height:70px}.plan{margin:0 0 22px}.plan h2,main>h2{font-size:18px;margin:10px 0 6px}.orderform .actions{display:flex;gap:10px;align-items:center}
.st-requested,.st-attached{color:var(--warn)}.st-planned,.st-waiting{color:var(--mute)}.st-working{color:var(--accent)}.st-sent,.st-done{color:var(--ok)}.st-needs-user,.st-rejected{color:var(--bad)}
dialog#ask{width:min(760px,96vw)}body.noauth .orderform{opacity:.45;pointer-events:none}
</style></head><body><main>
@@NAV /orders Перечитать список заказов@@
<header><h1>Заказы<span id="n"></span></h1></header>
<form class="orderform" id="of" onsubmit="sendOrder(event)"><label for="opkg"><b>Пакет</b> <span class="mute">— имя пакета ALT или нового пакета</span></label>
<label for="okind">Действие</label><select id="okind" onchange="document.querySelector('#oplan').disabled=this.value==='check-order'"><option value="build-order">Сборка / обновление</option><option value="check-order">Проверка / исследование</option></select>
<input id="opkg" required pattern="[A-Za-z0-9_.+\-]+" placeholder="например, python3-module-sly или authentik" autocomplete="off">
<label for="otext"><b>Комментарий</b> <span class="mute">— что сделать: версия, ссылка на апстрим, баг, особенности</span></label>
<textarea id="otext" placeholder="Например: «собрать новый пакет из https://github.com/…», «обновить до 2.0, нужен для …» (Ctrl+Enter — отправить)"></textarea>
<div class="actions"><span class="mute">Сборка — подготовить пакет и отправить на проверку. Проверка — исследовать вопрос и дать ответ, без изменения и сборки пакета.</span><span class="spacer"></span><button id="oplan" type="button" onclick="planAdd()" title="Записать в «План на сборку»: только заметка, агент не начинает, пока не нажата «Собрать»">В план</button><button class="primary" id="osend">Заказать</button></div></form>
<section class="plan"><h2>План на сборку<span id="pn"></span></h2><div class="mute">Заметки: что собрать потом. Работа не начинается, пока не нажата «Собрать» (тогда пункт становится заказом).</div><table class="ord"><tbody id="prows"></tbody></table></section>
<h2>Заказы</h2>
<table class="ord"><thead><tr><th>#</th><th>Пакет</th><th>Комментарий</th><th>Состояние</th><th>Кто, когда</th></tr></thead><tbody id="rows"><tr><td colspan="5" class="mute"><span class="spin"></span> загрузка…</td></tr></tbody></table>
</main><dialog id="ask"><form method="dialog"><div class="q chk" style="white-space:pre-wrap;margin:0 0 10px"></div><textarea class="a" style="width:100%;min-height:60px"></textarea><div class="actions" style="margin-top:12px"></div></form></dialog>
<div id="toast"></div>
<script>
""" + js_blocks(BRANCH_PAGE, ('const $=', 'const TASKURL', 'function toast', 'function ask(', 'const askConfirm', 'document.addEventListener')) + r"""
""" + js_blocks(PAGE, ('// a build order', 'async function submitOrder')) + r"""
const OST={requested:'принят',attached:'добавлен к текущей работе',working:'в работе',sent:'отправлен в girar',done:'готово','needs-user':'нужен ответ',rejected:'отклонён',planned:'перенесён в план'};const OPLAN=new Set(['requested','attached','working','needs-user']);let DATA={orders:[]};
function render(){const o=(DATA.orders||[]).slice().reverse();$('#n').textContent=' · '+o.length;
 $('#rows').innerHTML=o.length?o.map(x=>`<tr id="order-${x.id}"><td><a href="#order-${x.id}">${x.id}</a></td><td><a href="${PKGURL}${encodeURIComponent(x.package)}/" target="_blank"><b>${esc(x.package)}</b></a>${x.source==='queue'?'<div class="m">из очереди</div>':x.source==='plan'?'<div class="m">из плана</div>':x.source==='api'?'<div class="m">через API</div>':''}</td>
  <td class="txt"><div class="m">${x.kind==='check-order'?'Проверка':'Сборка'}</div>${esc(x.text||'')||'<span class="mute">—</span>'}${commentsHtml(x)}<div><button class="sm" data-id="${x.id}" onclick="orderComment(+this.dataset.id,this)" title="Добавить комментарий к заказу: пишется в историю пакета; заказ в работе — текст уходит агенту (задача на проверке — переделка в тот же релиз)">Прокомментировать</button></div></td>
  <td><span class="st-${esc(x.status)}">${esc(OST[x.status]||x.status)}</span>${(x.attached_to||[]).length?'<div class="m">к: '+x.attached_to.map(esc).join('; ')+'</div>':''}${(x.foreign||[]).length?'<div class="m" title="у другого сопровождающего уже есть открытая задача с этим пакетом: исполнитель сначала спросит на доске">⚠ '+x.foreign.map(esc).join('; ')+'</div>':''}${parseInt(x.task,10)>0?(x.card?` <a href="/review#card-${parseInt(x.task,10)}" title="карточка задачи в «Задачах на проверку»">#${parseInt(x.task,10)}</a> <a class="m" href="${TASKURL}${parseInt(x.task,10)}/" target="_blank" title="задача в girar">↗</a>`:` <a href="${TASKURL}${parseInt(x.task,10)}/" target="_blank" title="задача в girar (карточки нет)">#${parseInt(x.task,10)}</a>`)+(x.task_state?` <span class="m">${esc(x.task_state)}</span>`:''):''}${x.note?`<div class="m">${esc(x.note)}</div>`:''}${x.plan?`<div class="m">пункт плана #${esc(x.plan)}</div>`:''}${x.kind!=='check-order'&&OPLAN.has(x.status)?` <button class="sm" data-id="${x.id}" onclick="orderToPlan(+this.dataset.id,this)" title="Отложить: заказ закрывается, пакет с тем же комментарием уходит в «План на сборку»; идущая работа агента снимается">В план</button>`:''}${(x.questions||[]).map(ordQuestion).join('')}</td>
  <td class="m">${esc(x.user||'')}<br>${esc((x.at||'').slice(0,16).replace('T',' '))}</td></tr>`).join('')
  :'<tr><td colspan="5" class="mute">Заказов пока нет: заполните форму выше или нажмите «В сборку» у пакета в очереди обновлений.</td></tr>';focusOrder()}
function focusOrder(){if(!/^#order-[1-9]\d*$/.test(location.hash))return;const row=document.getElementById(location.hash.slice(1));if(row){document.querySelectorAll('.ord tr.hl').forEach(x=>x.classList.remove('hl'));row.classList.add('hl');row.style.scrollMarginTop='calc(var(--tb,64px) + 12px)';row.scrollIntoView({block:'center'})}}
addEventListener('hashchange',focusOrder);
// an open board question of the order: answer it right here (the same /api/decision as «Требуется решение»)
function ordQuestion(d){return `<div class="oq" data-id="${esc(d.id)}"><b>Вопрос: ${esc(d.title)}</b><div class="txt">${esc(d.text||'')}</div>
 <div class="oqo">${(d.options||[]).map((o,i)=>`<button class="sm${i===0?' primary':''}" data-o="${esc(o)}" onclick="ordDecide(this.dataset.o,this)" ${i===0?'title="рекомендация"':''}>${esc(o)}</button>`).join('')}</div>
 <textarea placeholder="Свой ответ или комментарий… (Ctrl+Enter)" onkeydown="if(event.key==='Enter'&&(event.ctrlKey||event.metaKey)){event.preventDefault();ordDecide('',this)}"></textarea>
 <button class="sm" onclick="ordDecide('',this)">Ответить комментарием</button></div>`}
async function ordDecide(answer,el){const box=el.closest('.oq'),id=box.dataset.id,text=box.querySelector('textarea').value||'';if(!answer&&!text.trim()){toast('Напишите ответ');return}
 box.querySelectorAll('button,textarea').forEach(x=>x.disabled=true);
 try{const r=await fetch('/api/decision',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id,answer,text})});const j=await r.json();
  toast(r.ok?'Ответ передан':'Ошибка: '+(j.error||r.status));if(r.ok)load();else box.querySelectorAll('button,textarea').forEach(x=>x.disabled=false)}
 catch(x){toast('Ошибка сети: '+x);box.querySelectorAll('button,textarea').forEach(x=>x.disabled=false)}}
async function sendOrder(e){e.preventDefault();const package_=$('#opkg').value.trim(),text=$('#otext').value.trim();if(!package_)return;
 const b=$('#osend');b.disabled=true;b.innerHTML='<span class="spin"></span>отправляю…';
 try{if(await submitOrder(package_,text,'form',$('#okind').value)){$('#opkg').value='';$('#otext').value='';load()}}
 catch(x){toast('Ошибка сети: '+x)}finally{b.disabled=false;b.textContent='Заказать'}}
$('#otext').addEventListener('keydown',e=>{if(e.key==='Enter'&&(e.ctrlKey||e.metaKey)){e.preventDefault();$('#of').requestSubmit()}});
let PLAN=[];
function renderPlan(){const open=PLAN.filter(p=>p.status==='planned'),done=PLAN.filter(p=>p.status!=='planned').slice(-5).reverse();$('#pn').textContent=' · '+open.length;
 $('#prows').innerHTML=open.concat(done).map(p=>`<tr${p.status!=='planned'?' class="mute"':''}><td>${p.id}</td><td><b>${esc(p.package)}</b></td><td class="txt">${esc(p.text||'')||'<span class="mute">—</span>'}${commentsHtml(p)}${p.status==='planned'?`<div><button class="sm" data-id="${p.id}" onclick="planComment(+this.dataset.id,this)" title="Добавить комментарий к пункту плана (уйдёт в заказ вместе с текстом при «Собрать»)">Прокомментировать</button></div>`:''}</td>
  <td>${p.status==='planned'?`<button class="sm fix" data-id="${p.id}" onclick="planBuild(+this.dataset.id,this)" title="Сделать заказ на сборку из этого пункта: агент начинает работу">Собрать</button> <button class="sm" data-id="${p.id}" onclick="planRemove(+this.dataset.id,this)">Убрать</button>`:`заказ #${esc(p.order)}`}</td>
  <td class="m">${esc(p.user||'')}<br>${esc((p.at||'').slice(0,16).replace('T',' '))}</td></tr>`).join('')||'<tr><td colspan="5" class="mute">План пуст: впишите пакет и комментарий в форму и нажмите «В план».</td></tr>'}
async function planPost(body){const r=await fetch('/api/plan',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});const j=await r.json();if(!r.ok)toast('Ошибка: '+(j.error||r.status));return r.ok&&j}
async function planAdd(){const package_=$('#opkg').value.trim(),text=$('#otext').value.trim();if(!$('#opkg').reportValidity())return;
 if(await planPost({action:'add',package:package_,text})){$('#opkg').value='';$('#otext').value='';toast(package_+' записан в план');load()}}
async function planBuild(id,btn){const p=PLAN.find(x=>x.id===id);if(!p)return;btn.disabled=true;
 const o=await submitOrder(p.package,[p.text||''].concat((p.comments||[]).map(c=>c.text)).filter(Boolean).join('\n\n'),'plan');if(!o){btn.disabled=false;return}await planPost({action:'ordered',id,order:o.id});load()}
async function orderToPlan(id,btn){const o=(DATA.orders||[]).find(x=>x.id===id);if(!o||!await askConfirm(`Перенести заказ #${id} (${o.package}) в план?`+(o.status==='working'||o.status==='attached'?' Работа агента по нему будет снята.':'')))return;btn.disabled=true;
 try{const r=await fetch('/api/order-to-plan',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id})});const j=await r.json();toast(r.ok?o.package+' перенесён в план':'Ошибка: '+(j.error||r.status));if(r.ok)load();else btn.disabled=false}
 catch(x){toast('Ошибка сети: '+x);btn.disabled=false}}
function commentsHtml(x){return (x.comments||[]).map(c=>`<div class="m" title="${esc(c.user||'')}">${esc((c.at||'').slice(0,16).replace('T',' '))}: ${esc(c.text)}</div>`).join('')}
async function orderComment(id,btn){const o=(DATA.orders||[]).find(x=>x.id===id);const text=await askPrompt(`Комментарий к заказу #${id} (${o?o.package:''}):`,'');if(!text||!text.trim())return;btn.disabled=true;
 const r=await fetch('/api/order-comment',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id,text})});const j=await r.json();toast(r.ok?'Комментарий к заказу #'+id+' записан':'Ошибка: '+(j.error||r.status));load()}
async function planComment(id,btn){const p=PLAN.find(x=>x.id===id);const text=await askPrompt(`Комментарий к пункту плана #${id} (${p?p.package:''}):`,'');if(!text||!text.trim())return;btn.disabled=true;
 if(await planPost({action:'comment',id,text}))toast('Комментарий записан');load()}
async function planRemove(id,btn){const p=PLAN.find(x=>x.id===id);if(!p||!await askConfirm('Убрать '+p.package+' из плана?'))return;btn.disabled=true;if(await planPost({action:'remove',id}))load();else btn.disabled=false}
async function load(){const [r,q]=await Promise.all([fetch('/api/orders'),fetch('/api/plan')]);DATA=await r.json();PLAN=(await q.json()).plan||[];render();renderPlan()}
""" + js_blocks(BRANCH_PAGE, ("let WHO=", "async function checkAuth")) + r"""
checkAuth();$('#refresh').onclick=async e=>{const b=e.currentTarget;b.disabled=true;b.innerHTML='<span class="spin"></span>обновляю…';try{await load();toast('Обновлено',2500)}catch(x){toast('Ошибка: '+x)}finally{b.disabled=false;b.textContent='Обновить'}};
load();setInterval(load,30000);
</script></body></html>"""

# deferred jobs (bin/board_deferred.py): the form and the list
DEFERRED_PAGE = PAGE[:PAGE.index('</style>')].replace('<title>Задачи на проверку</title>', '<title>Отложенные</title>') + r"""
.ord td{vertical-align:top;font-size:14px}.ord .txt{white-space:pre-wrap}.ord .m{color:var(--mute);font-size:12px}
.orderform{margin:0 0 18px;padding:12px;border:1px solid var(--line);border-radius:10px;background:var(--card);display:grid;gap:8px;max-width:760px}
.orderform input,.orderform textarea,.orderform select{font:inherit;padding:7px 10px;border:1px solid var(--line);border-radius:8px;background:var(--bg);color:var(--ink)}
.orderform textarea{min-height:70px}.orderform .actions{display:flex;gap:10px;align-items:center}.orderform .row{display:flex;gap:10px;flex-wrap:wrap;align-items:center}
.orderform [hidden]{display:none!important}main>h2{font-size:18px;margin:10px 0 6px}
.st-waiting{color:var(--warn)}.st-firing{color:var(--accent)}.st-done{color:var(--ok)}.st-failed{color:var(--bad)}.st-cancelled{color:var(--mute)}
dialog#ask{width:min(760px,96vw)}body.noauth .orderform{opacity:.45;pointer-events:none}
</style></head><body><main>
@@NAV /deferred Перечитать список отложенных заданий@@
<header><h1>Отложенные<span id="n"></span></h1></header>
<form class="orderform" id="df" onsubmit="sendDeferred(event)">
<div class="row"><label for="ddue"><b>Когда</b></label><input id="ddue" type="datetime-local" required>
<label for="dkind"><b>Что сделать</b></label><select id="dkind" onchange="kindChanged()"><option value="question">Вопрос в «Требуется решение»</option><option value="order">Заказ (сборка или проверка)</option><option value="event">Событие основной сессии</option></select></div>
<div class="row" id="dorder" hidden><label for="dpkg">Пакет</label><input id="dpkg" pattern="[A-Za-z0-9_.+\-]+" autocomplete="off"><select id="dokind"><option value="check-order">Проверка / исследование</option><option value="build-order">Сборка / обновление</option></select></div>
<label for="dtitle"><b>Заголовок</b></label><input id="dtitle" maxlength="300" placeholder="коротко: о чём">
<label for="dtext"><b>Текст</b> <span class="mute">— что проверить или сделать; для заказа — комментарий или вопрос</span></label><textarea id="dtext"></textarea>
<div id="dopts"><label for="doptions">Варианты ответа <span class="mute">— по одному в строке; первый — рекомендуемый</span></label><textarea id="doptions" style="min-height:48px"></textarea></div>
<div class="actions"><span class="mute">В срок доска выполнит задание один раз (проверка раз в минуту; остановленная доска — при запуске).</span><span class="spacer"></span><button type="submit">Отложить</button></div></form>
<h2>Задания</h2>
<table class="ord"><thead><tr><th>#</th><th>Срок</th><th>Что</th><th>Текст</th><th>Состояние</th><th>Кто, когда</th></tr></thead><tbody id="rows"><tr><td colspan="6" class="mute"><span class="spin"></span> загрузка…</td></tr></tbody></table>
</main><dialog id="ask"><form method="dialog"><div class="q chk" style="white-space:pre-wrap;margin:0 0 10px"></div><textarea class="a" style="width:100%;min-height:60px"></textarea><div class="actions" style="margin-top:12px"></div></form></dialog>
<div id="toast"></div>
<script>
""" + js_blocks(BRANCH_PAGE, ('const $=', 'const TASKURL', 'function toast', 'function ask(', 'const askConfirm', 'document.addEventListener')) + r"""
const DKIND={question:'вопрос',order:'заказ',event:'событие сессии'};let DATA={jobs:[],meaning:{}};
function local(iso){if(!iso)return '';const d=new Date(iso);return isNaN(d)?iso:d.toLocaleString('ru-RU',{dateStyle:'short',timeStyle:'short'})}
function kindChanged(){const k=$('#dkind').value;$('#dorder').hidden=k!=='order';$('#dopts').hidden=k!=='question';$('#dpkg').required=k==='order'}
function what(x){return x.action==='order'?`${x.kind==='check-order'?'проверка':'сборка'} <b>${esc(x.package||'')}</b>`:esc(DKIND[x.action]||x.action)}
function outcome(x){const r=x.result||{};return (x.error?`<div class="m">${esc(x.error)}</div>`:'')+(r.decision?`<div class="m"><a href="/#decisions">вопрос ${esc(r.decision)}</a></div>`:'')+(r.order?`<div class="m"><a href="/orders#order-${parseInt(r.order,10)}">заказ #${parseInt(r.order,10)}</a> ${esc(r.order_status||'')}</div>`:'')+(r.event?`<div class="m">событие ${esc(r.event)}</div>`:'')}
function render(){const rows=DATA.jobs||[];const open=rows.filter(x=>x.status==='waiting'||x.status==='firing').length;$('#n').textContent=open?` · ждут: ${open}`:'';
 $('#rows').innerHTML=rows.map(x=>`<tr id="deferred-${x.id}"><td>${x.id}</td><td>${esc(local(x.due))}</td><td>${what(x)}</td>
  <td class="txt"><b>${esc(x.title||'')}</b>${x.text?'<div>'+esc(x.text)+'</div>':''}${(x.options||[]).length?'<div class="m">варианты: '+x.options.map(esc).join(' · ')+'</div>':''}</td>
  <td><span class="st-${esc(x.status)}">${esc((DATA.meaning||{})[x.status]||x.status)}</span>${x.fired_at?'<div class="m">'+esc(local(x.fired_at))+'</div>':''}${outcome(x)}${x.status==='waiting'?` <button class="sm" data-id="${x.id}" onclick="cancelDeferred(+this.dataset.id,this)">Отменить</button>`:''}</td>
  <td class="m">${esc(x.user||x.source||'')}<br>${esc(local(x.at))}</td></tr>`).join('')||'<tr><td colspan="6" class="mute">Отложенных заданий нет.</td></tr>'}
async function post(body){const r=await fetch('/api/deferred',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});const j=await r.json().catch(()=>({}));if(!r.ok)toast('Ошибка: '+(j.error||r.status));return r.ok&&j}
async function sendDeferred(e){e.preventDefault();const k=$('#dkind').value;const due=new Date($('#ddue').value);if(isNaN(due)){toast('Нужен срок');return}
 const j=await post({action:'add',due:due.toISOString(),kind:k,title:$('#dtitle').value.trim(),text:$('#dtext').value.trim(),package:$('#dpkg').value.trim(),order_kind:$('#dokind').value,options:$('#doptions').value.split('\n').map(s=>s.trim()).filter(Boolean),source:'form'});
 if(j){toast(`Отложено #${j.id} до ${local(j.due)}`);['#dtitle','#dtext','#dpkg','#doptions'].forEach(s=>$(s).value='');load()}}
async function cancelDeferred(id,btn){const x=(DATA.jobs||[]).find(j=>j.id===id);if(!x||!await askConfirm(`Отменить отложенное задание #${id} «${x.title}»?`))return;btn.disabled=true;if(await post({action:'cancel',id}))load();else btn.disabled=false}
async function load(){const r=await fetch('/api/deferred');DATA=await r.json();render()}
""" + js_blocks(BRANCH_PAGE, ("let WHO=", "async function checkAuth")) + r"""
checkAuth();kindChanged();$('#refresh').onclick=async e=>{const b=e.currentTarget;b.disabled=true;b.innerHTML='<span class="spin"></span>обновляю…';try{await load();toast('Обновлено',2500)}catch(x){toast('Ошибка: '+x)}finally{b.disabled=false;b.textContent='Обновить'}};
load();setInterval(load,30000);
</script></body></html>"""

QUEUE_PAGE = PAGE[:PAGE.index('</style>')].replace('<title>Задачи на проверку</title>', '<title>Очередь girar</title>') + r"""
.q{width:100%}.q td{vertical-align:top;font-size:14px}.q .bg td{border-top:2px solid var(--line)}.q td.pg{width:120px;min-width:90px}.q td.pg .bar{display:block;width:100%;min-width:80px;margin-top:6px}.q td.tm{white-space:nowrap}.q td.qd{max-width:300px}.q .br{font-weight:600;white-space:nowrap}.q .m{color:var(--mute);font-size:12px}
.q .run{display:flex;flex-wrap:wrap;align-items:center;gap:4px 6px;margin:0 0 4px}.q .bar{width:110px;height:7px;border-radius:4px;background:var(--line);overflow:hidden;display:inline-block}
.q .bar i{display:block;height:100%;background:var(--accent)}.q .bar.over i{background:var(--warn)}
.q .chip{display:inline-block;margin:0 4px 3px 0;padding:1px 7px;border-radius:999px;border:1px solid var(--line);font-size:12px;white-space:nowrap}
.q .chip.mine{border-color:var(--accent)}.chip .pk{color:var(--mute);margin-left:5px;display:inline-block;max-width:190px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;vertical-align:bottom}.q .chip{max-width:100%;overflow:hidden;text-overflow:ellipsis}.chip.pp{border-style:dashed;background:var(--l2);color:var(--mute)}.chip.pp.mine{border-color:var(--accent)}.q .free{white-space:nowrap}.q .idle{color:var(--mute)}
</style></head><body><main>
@@NAV /queue Перечитать очередь girar@@
<header><h1>Очередь girar<span id="n"></span></h1><span class="spacer"></span><label class="mute" title="Показывать и ветки, где сейчас ничего не собирается и нет очереди"><input type="checkbox" id="all"> все ветки</label></header>
<p class="mute" style="margin-top:0;margin-bottom:10px">Сборки и очередь всех пользователей по веткам (taskoteka, раз в минуту). Оценки — по медиане времени сборки
в ветке на подзадачу (последние сборки, <a href="#" onclick="showStats();return false">статистика</a>); ветка собирает несколько задач сразу — «слоты».
«В очереди» — задачи AWAITING/PENDING: готовы и ждут свободного слота сборочницы. «Отложено» — POSTPONED (пунктир): в очередь сборки ещё не встали,
ждут завершения задач, от которых зависят (gita deps), и на время освобождения ветки не влияют.</p>
<form id="pkf" style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin:0 0 10px"><input id="pkn" type="search" title="Имя исходного пакета: задачи girar всех пользователей с его сборкой, копированием или удалением, и наша работа над ним на доске" placeholder="пакет: что на него стоит…" autocomplete="off" style="padding:6px 10px;border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--ink);font:inherit;font-size:14px;width:280px"><button title="Найти задачи girar и работу на доске по этому пакету">Найти</button><label class="mute" title="Показать и завершённые задачи (DONE, DELETED) и FAILED старше двух недель; taskoteka помнит только недавние DONE"><input type="checkbox" id="pka"> с историей (DONE, старые FAILED)</label></form>
<div id="pkr" style="margin:0 0 14px"></div>
<table class="q"><thead><tr><th title="Репозиторий girar; ниже — сколько задач он собирает одновременно (слоты) и медиана времени сборки">Ветка</th><th title="Задачи, которые сборочница собирает сейчас (BUILDING, COMMITTING…): номер, владелец, пакеты; подсказка на задаче — состояние, подзадачи, сообщение">Собирается</th><th title="Доля прошедшего времени от ожидаемого; оранжевая — сборка идёт дольше обычного">Ход</th><th title="Сколько задача уже собирается / сколько обычно занимает такая сборка (медиана ветки на подзадачу × число подзадач)">Прошло / обычно</th><th title="AWAITING/PENDING: готовы и ждут свободного слота; «~N мин» — когда задача, по оценке, начнёт собираться">В очереди</th><th title="POSTPONED: ждут задач, от которых зависят (gita deps), в очередь сборки ещё не встали">Отложено</th><th title="Когда ветка, по оценке, соберёт всё текущее и очередь; «слот» — когда освободится первое место для новой задачи">Освободится</th></tr></thead>
<tbody id="rows"><tr><td colspan="7" class="mute"><span class="spin"></span> очередь girar…</td></tr></tbody></table>
<dialog id="ask"><form method="dialog"><div class="q" style="white-space:pre-wrap;margin:0 0 10px"></div><textarea class="a" style="display:none"></textarea><menu style="display:flex;gap:8px;justify-content:flex-end;padding:0;margin:0"><button value="cancel" class="no">Закрыть</button><button value="ok" class="primary" style="display:none">OK</button></menu></form></dialog>
<script>
""" + js_blocks(BRANCH_PAGE, ('const $=', 'const TASKURL', 'function toast', 'function ask(', 'const askConfirm', 'document.addEventListener')) + r"""
let DATA={repos:[]},ALL=false;try{ALL=localStorage.getItem('rbQueueAll')==='1'}catch(e){}
function hm(s){if(s==null)return '?';s=Math.round(s);if(s<90)return s+' с';if(s<5400)return Math.round(s/60)+' мин';return Math.floor(s/3600)+' ч '+String(Math.floor(s%3600/60)).padStart(2,'0')+' мин'}
function chip(t,txt,cls){const me=t.owner===ME,p=t.packages||[];
 const pk=p.length?`<span class="pk">${esc(p.slice(0,2).join(', '))}${p.length>2?' +'+(p.length-2):''}</span>`:'';
 return `<a class="chip${me?' mine':''}${cls?' '+cls:''}" href="${TASKURL}${parseInt(t.task,10)}/" target="_blank" title="${esc((t.owner||'')+' · '+t.state+' · подзадач '+t.subtasks+(t.depends&&t.depends.length?' · ждёт #'+t.depends.join(', #'):'')+(t.message?' · '+t.message:'')+(p.length?'\n'+p.join('\n'):''))}">#${parseInt(t.task,10)} ${esc(t.owner||'')}${txt?' · '+txt:''}${pk}</a>`}
function render(){const list=(DATA.repos||[]).filter(r=>ALL||r.active.length||r.queued.length||(r.postponed_tasks||[]).length);$('#n').textContent=' · '+(DATA.at||'');
 // one row per building task; the branch, its queue and when it frees span the branch's rows
 $('#rows').innerHTML=list.length?list.map(r=>{const st=r.stat,n=Math.max(1,r.active.length),rs=n>1?` rowspan="${n}"`:'';
  const qs=r.queued.map(t=>chip(t,t.starts_in!=null?'<span title="оценка: начнёт собираться через '+hm(t.starts_in)+'">~'+hm(t.starts_in)+'</span>':'')).join(' ')||'<span class="idle" title="нет таких задач">—</span>';
  const head=`<td class="br"${rs}>${esc(r.repo)}<div class="m" title="слоты — сколько задач ветка собирает одновременно; медиана — типичное время сборки задачи в этой ветке${st?' (по '+st.builds+' последним сборкам)':''}">слотов ${r.slots||1}${st?' · медиана '+hm(st.median):''}</div></td>`;
  const tail=`<td class="qd"${rs}>${r.queued.length?'<b>'+r.queued.length+'</b> ':''}${qs}</td><td class="qd"${rs}>${(r.postponed_tasks||[]).length?'<b>'+r.postponed_tasks.length+'</b> '+r.postponed_tasks.map(t=>chip(t,'','pp')).join(' '):r.postponed?'<b title="отложенных задач (список недоступен)">'+r.postponed+'</b>':'<span class="idle" title="нет таких задач">—</span>'}</td>
   <td class="free tm"${rs}>${r.active.length||r.queued.length?(r.free_in!=null?'~'+hm(r.free_in):'?'):'<span class="idle" title="ничего не собирается и очереди нет">сейчас</span>'}${r.queued.length&&r.slot_free_in!=null?'<div class="m" title="когда освободится первое место для следующей задачи из очереди">слот — ~'+hm(r.slot_free_in)+'</div>':''}</td>`;
  const run=t=>{const p=t.expected?Math.min(100,Math.round(100*t.elapsed/t.expected)):0,over=t.expected&&t.elapsed>t.expected;
   return `<td>${chip(t)}</td><td class="pg"><span class="bar${over?' over':''}" title="прошло ${hm(t.elapsed)} из ~${hm(t.expected)}"><i style="width:${p}%"></i></span></td><td class="tm">${hm(t.elapsed)}${t.expected?' / ~'+hm(t.expected):''}${over?'<div class="m" title="прошло больше ожидаемого: большая сборка, тесты или зависание">дольше обычного</div>':''}</td>`};
  if(!r.active.length)return `<tr class="bg">${head}<td colspan="3"><span class="idle" title="сборочница ветки сейчас ничего не собирает">свободна</span></td>${tail}</tr>`;
  return r.active.map((t,i)=>`<tr${i?'':' class="bg"'}>${i?'':head}${run(t)}${i?'':tail}</tr>`).join('')}).join('')
  :'<tr><td colspan="7" class="mute">Очередь пуста: ничего не собирается.</td></tr>'}
async function pkgQueue(e){if(e)e.preventDefault();const n=$('#pkn').value.trim();if(!n){$('#pkr').innerHTML='';history.replaceState(null,'',location.pathname);return}
 history.replaceState(null,'','#pkg='+encodeURIComponent(n));$('#pkr').innerHTML='<span class="spin"></span> ищу задачи с '+esc(n)+'…';
 let d;try{const r=await fetch('/api/package-queue?name='+encodeURIComponent(n)+($('#pka').checked?'&all=1':''));d=await r.json()}catch(x){d={error:String(x)}}
 const g=d.girar||[],b=[...(d.board||[]).map(x=>'доска: '+x),...(d.queued_jobs||[]).map(x=>'в очереди агентов: '+x)];
 $('#pkr').innerHTML=d.error&&!g.length&&!b.length?'<span class="mute">Ошибка: '+esc(d.error)+'</span>'
  :(!g.length&&!b.length?'<span class="mute">На '+esc(n)+' ничего не стоит.</span>'
  :(g.length?'<table class="q"><thead><tr><th title="Задача girar; ссылка открывает её страницу">Задача</th><th title="Состояние задачи; try — номер попытки сборки, test-only — без коммита в репозиторий">Состояние</th><th title="Репозиторий, в который собирается задача">Ветка</th><th title="Кто создал задачу">Владелец</th><th title="Число подзадач; отмечены не обычные сборки: copy, del, rebuild">Подзадачи</th><th title="Последнее изменение задачи">Время</th><th title="Сообщение задачи (gita run -m)">Сообщение</th></tr></thead><tbody>'
   +g.map(t=>`<tr><td><a class="chip${t.owner===ME?' mine':''}" href="${TASKURL}${parseInt(t.task,10)}/" target="_blank">#${parseInt(t.task,10)}</a></td><td>${esc(t.state)}${t.test_only?' <span class="m" title="тестовая сборка: после успеха не попадёт в репозиторий без коммита">test-only</span>':''}<div class="m" title="номер попытки сборки задачи">try ${esc(String(t.try||''))}</div></td><td class="br">${esc(t.repo)}</td><td>${esc(t.owner||'')}</td><td>${t.subtasks}${(t.kinds||[]).filter(k=>!['repo','srpm','build'].includes(k)).map(k=>' <span class="m">'+esc(k)+'</span>').join('')}</td><td class="tm">${esc((t.time||'').slice(0,16).replace('T',' '))}</td><td class="m">${esc(t.message||'')}</td></tr>`).join('')+'</tbody></table>':'')
   +(b.length?'<div style="margin-top:6px">'+b.map(x=>'<div>'+esc(x)+'</div>').join('')+'</div>':''))}
$('#pkf').onsubmit=pkgQueue;$('#pka').onchange=()=>$('#pkn').value.trim()&&pkgQueue();
if(location.hash.startsWith('#pkg=')){$('#pkn').value=decodeURIComponent(location.hash.slice(5));setTimeout(pkgQueue)}
async function showStats(){const r=await fetch('/api/girar-queue-stats');const s=await r.json();
 showInfo(Object.entries(s).sort((a,b)=>b[1].builds-a[1].builds).map(([k,v])=>`${k}: ${v.builds} сборок · медиана ${hm(v.median)} · на подзадачу ${hm(v.per_subtask)} · p90 ${hm(v.p90)}${v.median_wait!=null?' · ожидание '+hm(v.median_wait):''}`).join('\n')||'статистики пока нет')}
async function load(){const r=await fetch('/api/girar-queue');DATA=await r.json();render()}
$('#all').checked=ALL;$('#all').onchange=e=>{ALL=e.target.checked;try{localStorage.setItem('rbQueueAll',ALL?'1':'0')}catch(x){}render()};
""" + js_blocks(BRANCH_PAGE, ("let WHO=", "async function checkAuth")) + r"""
const ME=""" + json.dumps(settings.gitery_user()) + r""";
checkAuth();$('#refresh').onclick=async e=>{const b=e.currentTarget;b.disabled=true;b.innerHTML='<span class="spin"></span>обновляю…';try{await load();toast('Обновлено',2500)}catch(x){toast('Ошибка: '+x)}finally{b.disabled=false;b.textContent='Обновить'}};
load();setInterval(load,60000);
</script></body></html>"""


ARCHIVE_PAGE = PAGE[:PAGE.index('</style>')].replace('<title>Задачи на проверку</title>', '<title>Архив задач</title>') + r"""
#af{padding:6px 10px;border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--ink);font:inherit;font-size:14px;width:280px}
.arch td{vertical-align:top}.arch .upstream,.arch .bugs{margin:6px 0 0}.arch tr{scroll-margin-top:calc(var(--tb,64px) + 12px)}
#more{margin:10px 0}
dialog#ask{width:min(760px,96vw)}
</style></head><body><main>
@@NAV /archive Перечитать архив (карточки, итоги задач в girar)@@
<header><h1>Архив задач<span id="n"></span></h1><span class="spacer"></span><input id="af" type="search" placeholder="отбор: пакет или номер задачи…" autocomplete="off"></header>
<p class="mute">Карточки задач, которых больше нет в girar: ушли в Sisyphus (DONE) или удалены. Новые сверху. Исправления для апстрима остаются при карточке; всё, что ещё не отправлено, — на странице <a href="/prs#upstream">«Мои PR»</a>.</p>
<h2>Решённые задачи<span id="na"></span></h2>
<table class="tt arch"><colgroup><col class="ct"><col><col class="cs"></colgroup><thead><tr><th>Задача</th><th>Пакеты, исправления для апстрима, баги</th><th>Итог</th></tr></thead>
<tbody id="rows"><tr><td colspan="3" class="mute"><span class="spin"></span> загрузка…</td></tr></tbody></table>
<div id="more"></div>
</main><dialog id="ask"><form method="dialog"><div class="q chk" style="white-space:pre-wrap;margin:0 0 10px"></div><textarea class="a" style="width:100%;min-height:60px"></textarea><div class="actions" style="margin-top:12px"></div></form></dialog>
<dialog id="hist"><h3 style="margin:0 0 8px" id="htitle"></h3><div id="htext" class="hmd"></div><div id="hdiff"></div><div class="actions"><span class="spacer"></span><button onclick="hist.close()" title="Закрыть окно">Закрыть</button></div></dialog>
<div id="toast"></div>
<script>
""" + js_blocks(BRANCH_PAGE, ('const $=', 'const TASKURL', 'function toast', 'function ask(', 'const askConfirm', 'document.addEventListener')) + r"""
""" + js_blocks(PAGE, ('const LV=', 'function branchBadge', 'function upstreamHtml', 'async function upstreamAct', 'function plural',
                       'function taskA', 'function pkgEntry', 'function pkgsHead', 'function pkgsDel', 'const HX=', 'async function showHist')) + r"""
const GIRAR='https://git.altlinux.org/tasks/';
let DATA=null,AF='',LIMIT=100,JUMPED=false,TIMER=null;try{AF=localStorage.getItem('rbArchFilter')||''}catch(e){}
const target=()=>location.hash.startsWith('#card-')?parseInt(location.hash.slice(6),10):0;
function amatch(c,f){return !f||[String(c.task),...(c.packages||[]),...(c.history||[]),...(c.upstream||[]).map(u=>(u.title||'')+' '+(u.project||''))].join(' ').toLowerCase().includes(f)}
function histLinks(h){return (h||[]).map(n=>`<a href="#" onclick="showHist('${esc(n)}');return false" title="история сборки пакета">${h.length>1?esc(n):'история'}</a>`).join(', ')}
function finalHtml(c){const f=c.final;
 if(!f)return DATA.known?'<span class="mute"><span class="spin"></span> узнаю итог в girar…</span>':'<span class="mute">—</span>';
 return (f.state==='DONE'?'<span class="st TESTED" title="задача собрана в репозиторий">DONE</span>':'<span class="st" title="задачи нет в girar: удалена">удалена</span>')
  +(f.date?` <span class="mute">${esc(f.date.replace('T',' '))}</span>`:'')
  +(c.group?`<div class="mute">вошла в групповой коммит ${taskA(parseInt(c.group,10))}</div>`:'')}
function closesHtml(c){const b=c.closes||[];return b.length?`<div class="bugs"><b>Закрыты баги:</b> ${b.map(x=>`<a href="https://bugzilla.altlinux.org/${x}" target="_blank">#${x}</a>`).join(', ')}</div>`:''}
function row(c){const t=parseInt(c.task,10),h=c.history||[],p=c.packages||[];
 return `<tr id="card-${t}"${target()===t?' class="hl"':''}><td>${taskA(t)}${branchBadge((c.final||{}).branch)}<br><a class="mute" href="${GIRAR}${t}/logs/" target="_blank">логи</a></td>
  <td><details class="cmd" data-k="${t}"><summary>${pkgsHead(c)}${c.level?` <span class="badge lv-${esc(c.level)}">${esc(LV[c.level]||c.level)}</span>`:''}</summary><div class="comment">${esc(c.comment||'')}</div>${p.length>3?'<div class="mute">'+p.map(esc).join('<br>')+'</div>':''}${h.length>1?'<div class="mute">история: '+histLinks(h)+'</div>':''}</details>${h.length===1?histLinks(h):''}${upstreamHtml(c)}${closesHtml(c)}</td>
  <td>${finalHtml(c)}</td></tr>`}
function render(){if(!DATA)return;const f=AF.trim().toLowerCase(),all=DATA.cards||[],list=all.filter(c=>amatch(c,f));
 const k=list.findIndex(c=>parseInt(c.task,10)===target()),shown=list.slice(0,Math.max(LIMIT,k+1));
 const open=new Set([...document.querySelectorAll('#rows details[open]')].map(d=>d.dataset.k));
 $('#na').textContent=' · '+(f?list.length+' из ':'')+all.length;$('#n').textContent=' · '+all.length;
 $('#rows').innerHTML=shown.length?shown.map(row).join(''):`<tr><td colspan="3" class="mute">${DATA.known?(f?'Ничего не найдено по «'+esc(AF)+'».':'Архив пуст.'):'Список задач girar недоступен'+(DATA.error?': '+esc(DATA.error):'')+' — архив покажется, когда он загрузится.'}</td></tr>`;
 document.querySelectorAll('#rows details').forEach(d=>{if(open.has(d.dataset.k))d.open=true});
 $('#more').innerHTML=list.length>shown.length?`<button onclick="LIMIT+=100;render()">ещё… (показано ${shown.length} из ${list.length})</button>`:'';
 const t=target();if(t&&!JUMPED){const el=document.getElementById('card-'+t);if(el){JUMPED=true;el.scrollIntoView({block:'center'})}}}
// a card of this page: show it even if the filter or the limit hides it, mark it
function jumpTo(t){const el0=document.getElementById('card-'+t);if(!el0&&AF){AF='';$('#af').value=''}history.replaceState(null,'','#card-'+t);JUMPED=false;render();
 const el=document.getElementById('card-'+t);if(el){el.classList.add('hl');el.scrollIntoView({behavior:'smooth',block:'center'})}return false}
async function load(){const r=await fetch('/api/archive');DATA=await r.json();$('#upd').textContent='обновлено '+(DATA.updated||'')+(DATA.error?' · ошибка получения задач: '+DATA.error:'');render();
 clearTimeout(TIMER);if(DATA.known&&(DATA.cards||[]).some(c=>!c.final))TIMER=setTimeout(load,5000)}  // results of girar arrive in the background
$('#af').value=AF;$('#af').oninput=e=>{AF=e.target.value;try{localStorage.setItem('rbArchFilter',AF)}catch(x){}render()};
addEventListener('hashchange',()=>{JUMPED=false;render()});
""" + js_blocks(BRANCH_PAGE, ("let WHO=", "async function checkAuth")) + r"""
checkAuth();$('#refresh').onclick=async e=>{const b=e.currentTarget;b.disabled=true;b.innerHTML='<span class="spin"></span>обновляю…';try{await load();toast('Обновлено',2500)}catch(x){toast('Ошибка: '+x)}finally{b.disabled=false;b.textContent='Обновить'}};
load();setInterval(load,60000);
</script></body></html>"""


TESTS_PAGE = PAGE[:PAGE.index('</style>')].replace('<title>Задачи на проверку</title>', '<title>Журнал тестов</title>') + r"""
#tff{padding:6px 10px;border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--ink);font:inherit;font-size:14px;width:260px}
.tf td{vertical-align:top}.tf tr{scroll-margin-top:calc(var(--tb,64px) + 12px)}.tf .txt{white-space:pre-wrap}
.kinds{display:flex;flex-wrap:wrap;gap:6px;margin:8px 0}.kinds button.on{background:var(--ink);color:var(--card)}
.stats{display:flex;flex-wrap:wrap;gap:10px;margin:8px 0 14px}.stat{border:1px solid var(--line);border-radius:10px;padding:8px 12px;background:var(--card);min-width:150px}
.stat b{display:block;font-size:22px}.stat .mute{font-size:13px}.cov td{vertical-align:top}
</style></head><body><main>
@@NAV /tests Перечитать журнал тестов@@
<header><h1>Журнал тестов<span id="n"></span></h1><span class="spacer"></span><input id="tff" type="search" placeholder="отбор: пакет, задача, баг, текст…" autocomplete="off"></header>
<p class="mute" style="margin-top:0">Случаи, когда специфический тест пакета (tests/service/, tests/gui/, tests/smoke/ в packboat-stapel) воспроизвёл баг из Bugzilla или нашёл ошибку. Записи делают агенты: <code>"$STAPEL_DIR"/bin/test-findings.py add</code> (packboat-stapel docs/package-testing.md).</p>
<section id="stats"></section>
<div class="kinds" id="kinds"></div>
<table class="tt tf"><thead><tr><th>№</th><th>Пакет, задача</th><th>Тест</th><th>Что нашёл</th></tr></thead>
<tbody id="rows"><tr><td colspan="4" class="mute"><span class="spin"></span> загрузка…</td></tr></tbody></table>
<h2 id="coverage">Покрытие текущих карточек<span id="nc"></span></h2>
<p class="mute" style="margin-top:0">Пакеты задач на доске (в girar): есть ли у пакета свой тест или только общий smoke. Без своего теста <code>rpmbs -u</code> блокируется хуком.</p>
<section id="cov"></section>
</main>
<script>
const $=s=>document.querySelector(s);const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));const escUrl=u=>esc(/^\s*(https?:\/\/|\/(?!\/)|#)/i.test(String(u??''))?u:'#');
const TASKURL='https://git.altlinux.org/tasks/',BUG='https://bugzilla.altlinux.org/';
const TK={service:'сервис',gui:'GUI',smoke:'smoke',hw:'железо',generic:'общий smoke',other:'другой'};
let D=null,KIND='',JUMPED=false;
const target=()=>location.hash.startsWith('#tf-')?parseInt(location.hash.slice(4),10):0;
function stat(v,t,h){return `<div class="stat"${h?` title="${esc(h)}"`:''}><b>${v}</b><span class="mute">${t}</span></div>`}
function line(o,names){return Object.entries(o||{}).map(([k,v])=>`${esc((names||{})[k]||k||'—')} ${v}`).join(' · ')||'—'}
function renderStats(){const s=D.stats||{};
 $('#stats').innerHTML='<div class="stats">'+stat(s.total||0,'записей')+stat(s.bugs_reproduced||0,'багов Bugzilla воспроизведено','разные номера багов с типом «воспроизвёл баг»')
  +stat(s.errors_found||0,'ошибок найдено','нашёл ошибку, регрессия, ошибка сборки пакета')+stat(s.packages||0,'пакетов')+'</div>'
  +`<div class="mute">по типу: ${line(s.by_kind,D.kinds)}<br>по виду теста: ${line(s.by_test,TK)}<br>по месяцам: ${line(s.by_month)}</div>`;
 const k=s.by_kind||{};$('#kinds').innerHTML=[['','все · '+(s.total||0)],...Object.entries(D.kinds||{}).map(([x,t])=>[x,t+' · '+(k[x]||0)])]
  .map(([x,t])=>`<button class="sm${KIND===x?' on':''}" onclick="KIND='${x}';render()">${esc(t)}</button>`).join('')}
function card(e){const t=parseInt(e.task,10);if(!t)return '';
 return e.where==='archive'?`<a href="/archive#card-${t}" title="карточка в архиве">#${t}</a> <span class="mute">архив</span>`
  :e.where==='review'?`<a href="/review#card-${t}" title="карточка задачи">#${t}</a>`:`<a href="${TASKURL}${t}/" target="_blank" title="задача в girar (карточки нет)">#${t}</a>`}
function row(e){const id=parseInt(e.id,10),t=e.test==='generic'?'общий smoke':`<a href="/docker-test/${encodeURIComponent(e.package)}" target="_blank" title="описание теста">${esc(e.test)}</a>`;
 return `<tr id="tf-${id}"${target()===id?' class="hl"':''}><td>#${id}<br><span class="mute">${esc((e.at||'').slice(0,10))}</span></td>
  <td><b>${esc(e.package)}</b> <a class="mute" href="/history/${encodeURIComponent(e.package)}" target="_blank">история</a><br>${card(e)}</td>
  <td><span class="badge">${esc(TK[e.test_kind]||e.test_kind||'')}</span><br><span class="mute">${t}</span></td>
  <td><span class="badge">${esc((D.kinds||{})[e.kind]||e.kind)}</span>${e.bug?` <a href="${BUG}${parseInt(e.bug,10)}" target="_blank">баг #${parseInt(e.bug,10)}</a>`:''}${e.upstream?` · <a href="${escUrl(e.upstream)}" target="_blank">апстрим</a>`:''}<div class="txt">${esc(e.text||'')}</div><div class="mute">${esc(e.by||'')}</div></td></tr>`}
function renderCov(){const c=D.coverage||[],has=c.filter(x=>x.kind),no=c.filter(x=>!x.kind),by={};has.forEach(x=>by[x.kind]=(by[x.kind]||0)+1);
 $('#nc').textContent=' · '+has.length+' из '+c.length;
 const li=x=>`<a href="/review#card-${parseInt(x.task,10)}">${esc(x.package)}</a>`;
 $('#cov').innerHTML=c.length?`<table class="tt cov"><tbody><tr><th>Свой тест · ${has.length}</th><td>${line(by,TK)}<div class="mute">${has.map(x=>li(x)+' <span class="mute">'+esc(TK[x.kind])+(x.ran&&x.ran!==x.kind?', прогнан '+esc(TK[x.ran]||x.ran):'')+'</span>').join(', ')}</div></td></tr>
  <tr><th class="${no.length?'bad':''}">Только общий smoke · ${no.length}</th><td>${no.length?no.map(li).join(', '):'нет'}</td></tr></tbody></table>`:'<p class="mute">Карточек задач в girar нет'+(D.error?' (ошибка списка задач: '+esc(D.error)+')':'')+'.</p>'}
function render(){if(!D)return;renderStats();renderCov();const f=$('#tff').value.trim().toLowerCase(),all=D.entries||[];
 const list=all.filter(e=>(!KIND||e.kind===KIND)&&(!f||JSON.stringify(e).toLowerCase().includes(f)));
 $('#n').textContent=' · '+all.length;
 $('#rows').innerHTML=list.length?list.map(row).join(''):`<tr><td colspan="4" class="mute">${all.length?'Ничего не найдено.':'Журнал пуст.'}</td></tr>`;
 const t=target();if(t&&!JUMPED){const el=document.getElementById('tf-'+t);if(el){JUMPED=true;el.scrollIntoView({block:'center'})}}}
async function load(){const r=await fetch('/api/tests');D=await r.json();$('#upd').textContent='обновлено '+(D.updated||'');render()}
$('#tff').oninput=render;addEventListener('hashchange',()=>{JUMPED=false;render()});
$('#refresh').onclick=load;load();setInterval(load,60000);
</script></body></html>"""


AGENTS_PAGE = PAGE[:PAGE.index('</style>')].replace('<title>Задачи на проверку</title>', '<title>Журнал агентов</title>') + r"""
.agent-journal-scroll{overflow:auto}.agent-journal td{vertical-align:top;min-width:100px}.agent-journal .task{min-width:260px;max-width:480px;overflow-wrap:anywhere}.agent-journal details{margin-top:6px}.agent-journal ol{padding-left:20px}.agent-journal .paging{display:flex;gap:12px;align-items:center;margin:14px 0}
</style></head><body><main class="agent-journal">
@@NAV /agents Перечитать журнал агентов@@
<header><h1>Журнал агентов</h1></header>
<p class="mute">История запусков: краткое задание и известные сведения об агенте. Кэшированные входные токены входят во входные. Неизвестный расход не считается нулевым.</p>
<div id="journal-status" role="status">Загрузка…</div>
<div class="paging"><button id="journal-prev" disabled>Назад</button><span id="journal-page"></span><button id="journal-next" disabled>Далее</button></div>
<div class="agent-journal-scroll"><table class="tt"><thead><tr><th>Агент / модель</th><th>Задание / события</th><th>Пакеты</th><th>Статус</th><th>Начало / конец / время</th><th>Токены: вход / кэш / выход</th></tr></thead><tbody id="journal-rows"></tbody></table></div>
</main><script src="/agent-journal.js" defer></script></body></html>"""


IGNORED_PAGE = PAGE[:PAGE.index('</style>')].replace('<title>Задачи на проверку</title>', '<title>Не проверять</title>') + r"""
.ig{width:100%;border-collapse:collapse}.ig td{font-size:14px;padding:5px 8px;border-top:1px solid var(--line);vertical-align:top}
.ig td.p{font-weight:600;white-space:nowrap}.addig{display:flex;gap:8px;flex-wrap:wrap;margin:0 0 12px}
.addig input{padding:6px 10px;border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--ink);font:inherit;font-size:14px}
</style></head><body><main>
@@NAV /ignored Перечитать список@@
<header><h1>Не проверять<span id="n"></span></h1><span class="spacer"></span><input id="f" type="search" placeholder="отбор по пакету или причине"></header>
<p class="mute" style="margin-top:0">Пакеты, которые очередь обновлений не проверяет и агенты не берут: не наши (у них свой сопровождающий) или отложенные по решению. «Вернуть» — пакет снова проверяется. Из очереди обновлений сюда добавляет кнопка «Не проверять».</p>
<form class="addig" id="add"><input id="pkg" placeholder="пакет" required pattern="[A-Za-z0-9_.+-]+"><input id="why" placeholder="причина (например: не наш пакет)" size="50"><button>Добавить</button></form>
<table class="ig"><thead><tr><th>Пакет</th><th>Причина</th><th>Версия, которую не берём</th><th></th></tr></thead><tbody id="rows"><tr><td colspan="4" class="mute"><span class="spin"></span> загрузка…</td></tr></tbody></table>
<script>
const $=s=>document.querySelector(s);const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
let P=[];
function render(){const f=$('#f').value.trim().toLowerCase();const rows=P.filter(p=>!f||(p.package+' '+p.reason).toLowerCase().includes(f));
 $('#n').textContent=' · '+rows.length+(f?' из '+P.length:'');
 $('#rows').innerHTML=rows.map(p=>`<tr><td class="p"><a href="/updates#pkg-${esc(p.package)}">${esc(p.package)}</a></td><td>${esc(p.reason||'')}</td><td class="mute">${esc(p.target||'')}</td>`+
  `<td><button data-p="${esc(p.package)}" title="Снова проверять этот пакет в очереди обновлений">Вернуть</button></td></tr>`).join('')||'<tr><td colspan="4" class="mute">пусто</td></tr>'}
async function post(url,body){const r=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
 const j=await r.json().catch(()=>({}));if(!r.ok)alert(j.error||('ошибка '+r.status));return r.ok}
async function load(){const r=await fetch('/api/ignored');P=(await r.json()).packages||[];render()}
$('#rows').onclick=async e=>{const b=e.target.closest('button[data-p]');if(!b)return;b.disabled=true;if(await post('/api/package-unignore',{package:b.dataset.p}))load();else b.disabled=false};
$('#add').onsubmit=async e=>{e.preventDefault();if(await post('/api/package-ignore',{package:$('#pkg').value.trim(),text:$('#why').value.trim()})){$('#pkg').value='';$('#why').value='';load()}};
$('#f').oninput=render;$('#refresh').onclick=load;load();setInterval(load,60000);
</script></main></body></html>"""


EVENTS_PAGE = PAGE[:PAGE.index('</style>')].replace('<title>Задачи на проверку</title>', '<title>Журнал событий доски</title>') + r"""
.ev{width:100%;border-collapse:collapse}.ev td{vertical-align:top;font-size:13px;padding:4px 6px;border-top:1px solid var(--line)}
.ev td.t{white-space:nowrap;color:var(--mute)}.ev td.k{white-space:nowrap;font-weight:600}.ev td.s{word-break:break-word}
.ev tr.new td{background:color-mix(in srgb,var(--warn) 10%,transparent)}.ev .out{color:var(--mute);font-size:12px;white-space:pre-wrap;max-height:6em;overflow:auto}
</style></head><body><main>
@@NAV /events Перечитать журнал событий доски@@
<header><h1>Журнал событий доски<span id="n"></span></h1><span class="spacer"></span><input id="f" type="search" placeholder="отбор: пакет, задача, вид, пользователь, текст…" autocomplete="off" style="min-width:280px"></header>
<p class="mute" style="margin-top:0">Нажатия кнопок, решения и запросы доски. Жёлтым — незавершённые события. Связанное напоминание не означает завершения исходной задачи. Просмотр не отмечает события разобранными. Новые сверху; до 500 записей выбранного статуса.</p>
<label>Статус: <select id="event-status"><option value="all">Все</option><option value="pending">Все незавершённые</option><option value="unprocessed">Не разобраны</option><option value="queued">В очереди</option><option value="reserved">Слот зарезервирован</option><option value="running">Выполняются</option><option value="failed">Ошибки</option><option value="blocked">Заблокированы</option><option value="linked">Связанные записи</option><option value="processed">Обработанные / не требуют разбора</option></select></label><p id="event-summary" role="status"></p>
<table class="ev"><thead><tr><th>№</th><th>Когда (UTC)</th><th>Вид</th><th>Задача</th><th>Кто</th><th>Что</th></tr></thead><tbody id="rows"><tr><td colspan="6" class="mute"><span class="spin"></span> журнал…</td></tr></tbody></table>
<script>
const $=s=>document.querySelector(s);const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));const escUrl=u=>esc(/^\s*(https?:\/\/|\/(?!\/)|#)/i.test(String(u??''))?u:'#');
const eventLabels={unprocessed:'Не разобраны',queued:'В очереди',reserved:'Слот зарезервирован',running:'Выполняются',failed:'Ошибки',blocked:'Заблокированы',linked:'Связанные записи',processed:'Обработаны'};
let E=[],SEEN=0;
const statusFilter=()=>['pending','processed','unprocessed','queued','reserved','running','failed','blocked','linked'].includes(location.hash.slice(1))?location.hash.slice(1):'all';
function preview(p){if(!p)return '';const u=p.usage||{};
 return `<div class="out"><strong>PREVIEW · только предложение · ${esc(p.status)}</strong>`+
 `<br>${p.invalidation_reason?'<strong>Предложение отклонено: '+esc(p.invalidation_reason)+'</strong>':''}`+
 `<br>${esc(p.action||'ожидание маршрутизатора')} · ${esc(p.specialist||'')} · ${esc(p.reason||'')}`+
 `<br><a href="/agents">Задание ${esc(p.job_id)}</a> · вход / кэш / выход: ${esc(u.input_tokens??'?')} / ${esc(u.cached_input_tokens??'?')} / ${esc(u.output_tokens??'?')}`+
 `<br>Снимок ${esc(p.captured)} · ${p.stale?'УСТАРЕЛ: событие изменилось':'текущее состояние и ACL не проверены'}</div>`}
function executionLinks(links){return (links||[]).flatMap(link=>Object.entries(link).map(([key,value])=>{
 const url=key==='line'?'/events#line-'+encodeURIComponent(value):key==='task'?'/review#card-'+encodeURIComponent(value):key==='job'?'/agents':key==='order'?'/updates':null;
 return url?'<a href="'+url+'">'+esc(key)+' '+esc(value)+'</a>':esc(key)+' '+esc(value);
})).join(' · ')}
function blockerLinks(e){const t=e.triage||{};const id=t.decision_id||e.decision_id;const internal=t.status==='internal-repair-pending';
 const repair=t.repair||{};const repairStatus={queued:'в очереди',running:'в работе',waiting:'ожидает проверки',done:'завершено',failed:'ошибка',blocked:'ожидает устранения причины',scheduled:'запланировано','awaiting-coordinator':'ожидает разбора основным агентом'};
 const detail=Object.entries({'Исполнитель':repair.owner==='coordinator'?'основной агент':repair.owner,'Состояние':repairStatus[repair.status]||repair.status,'Причина':repair.reason,'Следующая проверка':repair.next_check?new Date(repair.next_check*1000).toLocaleString():undefined}).filter(([,v])=>v!==undefined&&v!==null&&v!=='').map(([k,v])=>esc(k)+': '+esc(v)).join(' · ');
 const repairInfo=(detail?' · Исправление: '+detail:'')+(repair.job_id?' · <a href="/agent-logs?job='+encodeURIComponent(repair.job_id)+'">лог '+esc(repair.job_id)+'</a>':'');
 const label=internal?(repair.owner==='coordinator'||repair.status==='awaiting-coordinator'?'Ждёт разбора основной сессией':repair.owner&&repair.owner!=='user'?'Ждёт внутреннего агента':'Ожидает назначения внутреннего разбора'):t.status;const action=internal?(repair.next_action||t.repair_note||t.diagnosis?.intervention||''):'';
 return repairInfo+(label?' · Диагностика: '+esc(label):'')+(action?' · '+esc(action):'')+(t.job_id?' · <a href="/agent-logs?job='+encodeURIComponent(t.job_id)+'">лог проверки</a>':'')+(id&&t.status==='question'?' · <a href="/#decision-'+encodeURIComponent(id)+'">Требуется решение</a>':'')}
function render(){const f=$('#f').value.trim().toLowerCase();const rows=E.filter(e=>!f||JSON.stringify(e).toLowerCase().includes(f));
 $('#n').textContent=' · '+rows.length+(f?' из '+E.length:'');
 $('#rows').innerHTML=rows.map(e=>`<tr id="line-${e.line}" class="${e.pending?'new':''}"><td class="t">${e.line}</td><td class="t">${esc((e.at||'').replace('T',' ').slice(0,16))}</td><td class="k">${esc(e.kind)}</td>`+
  `<td>${e.task?`<a href="/review#card-${esc(e.task)}">#${esc(e.task)}</a>`:''}</td><td class="t">${esc(e.user||'')}</td>`+
  `<td class="s"><strong>${esc(eventLabels[e.status]||e.status||'')}</strong><br>${esc(e.summary)}${e.output?`<div class="out">${esc(e.output)}</div>`:''}${preview(e.preview)}${e.execution?'<div class="out"><strong>EXECUTION · '+esc(e.execution.status)+'</strong> · '+esc(e.execution.reason||'')+' '+executionLinks(e.execution.links)+blockerLinks(e.execution)+'<br><a href="/agents">'+esc(e.execution.job_id)+'</a> · usage '+esc(JSON.stringify(e.execution.usage||{}))+'</div>':''}</td></tr>`).join('')||'<tr><td colspan="6" class="mute">нет событий</td></tr>'}
async function load(){const r=await fetch('/api/events?limit=500&status='+statusFilter());const j=await r.json();E=j.events||[];SEEN=j.seen||0;$('#event-status').value=statusFilter();$('#event-summary').textContent=Object.entries(j.counts||{}).map(([k,v])=>(eventLabels[k]||k)+': '+v).join(' · ')+' · Показаны последние '+E.length+' из '+(j.matched_total??E.length)+' выбранного статуса'+' · Выполнение: '+(j.execution_enabled?'включено':'выключено')+(j.execution_error?' · '+j.execution_error:'')+(j.preview_error?' · PREVIEW: '+j.preview_error:'');render()}
$('#event-status').onchange=e=>{location.hash=e.target.value};addEventListener('hashchange',load);
$('#f').oninput=render;$('#refresh').onclick=load;load();setInterval(load,30000);
</script></main></body></html>"""


NAV_TABS = [('/', 'Главная', 'Агенты в работе, решения, сводки задач'),
            ('/updates', 'Очередь обновлений', 'Пакеты для обновления: статусы, причины и действия'),
            ('/bugs', 'Мои баги', 'Открытые баги пакетов: фильтры, группировка и решения'),
            ('/review', 'Задачи на проверку', 'Карточки задач на согласование: коммит, переделка, групповой коммит'),
            ('/tasks', 'Задачи girar', 'Отправленные в Sisyphus (commit) и остальные задачи taskoteka'),
            ('/archive', 'Архив', 'Решённые задачи (DONE, удалённые) и неотправленные исправления для апстрима'),
            ('/queue', 'Очередь girar', 'Что собирается и ждёт сборки во всех ветках girar, оценка времени'),
            ('/branches', 'Бранчи', 'Отслеживаемые пакеты для стабильных веток: версии, отправка в ветки, пачки'),
            ('/branch-tasks', 'Задачи веток', 'Наши задачи в ветках: какой релиз Сизифа несут, отставание, «Обновить из Сизифа»'),
            ('/mentees', 'Подопечные', 'Задачи подопечных: одобрение и ревью'),
            ('/ftbfs', 'FTBFS', 'Пакеты Sisyphus, которые не собираются (beehive)'),
            ('/ignored', 'Не проверять', 'Пакеты, которые мы не обновляем: не наши или по решению; вернуть в очередь'),
            ('/prs', 'PR', 'Наши pull request-ы в апстрим'),
            ('/tests', 'Журнал тестов', 'Что нашли тесты пакетов: воспроизведённые баги, ошибки; покрытие специфическими тестами'),
            ('/agents', 'Журнал агентов', 'История запусков агентов, задания и расход токенов'),
            ('/orders', 'Заказы', 'Заказы на сборку пакетов и план на сборку: форма и статусы'),
            ('/deferred', 'Отложенные', 'Отложенные задания: вопрос, заказ или событие сессии в назначенное время'),
            ('/events', 'Журнал событий доски', 'Нажатия кнопок, решения, заказы; что ещё не разобрано сессией')]


NAV_ICONS = {
    '/': '<path d="m3 10 9-7 9 7v11h-6v-7H9v7H3z"/>',
    '/updates': '<path d="M20 7a9 9 0 1 0 1 8M20 3v5h-5"/>',
    '/bugs': '<rect x="7" y="7" width="10" height="14" rx="5"/><path d="m8 3 2 4m6-4-2 4M3 9l4 2m14-2-4 2M3 16h4m14 0h-4M12 7v14"/>',
    '/review': '<path d="M9 4H5v17h14V4h-4M9 2h6v5H9zm-1 12 3 3 5-6"/>',
    '/tasks': '<rect x="3" y="3" width="18" height="7" rx="2"/><rect x="3" y="14" width="18" height="7" rx="2"/><path d="M7 6h.01M7 17h.01"/>',
    '/archive': '<path d="M4 8v13h16V8M3 3h18v5H3zm6 9h6"/>',
    '/queue': '<path d="M8 5h13M8 12h13M8 19h13M3 5h.01M3 12h.01M3 19h.01"/>',
    '/branches': '<circle cx="6" cy="5" r="3"/><circle cx="18" cy="5" r="3"/><circle cx="6" cy="19" r="3"/><path d="M6 8v8m12-8c0 5-12 3-12 8"/>',
    '/branch-tasks': '<path d="M6 3v18m0-8h8V7h7M14 13v6h7"/>',
    '/mentees': '<circle cx="9" cy="7" r="4"/><path d="M2 21v-3a7 7 0 0 1 14 0v3m0-18a4 4 0 0 1 0 8m3 3a6 6 0 0 1 3 5v2"/>',
    '/ftbfs': '<path d="m12 3 10 18H2zm0 6v5m0 3h.01"/>',
    '/ignored': '<circle cx="12" cy="12" r="9"/><path d="m6 6 12 12"/>',
    '/prs': '<circle cx="6" cy="5" r="3"/><circle cx="6" cy="19" r="3"/><circle cx="18" cy="19" r="3"/><path d="M6 8v8m12 0V8c0-3-3-3-5-3m2-2-2 2 2 2"/>',
    '/tests': '<path d="M8 3h8m-6 0v7L4 20h16l-6-10V3M7 15h10"/>',
    '/agents': '<circle cx="12" cy="7" r="4"/><path d="M4 21v-3a8 8 0 0 1 16 0v3M8 17h8"/>',
    '/orders': '<path d="M4 5h16v16H4zm4-2v4m8-4v4m-4 5v6m-3-3h6"/>',
    '/deferred': '<rect x="3" y="5" width="18" height="16" rx="2"/><path d="M3 10h18M8 3v4m8-4v4m-4 7v3l2 1"/>',
    '/events': '<circle cx="12" cy="12" r="9"/><path d="M12 6v6l4 2"/>',
}


def nav_icon(markup):
    return f'<svg class="nav-icon" viewBox="0 0 24 24" aria-hidden="true" focusable="false">{markup}</svg>'


PREFETCH_LOCK = threading.Lock()  # task_info_quick's background fetch list (not the board lock: gita_ls holds that)
STATIC_DIR = ROOT / 'web'  # the page's scripts and images
STATIC_FILES = {'logo.svg', 'icon.svg', 'icon-32.png'}  # icon-32.png: rsvg-convert -w 32 icon.svg, for browsers without SVG favicons


def topbar(active, refresh_title):
    """Shared sidebar and page controls; navigation preferences stay in this browser."""
    tabs = []
    for path, label, hint in NAV_TABS:
        current = ' aria-current="page"' if path == active else ''
        tabs.append(f'<a class="tab{" on" if path == active else ""}" href="{path}" title="{label}: {hint}" aria-label="{label}"'
                    f'{current}>{nav_icon(NAV_ICONS[path])}<span class="nav-label">{label}</span></a>')
    return ('<dialog id="nav-menu" open aria-label="Меню Packboat"><div class="nav-heading">'
            '<button id="nav-collapse" class="nav-button" type="button" aria-controls="nav-menu" aria-label="Свернуть меню" title="Свернуть меню">'
            + nav_icon('<path d="m10 6-6 6 6 6m10-12-6 6 6 6"/>') + '</button></div>'
            f'<nav class="tabs" aria-label="Разделы Packboat">{"".join(tabs)}</nav>'
            '<div class="nav-pins" aria-label="Закрепление меню">'
            '<button id="nav-pin-left" class="nav-button" type="button" aria-pressed="false" aria-label="Закрепить слева" title="Закрепить слева">'
            + nav_icon('<rect x="3" y="3" width="18" height="18" rx="2"/><path d="M8 3v18m7-13-4 4 4 4"/>') + '</button>'
            '<button id="nav-pin-right" class="nav-button" type="button" aria-pressed="false" aria-label="Закрепить справа" title="Закрепить справа">'
            + nav_icon('<rect x="3" y="3" width="18" height="18" rx="2"/><path d="M16 3v18m-7-13 4 4-4 4"/>') + '</button></div></dialog>'
            '<div class="topbar"><button id="nav-toggle" class="nav-button" type="button" aria-controls="nav-menu" aria-expanded="false" aria-label="Открыть меню" title="Открыть меню">'
            + nav_icon('<path d="M4 6h16M4 12h16M4 18h16"/>') + '</button>'
            '<a class="brand" href="/" title="Packboat"><img class="ic" src="/static/icon.svg" alt="" width="32" height="32"><span class="logopop"><img src="/static/logo.svg" alt="Packboat" width="420" height="420" loading="lazy"></span>Packboat</a>'
            '<span class="spacer"></span>'
            '<a id="quotabar" class="watch alarm" href="/tasks#quota" hidden></a><a id="watch" class="watch" href="/events" hidden></a><span class="mute" id="upd"></span>'
            f'<span id="auth"><span class="auth-help"><span class="spin"></span> проверка входа…</span></span>'
            # the pages refresh themselves; the button stays in the DOM (hidden) for the pages' scripts that wire it
            f'<button id="refresh" hidden title="{refresh_title}">Обновить</button>'
            '<button id="nav-preferences" class="nav-button" type="button" aria-haspopup="dialog" aria-controls="nav-settings">'
            + nav_icon('<path d="M4 7h16M4 17h16"/><circle cx="9" cy="7" r="3"/><circle cx="15" cy="17" r="3"/>') + '<span>Настройки</span></button></div>'
            '<dialog id="nav-settings" aria-labelledby="nav-settings-title"><form method="dialog">'
            '<h2 id="nav-settings-title" style="margin:0">Настройки</h2>'
            '<h3>Внешний вид</h3>'
            '<p class="mute">Сохраняются в этом браузере. На узком экране меню всегда открывается кнопкой.</p>'
            '<label>Боковое меню<select id="nav-mode"><option value="overlay">Поверх страницы</option><option value="left">У левого края</option><option value="right">У правого края</option></select></label>'
            '<label>Названия пунктов меню<select id="nav-size"><option value="labels">Показывать</option><option value="icons">Скрывать</option></select></label>'
            '<div class="nav-settings-actions"><button value="close">Готово</button></div></form></dialog>'
            + NAV_JS + WATCH_JS)


NAV_JS = r'''<script>
(()=>{
 const byId=id=>document.getElementById(id),menu=byId('nav-menu'),toggle=byId('nav-toggle'),collapse=byId('nav-collapse');
 const settings=byId('nav-settings'),mode=byId('nav-mode'),size=byId('nav-size'),mobile=matchMedia('(max-width:768px)');
 const prefs=window.packboatNavigation,pins=[byId('nav-pin-left'),byId('nav-pin-right')];let drawer=false;
 function save(){try{localStorage.setItem('rbNavigation',JSON.stringify(prefs))}catch(e){}}
 function buttonState(){toggle.setAttribute('aria-expanded',String(drawer&&menu.open))}
 function revealCurrent(){if(!drawer)menu.querySelector('[aria-current="page"]')?.scrollIntoView({block:'nearest'})}
 function apply(){
  const wasOpen=menu.open,hadFocus=menu.contains(document.activeElement);drawer=mobile.matches||prefs.mode==='overlay';
  if(wasOpen)menu.close();
  document.documentElement.dataset.navMode=prefs.mode;document.documentElement.dataset.navSize=prefs.size;
  menu.setAttribute('role',drawer?'dialog':'complementary');toggle.hidden=!drawer;
  const label=drawer?'Закрыть меню':prefs.size==='icons'?'Развернуть меню':'Свернуть меню';
  collapse.setAttribute('aria-label',label);collapse.title=label;
  if(drawer)collapse.removeAttribute('aria-expanded');else collapse.setAttribute('aria-expanded',String(prefs.size!=='icons'));
  mode.value=prefs.mode;size.value=prefs.size;
  pins.forEach((pin,i)=>{const edge=i?'right':'left',active=!drawer&&prefs.mode===edge;
   pin.disabled=mobile.matches;pin.setAttribute('aria-pressed',String(active));
   const title=mobile.matches?'Закрепление доступно на широком экране':active?'Открепить меню':i?'Закрепить справа':'Закрепить слева';
   pin.title=title;pin.setAttribute('aria-label',title)});
  if(!drawer){const focus=document.activeElement;menu.show();if(hadFocus)collapse.focus();else if(focus&&focus!==document.body)focus.focus();
   revealCurrent()}
  else if(hadFocus)toggle.focus();
  buttonState();
 }
 toggle.onclick=()=>{if(menu.open)menu.close();else{menu.showModal();menu.querySelector('[aria-current="page"]')?.focus()}buttonState()};
 collapse.onclick=()=>{if(drawer){menu.close();toggle.focus();buttonState()}else{prefs.size=prefs.size==='icons'?'labels':'icons';save();apply()}};
 pins.forEach((pin,i)=>{pin.onclick=()=>{const edge=i?'right':'left';prefs.mode=prefs.mode===edge?'overlay':edge;save();apply()}});
 menu.addEventListener('close',buttonState);
 menu.addEventListener('click',event=>{if(drawer&&event.target===menu){const r=menu.getBoundingClientRect();
  if(event.clientX<r.left||event.clientX>r.right||event.clientY<r.top||event.clientY>r.bottom)menu.close()}});
 byId('nav-preferences').onclick=()=>settings.showModal();
 mode.onchange=()=>{prefs.mode=mode.value;save();apply()};size.onchange=()=>{prefs.size=size.value;save();apply()};
 // The full-width toolbar can wrap; pinned menus and content start below it.
 const topbar=document.querySelector('.topbar');
 const measure=()=>document.documentElement.style.setProperty('--topbar-height',topbar.getBoundingClientRect().height+'px');
 measure();mobile.addEventListener('change',apply);apply();
 new ResizeObserver(()=>{measure();revealCurrent()}).observe(topbar);
})();
</script>'''


# the session's watch over the events: not-taken count with the oldest age, watching or not, what it is busy with
WATCH_JS = r'''<script>
async function loadWatch(){const el=document.getElementById('watch');if(!el)return;let w;
 try{const r=await fetch('/api/watch');if(!r.ok)return;w=await r.json()}catch(e){return}
 const health=w.dispatcher?.queue_health,paused=health?.paused===true,banner=document.getElementById('queue-pause');
 if(banner){banner.hidden=!paused;
  document.getElementById('queue-pause-reason').textContent=paused?(health.reason||'Причина паузы не указана. Проверьте состояние очереди.') : '';
  document.getElementById('queue-pause-decision').href=health?.decision_id?'/#decision-'+encodeURIComponent(health.decision_id):'/#decsec'}
 // works waiting for the signing passphrase: one line while it is not cached (gpg_cache.banner)
 const gpg=document.getElementById('gpg-wait');if(gpg){gpg.hidden=!w.gpg?.show;gpg.textContent=w.gpg?.show?w.gpg.text:'';
  gpg.title=w.gpg?.show?(w.gpg.waiting||[]).map(x=>x.label+(x.command?': '+x.command:'')+(x.dir?' в '+x.dir:'')).join('\n')+(w.gpg.checked?'\nПроверено: '+w.gpg.checked:''):''}
 const ago=t=>{if(!t)return'';const m=Math.round((Date.now()-Date.parse(t))/60000);return m<60?m+' мин':Math.floor(m/60)+' ч '+(m%60)+' мин'};
 const old=w.oldest?(Date.now()-Date.parse(w.oldest))/60000:0;
 const parts=[];
 const who=(w.agent||'').replace(/[<&]/g,c=>c=='<'?'&lt;':'&amp;'),short=who.split('·')[0].trim();  // agent name; model in the hint
 // short in the bar, the rest in the hint
 const automatic=w.dispatcher?.status==='running'&&w.dispatcher?.heartbeat_fresh===true;
 parts.push(w.dispatcher?.queue_health?.paused?'<span class="dot bad"></span>Очередь на паузе — требуется решение':automatic?'<span class="dot ok"></span>Автодиспетчер включён':w.watching?'<span class="dot ok"></span>'+(short||'агент')+' следит':'<span class="dot bad"></span>'+(short||'агент')+' не следит');
 const labels={unprocessed:'не разобрано',queued:'в очереди',reserved:'слот зарезервирован',running:'выполняется',failed:'ошибки',blocked:'заблокировано',linked:'связанных записей'};
 if(w.counts){for(const [key,label] of Object.entries(labels))if(w.counts[key])parts.push('<a href="/events#'+key+'"><b>'+Number(w.counts[key])+'</b> '+label+'</a>')}
 else if(w.pending)parts.push('<a href="/events#pending"><b>'+Number(w.pending)+'</b> незавершённых событий</a>');
 if(w.execution_error)parts.push('<a href="/events">Ошибка чтения журнала выполнения</a>');
 if(w.status)parts.push('<span class="wst">'+(w.status.length>40?w.status.slice(0,38)+'…':w.status).replace(/[<&]/g,c=>c=='<'?'&lt;':'&amp;')+'</span>');
 el.innerHTML=parts.join(' · ');el.hidden=false;
 el.className='watch'+(paused||!automatic&&!w.watching?' alarm':w.pending?' warn':'');
 el.title=(automatic?'Автодиспетчер запускает задания CLI из очереди (сигнал '+ago(w.dispatcher.heartbeat)+' назад). Сигнал подтверждает работу сервиса, выполнение заданий показано отдельно. Связанные записи — ответы и напоминания к исходным работам, а не дополнительные задания.\n':'')+(w.agent?'Агент: '+w.agent+'\n':'')+(w.watching?'Ждёт события Packboat (сигнал '+ago(w.heartbeat)+' назад)':'Сейчас не ждёт события Packboat'+(w.heartbeat?' (последний сигнал '+ago(w.heartbeat)+' назад)':''))
  +(w.pending?'\nНезавершённых событий: '+w.pending+' ('+w.kinds.join(', ')+'), старейшее '+ago(w.oldest):'')+(w.status?'\nЗанят: '+w.status:'')}
loadWatch();setInterval(loadWatch,30000);
// gitery/gyle quota: red when over the soft quota (grace runs) or at the hard limit (pushes and builds fail)
async function loadQuota(){const el=document.getElementById('quotabar');if(!el)return;let q;
 let G={},tmp;try{const r=await fetch('/api/quota');if(!r.ok)throw Error(r.status);const j=await r.json();q=j.quotas||[];G=j.gitery||{};tmp=j.tmpdir}catch(e){if(document.querySelector('.quotabox table.quota'))return;q=[]}
 const gb=x=>(x/1024).toFixed(1),bad=q.filter(x=>x.level=='over'||x.level=='full'||x.level=='near');
 const left=x=>{const v=(x.quota_mb-x.space_mb)/1024;return (v<0?'−':'')+Math.abs(v).toFixed(1)};
 // Show both tables at every quota level. Only the warning colours depend on usage.
 for(const box of document.querySelectorAll('.quotabox')){const lv={ok:'',near:'warn',over:'alarm',full:'alarm',unknown:''},txt={ok:'в норме',near:'почти квота',over:'сверх квоты',full:'у жёсткого предела: push и сборки падают',unknown:'нет данных'};
  box.innerHTML='<h2'+(box.dataset.compact?'':' id="quota"')+'>Квота girar</h2><table class="tt quota"><thead><tr><th>Сервер</th><th>Занято</th><th title="Остаток до мягкой квоты. Минус означает превышение">Свободно</th><th>Квота / предел</th><th>Файлы</th><th></th></tr></thead><tbody>'+
   (q.length?q.map(x=>x.error?`<tr><td><b>${x.host}</b> <span class="mute">${x.what}</span></td><td colspan="5" class="mute">${x.error.replace(/[<&]/g,'')}</td></tr>`:
    `<tr class="${lv[x.level]}"><td><b>${x.host}</b> <span class="mute">${x.what}</span></td><td>${gb(x.space_mb)} ГБ <span class="qbar"><span style="width:${Math.min(100,100*x.space_mb/x.limit_mb).toFixed(0)}%"></span><i style="left:${(100*x.quota_mb/x.limit_mb).toFixed(0)}%"></i></span></td>`+
    `<td class="dk"><b>${left(x)} ГБ</b></td><td>${gb(x.quota_mb)} / ${gb(x.limit_mb)} ГБ${x.grace?' · льготный срок '+x.grace:''}</td><td>${x.files??''}${x.files_quota?' / '+x.files_quota:''}</td><td>${txt[x.level]||x.level}</td></tr>`).join(''):'<tr><td colspan="6" class="mute">Нет данных о квотах</td></tr>')+
   '</tbody></table>'+(box.dataset.compact?'':'<p><button class="sm" onclick="bigTasks(this)" title="Наши открытые задачи girar (любая ветка, кроме DONE), упорядоченные по размеру собранных RPM и src.rpm (оценка по листингам git.altlinux.org/tasks/N/build/repo/)">10 самых больших задач</button></p><div id="bigtasks"></div>')+giteryHtml(G,box.dataset.compact)+'<p class="mute">gyle — задачи girar: место освобождают старые FAILED и тестовые задачи (scripts/task-remove.py). gitery — личные git-репозитории: репозитории без открытых задач, чьи релизы уже в /gears (ssh gitery rm-db packages/ИМЯ.git). Обновляется раз в 30 мин.</p>'}
 renderTmpSpace(tmp);
 // the top bar: a coloured dot and what is left up to the soft quota per host (minus: over the quota)
 const ok=q.filter(x=>!x.error);el.hidden=!ok.length;if(!ok.length)return;
 const worst=bad.some(x=>x.level!='near')?'bad':bad.length?'warn':'ok';
 el.innerHTML='<span class="dot '+worst+'"></span>'+ok.map(x=>x.host+' '+left(x)).join(' / ');
 el.className='watch'+(worst=='bad'?' alarm':worst=='warn'?' warn':'');
 el.title=q.map(x=>x.error?x.host+': '+x.error:x.host+' ('+x.what+'): занято '+gb(x.space_mb)+' ГБ, квота '+gb(x.quota_mb)+' ГБ, жёсткий предел '+gb(x.limit_mb)+' ГБ'
  +(x.grace?', льготный срок '+x.grace:'')+(x.level=='full'?' — новые push и сборки будут падать':x.level=='over'?' — сверх квоты':'')).join('\n')
  +'\nОчистка: gyle — старые FAILED/тестовые задачи (scripts/task-remove.py), gitery — личные репозитории без задач (ssh gitery rm-db)'+(G.mb?'\ngitery: можно освободить ~'+(G.mb/1024).toFixed(1)+' ГБ («Убрать опубликованные» на «Задачи girar»)':'')}
function renderTmpSpace(tmp){
 const el=document.getElementById('tmp-space');if(!el)return;
 el.hidden=!tmp;if(!tmp)return;
 const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
 const valid=Number.isFinite(tmp.free_gib)&&Number.isFinite(tmp.total_gib)&&Number.isFinite(tmp.minimum_gib);
 const low=tmp.level==='low',unknown=!valid||tmp.level==='unknown',level=unknown?'warn':low?'alarm':'';
 const details=unknown?'Нет данных: '+(tmp.error||'не удалось проверить место'):
  `Свободно ${tmp.free_gib.toFixed(1)} ГиБ из ${tmp.total_gib.toFixed(1)} ГиБ · минимум ${tmp.minimum_gib.toFixed(1)} ГиБ`+(low?' · недостаточно для запуска сборки':'');
 el.innerHTML=`<h2>Место в $TMPDIR</h2><div class="tmp-space card quotacard ${level}"><code>${esc(tmp.path)}</code><div>${esc(details)}</div></div>`;
}
loadQuota();setInterval(loadQuota,30000);
// gitery: what gitery-cleanup.py can remove (scanned daily) and «Убрать опубликованные» (asks first, shows the list)
let GITERY={};
function giteryHtml(G,compact){GITERY=G||{};const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));const escUrl=u=>esc(/^\s*(https?:\/\/|\/(?!\/)|#)/i.test(String(u??''))?u:'#');
 if(G.busy)return `<p><b>gitery:</b> ${G.busy==='delete'?'удаляю опубликованные репозитории…':'проверяю, что можно удалить…'} <span class="spin"></span></p>`;
 if(!G.at)return compact?'':`<p class="mute">gitery: проверка удаляемых репозиториев ещё не делалась <button class="sm" onclick="giteryRescan()">Проверить</button></p>`;
 const n=(G.removable||[]).length,gb=((G.mb||0)/1024).toFixed(1),when=esc((G.at||'').replace('T',' ').slice(0,16));
 return `<p><b>gitery:</b> можно освободить <b>${n}</b> репозиториев, ~<b>${gb} ГБ</b> <span class="mute">(последний тег уже в /gears; проверено ${when} UTC)</span> `+
  (n?`<button class="sm" onclick="giteryClean()" title="Удалить из gitery личные репозитории, чей последний релиз уже опубликован (bin/gitery-cleanup.py --delete); перед удалением — список">Убрать опубликованные</button> `:'')+
  `<button class="sm" onclick="giteryRescan()" title="Проверить заново (около 10 минут)">Проверить</button></p>`}
async function bigTasks(btn){const out=document.getElementById('bigtasks');btn.disabled=true;out.innerHTML='<span class="spin"></span> считаю размеры задач (до минуты)…';
 try{const r=await fetch('/api/girar-task-sizes');const j=await r.json();
  if(j.error){out.innerHTML='<p class="bad">'+esc(j.error)+'</p>';return}
  const t=j.tasks||[],sum=t.reduce((a,x)=>a+x.mb,0);
  out.innerHTML='<table class="tt"><thead><tr><th>Задача</th><th>Размер</th><th>Состояние</th><th>Подзадачи</th><th>Создана</th></tr></thead><tbody>'+t.map(x=>`<tr><td><a href="/review#card-${x.task}" title="Карточка задачи на доске">#${x.task}</a> <a class="mute" href="${TASKURL}${x.task}/" target="_blank" title="Задача в girar">↗</a>${branchBadge(x.branch)}</td><td><b>${x.mb>=1024?(x.mb/1024).toFixed(1)+' ГБ':Math.round(x.mb)+' МБ'}</b></td><td><span class="st ${esc(x.state)}">${esc(x.state)}</span></td><td class="sub">${esc((x.subtasks||'').slice(0,160))}</td><td class="mute">${esc((x.created||'').slice(0,10))}</td></tr>`).join('')+`</tbody></table><p class="mute">Всего ${(sum/1024).toFixed(1)} ГБ в 10 задачах. Оценка по собранным RPM и src.rpm; удалить задачу — кнопка remove на странице задач (scripts/task-remove.py).</p>`}
 catch(e){out.innerHTML='<p class="bad">'+esc(String(e))+'</p>'}finally{btn.disabled=false}}
async function giteryRescan(){await fetch('/api/gitery-cleanup',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({rescan:true})});loadQuota()}
async function giteryClean(){const L=GITERY.removable||[];if(!L.length)return;
 const top=L.slice(0,40).map(r=>`${r.name} ${r.tag}${r.mb!=null?' — '+r.mb+' МБ':''}`).join('\n');
 if(!confirm(`Удалить из gitery ${L.length} репозиториев (~${((GITERY.mb||0)/1024).toFixed(1)} ГБ)?\nПоследний тег каждого уже в /gears; перед удалением каждый проверяется ещё раз.\n\n${top}${L.length>40?'\n… и ещё '+(L.length-40):''}`))return;
 const r=await fetch('/api/gitery-cleanup',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({names:L.map(r=>r.name)})});
 const j=await r.json();if(!r.ok)alert('Ошибка: '+(j.error||r.status));loadQuota()}
</script>'''


REVIEW_PAGE = PAGE.replace('<body><main>', '<body data-view="review"><main>', 1).replace('@@NAV / ', '@@NAV /review ', 1)
UPDATES_PAGE = PAGE.replace('<body><main>', '<body data-view="updates"><main>', 1).replace('@@NAV / ', '@@NAV /updates ', 1).replace(
    '<title>Задачи на проверку</title>', '<title>Очередь обновлений</title>', 1)
BUGS_PAGE = PAGE.replace('<body><main>', '<body data-view="bugs"><main>', 1).replace('@@NAV / ', '@@NAV /bugs ', 1).replace(
    '<title>Задачи на проверку</title>', '<title>Мои баги</title>', 1)
TASKS_PAGE = PAGE.replace('<body><main>', '<body data-view="tasks"><main>', 1).replace('@@NAV / ', '@@NAV /tasks ', 1).replace(
    '<title>Задачи на проверку</title>', '<title>Задачи girar</title>', 1)
BRANCH_TASKS_PAGE = BRANCH_PAGE.replace('<body><main>', '<body data-bview="tasks"><main>', 1).replace(
    '@@NAV /branches ', '@@NAV /branch-tasks ', 1).replace('<title>Бранчи</title>', '<title>Задачи веток</title>', 1)
PAGE = PAGE.replace('<body><main>', '<body data-view="main"><main>', 1).replace('<title>Задачи на проверку</title>',
                                                                            '<title>Packboat</title>', 1)
PAGE = PAGE.replace('<div id="stands"></div>', '<section id="dispatcher" aria-label="Диспетчер агентов"></section><div id="stands"></div>', 1)
PAGE = PAGE.replace('</body>', '<script src="/dispatcher-ui.js" defer></script></body>', 1)
for _name in ('PAGE', 'UPDATES_PAGE', 'BUGS_PAGE', 'REVIEW_PAGE', 'TASKS_PAGE', 'QUEUE_PAGE', 'EVENTS_PAGE', 'BRANCH_PAGE', 'BRANCH_TASKS_PAGE', 'MENTEE_PAGE', 'FTBFS_PAGE', 'IGNORED_PAGE', 'PRS_PAGE', 'ORDERS_PAGE', 'DEFERRED_PAGE',
              'ARCHIVE_PAGE', 'TESTS_PAGE', 'AGENTS_PAGE'):
    globals()[_name] = re.sub(r'@@NAV (\S+) ([^@]*)@@', lambda m: topbar(m[1], m[2]), globals()[_name])
    # window title: «Packboat · page»
    globals()[_name] = re.sub(r'<title>(?!Packboat</title>)([^<]+)</title>', r'<title>Packboat · \1</title>', globals()[_name], count=1)


def default_port():
    """Per-user port: 30000 + uid % 30000 (REVIEW_BOARD_PORT overrides)."""
    return int(os.environ.get('REVIEW_BOARD_PORT') or 30000 + os.getuid() % 30000)


def is_loopback(host):
    import ipaddress
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == 'localhost'


def main():
    import faulthandler
    import signal
    faulthandler.register(signal.SIGUSR1, all_threads=True)  # kill -USR1 PID: stacks of all threads to the log (profiling)
    signal.signal(signal.SIGTERM, lambda *_: os._exit(0))  # a restart (kill PID) is a clean stop, not an error
    host_env.refresh(max_age=0)  # background threads use ssh (gitery tags, gita) before any button does
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('directory', type=Path, nargs='?',
                        help='UPDATE_QUEUE (default: the newest STATE_DIR/manifests/updates-*)')
    parser.add_argument('--host', action='append', help='address to listen on; repeat for several (default REVIEW_BOARD_HOSTS of config.md/config.local.md, else localhost)')
    parser.add_argument('--port', type=int, default=default_port(),
                        help='default: REVIEW_BOARD_PORT, else 30000 + uid %% 30000')
    parser.add_argument('--no-watchers', action='store_true',
                        help='serve pages only: no periodic polls and background actions (auto-commit, chains, '
                             'bug and mail polls, cleanups); for a second instance on a copy of STATE_DIR')
    args = parser.parse_args()
    Board.watchers = not args.no_watchers
    foreign = settings.foreign_board_host()
    if foreign:  # $HOME is shared over NFS: a board elsewhere would serve and write the same queue
        print(f'review-board: {foreign}', file=sys.stderr)
        sys.exit(3)
    if args.directory is None:
        args.directory = settings.latest_queue()
        if not args.directory:
            parser.error(f'no {settings.queues_dir()}/updates-*: run scripts/doctor.py --init or pass UPDATE_QUEUE')
    Handler.board = Board(args.directory.resolve())
    HISTORY.mkdir(parents=True, exist_ok=True)
    hosts = args.host or settings.board_hosts()
    Handler.fqdn = settings.get('REVIEW_BOARD_FQDN') or None
    principals = settings.get_list('REVIEW_BOARD_PRINCIPALS')
    try:
        auth = settings.board_auth()
    except ValueError as error:
        parser.error(str(error))
    public = [host for host in hosts if not is_loopback(host)]
    if auth == 'none' and public:
        # without sign-in every button (gita commit, task removal...) is open to whoever reaches the port
        parser.error(f'REVIEW_BOARD_AUTH: none and listening on {" ".join(public)}: without sign-in only '
                     'localhost is allowed (REVIEW_BOARD_HOSTS: localhost, from outside: ssh -L), '
                     'or set REVIEW_BOARD_AUTH: kerberos')
    if auth == 'kerberos':
        Handler.kerberos = Kerberos(principals)
        if Handler.kerberos.error:
            print(f'kerberos: NO credentials to accept sign-ins ({Handler.kerberos.error[:200]}): read-only '
                  f'until gssproxy has a service section for this user (retried every {Kerberos.RETRY} s)', flush=True)
        print('kerberos: on via gssproxy'
              + f', write access: {Handler.kerberos.owner}@*'
              + (f' + {" ".join(principals)}' if principals else ''), flush=True)
    else:
        print('sign-in: none (REVIEW_BOARD_AUTH), localhost only: every local user of this host may use the buttons',
              flush=True)
    servers = [ThreadingHTTPServer(('127.0.0.1' if host == 'localhost' else host, args.port), Handler)
               for host in hosts]

    # Periodic polls of external services: an unchanged result doubles the interval (up to 64 times), user
    # activity on the board resets every interval (poll_backoff; lav 2026-11-12: «если изменений нет, удваивай
    # интервал… сбросить по активности пользователя»). The answers themselves are cached adaptively too (cache.py).
    def watch(name, base, work, delay_first=False):
        if not Board.watchers:
            return
        backoff = poll_backoff.Backoff(name, base)
        changes = poll_backoff.Changes()

        def loop():
            if delay_first:
                backoff.sleep()
            while True:
                try:
                    changed = changes.changed(work())
                except Exception as error:
                    print(f'{name}: {type(error).__name__}: {error}', flush=True)
                    changed = False
                backoff.done(changed)
                backoff.sleep()
        threading.Thread(target=loop, name=f'watch-{name}', daemon=True).start()

    def queue_poll():  # the girar queue of all users: build times per branch (girar_queue.py)
        girar_queue.poll()
        return json.loads(Path(girar_queue.state_file()).read_text()).get('tasks')
    watch('girar-queue', 60, queue_poll)

    def orders_poll():  # a sent order whose girar task reached the repository is done
        Handler.board.close_built_orders()
        Handler.board.orphaned_orders()
        return (Handler.board.directory.parent / 'orders.json').read_text() \
            if (Handler.board.directory.parent / 'orders.json').exists() else None
    watch('orders', 600, orders_poll)

    def approved_poll():  # our TESTED task someone approved is committed; questions waiting for a DONE task
        Handler.board.finish_results()  # finished command jobs (chain, cleanups): history lines, girar list
        Handler.board.approved_commits()
        answered = Handler.board.answer_done_waits()
        for ident in answered:
            print(f'decision {ident}: answered, its task is DONE', flush=True)
        rows, _ = Handler.board.gita_ls()
        return [rows, answered]
    watch('approved', 120, approved_poll)

    def docker_tests_poll():  # the docker tests TESTED tasks miss for Commit, never run for their build (a failed
        # test needs a fix, not a rerun): published for the periodic runner of packboat-stapel
        # (branch-docker-tests.py --run --missing-only, its stapel-docker-tests.timer); a task must not wait on the
        # board for a test nobody ran (mermaid-rs-renderer #440747, sword/ton/bsign after a resend, branch tasks)
        tests = Handler.board.missing_docker_tests()
        stapel_data.write_missing_tests(Handler.board.directory, tests)
        return tests
    watch('docker-tests', 600, docker_tests_poll, delay_first=True)

    def quota_poll():  # gitery/gyle quota: the top bar warns in red (girar_quota.py)
        quotas = girar_quota.quotas()
        Handler.board.gitery_scan()  # once a day: what can be removed from gitery (gitery-cleanup.py)
        return quotas
    watch('quota', 30 * 60, quota_poll)

    # deferred jobs (board_deferred.py): every minute, not through watch(): a backoff would delay them by hours
    def deferred_loop():
        for ident in board_deferred.interrupted():
            print(f'deferred #{ident}: interrupted by a restart, marked failed', flush=True)
        while True:
            try:
                for ident in board_deferred.fire_due(Handler.board.directory, Handler.board.add_order,
                                                     Handler.board.event):
                    print(f'deferred #{ident}: done', flush=True)
            except Exception as error:  # noqa: BLE001 - the loop must survive anything
                print(f'deferred: {type(error).__name__}: {error}', flush=True)
            time.sleep(60)
    if Board.watchers:
        threading.Thread(target=deferred_loop, name='deferred', daemon=True).start()
    for server in servers[1:]:
        threading.Thread(target=server.serve_forever, daemon=True).start()
    for host in hosts:
        print(f'review board: http://{host}:{args.port}/', flush=True)
    servers[0].serve_forever()


if __name__ == '__main__':
    main()
