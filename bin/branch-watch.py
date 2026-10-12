#!/usr/bin/python3
"""Tracked packages for stable branches (p11, c10f2): versions, changelog, branch tasks, send.

Usage: branch-watch.py [UPDATE_QUEUE] [--json]       print the table (or JSON)
       branch-watch.py send BRANCH PKG [PKG ...] -m REASON [UPDATE_QUEUE] [--dry-run]

Tracked = packages of the review-board cards sent to Sisyphus (committed) plus
UPDATE_QUEUE/branch-watch.json "packages", minus its "excluded". Groups come from
the table in docs/package-groups.md ("Порядок в задаче"): a group is sent as one
task in that order. For every package: our version (newest card or Sisyphus),
Sisyphus/p11/c10f2 versions (RDB), changelog entries the branch lacks (from the
package checkout, else the Sisyphus spec in SPECS_DIR), security marks
(CVE/GHSA/security) and open tasks of the package in the branches (gita ls).

send: gita new BRANCH; gita add NEW build NAME.git=VERSION-RELEASE for every
package (tag from the personal gitery repo; `copy NAME` when there is no tag and
Sisyphus already has that version); `gita deps NEW add SISTASK` while the
Sisyphus task is not in the repository yet (no need to wait for it);
gita commit NEW -m REASON (branch tasks then wait for approval: EPERM).
"""

import argparse
import importlib.util
import json
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BRANCHES = ['p11', 'c10f2']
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


def rdb_versions(name):
    key = ('rdb', name)
    if key in CACHE and time.time() - CACHE[key][0] < 600:
        return CACHE[key][1]
    url = 'https://rdb.altlinux.org/api/site/source_package_versions?' + urllib.parse.urlencode({'name': name})
    versions = {}
    for attempt in range(3):
        try:
            with urllib.request.urlopen(url, timeout=60) as reply:
                versions = {v['branch']: f"{v['version']}-{v['release']}" for v in json.load(reply)['versions']}
            break
        except urllib.error.HTTPError as error:
            if error.code == 404:
                break
        except Exception:
            pass
        time.sleep(2 * (attempt + 1))
    CACHE[key] = (time.time(), versions)
    return versions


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
    with ThreadPoolExecutor(max_workers=4) as pool:
        versions = dict(zip(names, pool.map(rdb_versions, names)))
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


def send(directory, branch, names, message, gita_rows, committed_tasks, dry_run=False):
    """One branch task with all NAMES (group order kept); returns (rc, new_task, log)."""
    data = {row['name']: row for row in rows(directory, gita_rows, committed_tasks, [branch])}
    log, adds, deps = [], [], set()
    for name in names:
        row = data.get(name)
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
    args = parser.parse_args()
    words = list(args.args)
    sending = words[:1] == ['send']
    directory = None
    if words and Path(words[-1]).is_dir():
        directory = Path(words.pop())
    directory = directory or sorted((ROOT / 'manifests').glob('updates-*'))[-1]
    ls = subprocess.run(['gita', 'ls'], capture_output=True, text=True, timeout=90).stdout
    gita_rows = []
    for line in ls.splitlines():
        match = re.match(r'^(\d+)\s+(\S+)\s+#(\S+)\s+(\S+)\s*(.*)$', line.strip())
        if match:
            gita_rows.append({'task': int(match[1]), 'state': match[2], 'try': match[3], 'branch': match[4],
                              'subtasks': match[5]})
    committed = {r['task'] for r in gita_rows if '[test-only]' not in r['subtasks']}
    board, _ = tracked(directory)
    committed |= {int(c['task']) for c in board.get('tasks', []) if c['task'] not in {r['task'] for r in gita_rows}}
    if sending:
        if len(words) < 3 or not args.message:
            parser.error('send BRANCH PKG ... -m REASON')
        rc, new, log = send(directory, words[1], words[2:], args.message, gita_rows, committed, args.dry_run)
        print('\n\n'.join(log))
        print(f'task: {new}' if new else '')
        return rc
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
