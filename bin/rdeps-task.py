#!/usr/bin/python3
"""Test rebuild of reverse dependencies in girar: a copy of a task plus `rebuild` of every consumer.

  rdeps-task.py create MAIN [--runtime-only|--build-only] [--sample N] [--dry-run] [--force] [--queue UPDATE_QUEUE]
      new Sisyphus task: the gear subtasks of MAIN (same repos and tags) + `rebuild NAME` for each
      package that depends on MAIN's packages (bin/package-rdeps.py: BuildRequires and Requires;
      @norebuild ACL users skipped), started test-only with the message "test rebuild".
      More than RDEPS_TASK_MAX consumers (settings, default 100; perl-podlators has ~1000) is refused
      with exit code 5 unless --force: that is a decision for the user, not a button press.
      src.rpm subtasks of MAIN are re-sent from the local package dir (shared project index) with
      `rpmbs -B -a TASK -S` when its HEAD is the same version-release; otherwise listed as skipped.
  rdeps-task.py status [MAIN...]   state of the test tasks and the consumers that failed to build
  rdeps-task.py cleanup [MAIN...] [--dry-run] [--json]
                                   `gita rm` the test task once MAIN is DONE (or gone); --dry-run: only list the
                                   due ones (the board looks every 10 minutes and queues a job to remove them:
                                   board_external_actions.py, action rdeps-cleanup)
Records: UPDATE_QUEUE/evidence/rdeps-tasks.json {MAIN: {task, packages, rebuilds, skipped, state,
failed, created, removed}}; the review board shows them on the card of MAIN.
"""

import argparse
import importlib.util
import json
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'bin'))
import netlog  # noqa: E402
import settings  # noqa: E402
from jsonstore import locked  # noqa: E402
from girar_tasks import remove, task_info  # noqa: E402

MESSAGE = 'test rebuild'


def rdeps_module():
    spec = importlib.util.spec_from_file_location('package_rdeps', ROOT / 'bin/package-rdeps.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def gita(*args):
    result = subprocess.run(['gita', *args], capture_output=True, text=True, timeout=600)
    return result.returncode, (result.stdout + result.stderr).strip()


def package_dir(name):
    return settings.package_dir(name)


def describe(path):
    """VERSION-RELEASE of the package at PATH (gear --describe)."""
    words = subprocess.run(['gear', '--describe'], cwd=path, capture_output=True, text=True).stdout.split()
    return f'{words[1]}-{words[2]}' if len(words) >= 3 else ''


def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def consumers(names, directory, kinds):
    """Source packages depending on NAMES (without NAMES themselves and @norebuild users)."""
    rdeps = rdeps_module()
    found = set()
    for name in names:
        record = rdeps.cached(directory, name, acl=True) if 'acl' in rdeps.cached.__code__.co_varnames \
            else rdeps.cached(directory, name)
        for kind in kinds:
            for entry in record.get(kind, []):
                if '@norebuild' not in entry:
                    found.add(re.sub(r'\[.*\]$', '', entry))
    return sorted(found - set(names))


def create(main, directory, kinds, dry_run, force=False, sample=0):
    info = task_info(main)
    if not info:
        sys.exit(f'task {main}: not found')
    gear = [(i['pkgname'], i['tag']) for i in info.get('items', []) if i.get('type') == 'repo' and i.get('tag')]
    srpms, skipped = [], []
    for item in info.get('items', []):
        if item.get('type') == 'repo':
            continue
        directory_ = package_dir(item.get('pkgname') or '')
        evr = (item.get('srpm') or '').removesuffix('.src.rpm')
        if directory_ and evr == f"{item.get('pkgname')}-{describe(directory_)}":
            srpms.append((item['pkgname'], directory_))
        else:
            skipped.append(item.get('srpm') or item.get('pkgname'))
    names = [i['pkgname'] for i in info.get('items', []) if i.get('pkgname')]
    rebuilds = consumers(names, directory, kinds)
    if sample and len(rebuilds) > sample:  # a test of a few: spread over the (sorted) list, not just its head
        step = len(rebuilds) / sample
        rebuilds = [rebuilds[int(i * step)] for i in range(sample)]
    print(f'#{main}: copy {", ".join([f"{n}.git={t}" for n, t in gear] + [f"{n} (src.rpm from {d})" for n, d in srpms]) or "-"}'
          + (f'; skipped (src.rpm): {", ".join(skipped)}' if skipped else '')
          + f'\nrebuild ({len(rebuilds)}): {" ".join(rebuilds[:30]) or "-"}' + (' ...' if len(rebuilds) > 30 else ''))
    if not rebuilds:
        print('no consumers: nothing to test')
        return 0
    limit = int(settings.get('RDEPS_TASK_MAX') or 100)
    if len(rebuilds) > limit and not force:
        print(f'{len(rebuilds)} consumers > RDEPS_TASK_MAX={limit}: not created (--force, --build-only/--runtime-only '
              'or a subset decided by the user)', file=sys.stderr)
        return 5
    if dry_run:
        return 0
    with locked(directory / 'evidence/rdeps-tasks.json', {}) as records:
        old = records.get(str(main))
        if old and not old.get('removed'):
            sys.exit(f'test rebuild task #{old["task"]} for #{main} already exists')
    code, output = gita('new', 'sisyphus')
    match = re.search(r'#?(\d{5,})', output)
    if code or not match:
        sys.exit(f'gita new failed: {output[-500:]}')
    task = int(match[1])
    for name, tag in gear:
        code, output = gita('add', str(task), 'build', f'{name}.git={tag}')
        if code:
            sys.exit(f'#{task}: gita add {name}.git={tag} failed: {output[-300:]}')
    for name, path in srpms:
        result = subprocess.run(['rpmbs', '-B', '-a', str(task), '-S'], cwd=path, capture_output=True, text=True,
                                timeout=1800)
        if result.returncode:
            sys.exit(f'#{task}: rpmbs -S for {name} failed: {(result.stdout + result.stderr)[-300:]}')
    for name in rebuilds:
        code, output = gita('add', str(task), 'rebuild', name)
        if code:
            print(f'#{task}: rebuild {name} not added: {output[-200:]}', file=sys.stderr)
    code, output = gita('run', str(task), '-m', MESSAGE)
    with locked(directory / 'evidence/rdeps-tasks.json', {}) as records:
        records[str(main)] = {'task': task, 'packages': [f'{n}={t}' for n, t in gear] + [n for n, _ in srpms],
                              'rebuilds': rebuilds,
                              'skipped': skipped, 'created': now(), 'state': 'NEW' if code else 'AWAITING',
                              'failed': [], 'run': output[-300:]}
    print(f'test rebuild task #{task} for #{main}: {len(rebuilds)} rebuilds, run rc={code}')
    return 0


def status(directory, mains):
    with locked(directory / 'evidence/rdeps-tasks.json', {}) as records:
        for main, record in records.items():
            if (mains and main not in mains) or record.get('removed'):
                continue
            info = task_info(record['task']) or {}
            record['state'] = info.get('state') or record.get('state')
            record['failed'] = sorted({i.get('pkgname') or '?' for i in info.get('items', [])
                                       if any(v == 'failed' for v in (i.get('build') or {}).values())})
            record['checked'] = now()
            print(f"#{main}: test rebuild #{record['task']} {record['state']}"
                  + (f", failed: {' '.join(record['failed'])}" if record['failed'] else ''))
    return 0


def due(records, mains=()):
    """[(main, record, main state)] whose test task may go: MAIN is DONE (or gone), the test task is not committed."""
    found = []
    for main, record in records.items():
        if record.get('removed') or (mains and main not in mains):
            continue
        state = (task_info(int(main)) or {}).get('state')
        if state not in (None, 'DONE'):
            continue
        test_state = (task_info(record['task']) or {}).get('state')
        if test_state in ('DONE', 'COMMITTING'):
            print(f"#{record['task']} is {test_state}: not removed", file=sys.stderr)
            continue
        found.append((main, record, state))
    return found


def cleanup(directory, mains=(), dry_run=False, as_json=False):
    if dry_run:  # read only: what a cleanup would remove now
        try:
            records = json.loads((directory / 'evidence/rdeps-tasks.json').read_text())
        except (OSError, ValueError):
            records = {}
        found = due(records, mains)
        if as_json:
            print(json.dumps([{'main': int(main), 'task': record['task'], 'state': state} for main, record, state in found]))
        for main, record, state in ([] if as_json else found):
            print(f"#{main} {state or 'gone'}: test rebuild #{record['task']} would be removed")
        return 0
    with locked(directory / 'evidence/rdeps-tasks.json', {}) as records:
        for main, record, state in due(records, mains):
            # cancel a still running test task, wait a little for girar to unlock it; the next run retries
            if remove(record['task'], timeout=60, log=lambda text: print(text, file=sys.stderr)):
                record['removed'] = now()
                print(f"#{main} {state or 'gone'}: test rebuild #{record['task']} removed")
            time.sleep(1)
    return 0


def main():
    netlog.enable()  # log external requests (urllib, eget, ssh) with the caller
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='command', required=True)
    p = sub.add_parser('create')
    p.add_argument('main', type=int)
    kind = p.add_mutually_exclusive_group()
    kind.add_argument('--build-only', action='store_true')
    kind.add_argument('--runtime-only', action='store_true')
    p.add_argument('--dry-run', action='store_true')
    p.add_argument('--force', action='store_true')
    p.add_argument('--sample', type=int, default=0, help='rebuild only N consumers spread over the list (a test of a few)')
    p.add_argument('--queue', type=Path)
    p = sub.add_parser('status')
    p.add_argument('mains', nargs='*')
    p.add_argument('--queue', type=Path)
    p = sub.add_parser('cleanup')
    p.add_argument('mains', nargs='*')
    p.add_argument('--dry-run', action='store_true')
    p.add_argument('--json', action='store_true')
    p.add_argument('--queue', type=Path)
    args = parser.parse_args()
    directory = args.queue or settings.require_queue()
    if args.command == 'create':
        kinds = ['build'] if args.build_only else ['runtime'] if args.runtime_only else ['build', 'runtime']
        return create(args.main, directory, kinds, args.dry_run, args.force, args.sample)
    if args.command == 'status':
        return status(directory, args.mains)
    return cleanup(directory, args.mains, args.dry_run, args.json)


if __name__ == '__main__':
    sys.exit(main())
