#!/usr/bin/python3
"""Put a girar task on the review board ("Задачи на проверку").

Usage:
  board-card.py TASK --from-task [--comment TEXT] [--level L]   packages, versions and comment from girar:
                for tasks sent without a card (branch backports, tasks made by hand or by scripts)
  board-card.py TASK --package "NAME OLD -> NEW" [--package ...] --dir PKGDIR [--dir ...]
                --level new|version|spec|rework|removal|test --comment TEXT [--history NAME ...] [--replace]
  Calling it again for the same task ADDS the given packages to the card (packages join a task one by one);
  --replace writes the card anew.
                [--upstream 'TITLE|PROJECT|BUG,...' ...] [UPDATE_QUEUE]

Every task sent to girar for review needs a card: without it the task is only
in "Остальные задачи", the queue does not learn about it (queue-sync-tasks.py
reads the cards) and the package stays "built"/"in progress". The card is
replaced when the task is already on the board. --history defaults to the
package names. Then run bin/queue-sync-tasks.py. A package built in Sisyphus
from src.rpm (bin/package-source.py) but sent from git is marked on the card
and the exit code is 3: resend it with rpmbs -B -a TASK -S. A task the user put on hold
and that must not show up as "Карточка не заведена": --hide (drops the card).
"""

import argparse
import re
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


sys.path.insert(0, str(Path(__file__).resolve().parent))
from jsonstore import locked  # noqa: E402
import netlog  # noqa: E402
import settings  # noqa: E402
import stapel_data  # noqa: E402 - screenshots and package tests of packboat-stapel: data only
OWN_REPOS = {ROOT, settings.agents_dir(), settings.stapel_dir()}  # the board's and its agents' repositories


def source_warnings(task):
    """Packages built in Sisyphus from src.rpm (bin/package-source.py) but sent to TASK from git."""
    import importlib.util
    from girar_tasks import task_full
    spec = importlib.util.spec_from_file_location('package_source', Path(__file__).resolve().parent / 'package-source.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    data = task_full(task)
    if data.get('repo') != 'sisyphus':
        return []
    warnings = []
    for sub in (data.get('subtasks') or {}).values():
        name = sub.get('pkgname') or (sub.get('dir') or '').rstrip('/').rsplit('/', 1)[-1].removesuffix('.git')
        if sub.get('type') != 'repo' or not name:
            continue
        row = module.package_source(name)
        if row['source'] == 'srpm':
            warnings.append(f"{name}: пакет собирается в Sisyphus из src.rpm ({row['evidence']}), "
                            f"а отправлен git-ом — переотправить rpmbs -B -a {task} -S")
    return warnings


def task_packages(task):
    """Card lines of a girar task: "NAME OLD -> NEW" (old = the version in the task's repository now,
    branch tasks end with " (BRANCH)"), plus copies, rebuilds and deletions; and the task message."""
    from altrepo_sync import versions
    from girar_tasks import task_full
    data = task_full(task)
    if not data:
        raise SystemExit(f'task {task}: unknown to girar')
    branch = data.get('repo') or 'sisyphus'
    subtasks = [sub for _, sub in sorted((data.get('subtasks') or {}).items(), key=lambda item: int(item[0]))]

    def name_of(sub):
        # an srpm subtask has no pkgname until it is built (perl-libnet branch tasks got empty cards)
        srpm = re.fullmatch(r'(.+)-[^-]+-[^-]+\.src\.rpm', sub.get('srpm') or '')
        return (sub.get('pkgname') or sub.get('package') or sub.get('copy_repo') or sub.get('rebuild_from')
                or (sub.get('dir') or '').rstrip('/').rsplit('/', 1)[-1].removesuffix('.git')
                or (srpm[1] if srpm else ''))
    current = versions([name_of(sub) for sub in subtasks if name_of(sub)])
    suffix = '' if branch == 'sisyphus' else f' ({branch})'
    lines = []
    for sub in subtasks:
        name = name_of(sub)
        if not name:
            continue
        kind = sub.get('type')
        if kind == 'delete':
            lines.append(f'{name} (delete){suffix}')
        elif kind == 'copy':
            lines.append(f'{name} (copy from {sub.get("copy_repo") or "sisyphus"}){suffix}')
        elif kind == 'rebuild':
            lines.append(f'{name} (rebuild){suffix}')
        else:
            old = next((f"{v['version']}-{v['release']}" for v in (current.get(name) or {}).get('versions', [])
                        if v.get('branch', '').lower() == branch.lower()), None)
            new = sub.get('tag_name') or (sub.get('srpm') or '').removesuffix('.src.rpm').removeprefix(name + '-')
            lines.append(f'{name} {old} -> {new}{suffix}' if old else f'{name} -> {new}{suffix}')
    notes = [note for sub in subtasks if sub.get('type') not in ('delete', 'copy', 'rebuild')
             for note in [changelog_since(name_of(sub), sub.get('tag_name'),
                                          current.get(name_of(sub)), branch)] if note]
    return lines, data.get('message') or '', notes


def with_versions(task, packages):
    """A bare «NAME» (an agent passed --package NAME) becomes the task's «NAME OLD -> NEW» line: the card
    showed «perl-DateTime -> 1.68-alt1» as if it were a new package (#440584, 2026-11-20)."""
    try:
        lines = task_packages(task)[0]
    except (SystemExit, Exception) as error:  # network: keep the name, say why the versions are missing
        print(f'WARNING: task {task}: versions unknown ({error}); pass --package "NAME OLD -> NEW"', file=sys.stderr)
        return packages
    by_name = {line.split()[0]: line for line in lines}
    result = []
    for line in packages:
        if len(line.split()) == 1 and line not in by_name:
            print(f'WARNING: {line}: not in task {task}; pass --package "NAME OLD -> NEW"', file=sys.stderr)
        result.append(by_name.get(line, line) if len(line.split()) == 1 else line)
    return result


def changelog_since(name, tag, current, branch):
    """%changelog entries of the spec at TAG that are newer than the version in BRANCH: what the task
    brings, for a card made after the fact (local checkout of the package; '' without one)."""
    import subprocess
    directory = settings.package_dir(name) if tag else None
    if not directory:
        return ''
    spec = subprocess.run(['git', '-C', str(directory), 'show', f'{tag}:{name}.spec'], capture_output=True, text=True)
    if spec.returncode or '%changelog' not in spec.stdout:
        return ''
    old = next((f"{v['version']}-{v['release']}" for v in (current or {}).get('versions', [])
                if v.get('branch', '').lower() == branch.lower()), None)
    entries = []
    for entry in re.split(r'\n(?=\* )', spec.stdout.split('%changelog', 1)[1].strip()):
        header = entry.splitlines()[0] if entry else ''
        if old and re.search(rf'\s(\d+:)?{re.escape(old)}\s*$', header):
            break
        entries.append(entry.strip())
    return f'{name}:\n' + '\n\n'.join(entries[:12]) if entries else ''


def unproposed_patches(card):
    """Warn about patches added by this release with no «upstream» entry on the card: every fix of
    ours that upstream could take is proposed as a PR (docs/rules.md); none needed - say so in history."""
    for directory in card.get('dirs') or []:
        added = subprocess.run(['git', '-C', directory, 'diff', '--name-only', '--diff-filter=A',
                                'gear/sisyphus...HEAD', '--', '*.patch', '*.diff'],
                               capture_output=True, text=True).stdout.split()
        if added:
            print(f"WARNING: {Path(directory).name}: new patches {', '.join(added)} but no upstream entry on the card: "
                  "add --upstream 'TITLE|PROJECT|BUG,...' for each fix upstream can take "
                  "(a backport of an upstream commit: board-record.py upstream --by upstream), "
                  "or write in history why none goes upstream", file=sys.stderr)


def main():
    netlog.enable()  # log external requests (urllib, eget, ssh) with the caller
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('task', type=int)
    parser.add_argument('--package', action='append')
    parser.add_argument('--from-task', action='store_true',
                        help='packages (and the comment, unless given) from the girar task itself')
    parser.add_argument('--dir', action='append', default=[])
    parser.add_argument('--level', choices=('new', 'version', 'spec', 'rework', 'removal', 'test'))
    parser.add_argument('--upstream', action='append',
                        help='"TITLE|PROJECT|BUG,..." fix made in the package that should go upstream as a PR')
    parser.add_argument('--comment')
    parser.add_argument('--history', action='append')
    parser.add_argument('--replace', action='store_true',
                        help='replace the card (by default packages are added to an existing card of the task)')
    parser.add_argument('--hide', action='store_true', help='user hold: remove the card, never show the task')
    parser.add_argument('directory', nargs='?')
    args = parser.parse_args()
    if args.from_task:
        packages, message, notes = task_packages(args.task)
        try:  # an existing card keeps its comment: the default text is only for a task without a card
            existing = any(int(t['task']) == args.task for t in __import__('board_store').read(
                settings.queue_arg(args.directory) / 'review-board.json').get('tasks', []))
        except (OSError, ValueError):
            existing = False
        args.package = (args.package or []) + packages
        args.comment = '' if existing and not args.comment else ((args.comment or ((f'{message}. ' if message else '')
                                         + 'Карточка по задаче girar (board-card.py --from-task): описание и проверки — '
                                           'в истории пакетов и логах задачи.'))
                        + ''.join(f'\n\nChangelog {note}' for note in notes))
        args.level = args.level or 'version'
    elif not args.hide and not (args.package and args.level and args.comment):
        parser.error('--package, --level and --comment are required (or --from-task)')
    args.package = args.package or []
    if not args.hide and any(len(line.split()) == 1 for line in args.package):
        args.package = with_versions(args.task, args.package)
    if args.hide:  # the card is dropped: nothing of it is needed
        args.comment, args.level = args.comment or '', args.level or 'version'
    directory = settings.queue_arg(args.directory)
    path = directory / 'review-board.json'
    try:
        args.source_warnings = [] if args.hide else source_warnings(args.task)
    except Exception as error:  # network: the card matters more than the check
        args.source_warnings = []
        print(f'source check failed: {error}', file=sys.stderr)
    args.screenshot_queue = directory
    with locked(path, {'tasks': []}) as board:
        update_card(board, args)
        card = next((t for t in board.get('tasks', []) if int(t['task']) == args.task), None)
    if card:  # agents want to see that the card is there
        print(f"card #{args.task}: {'; '.join(card.get('packages', [])) or '-'} · level {card.get('level')}"
              + (f" · upstream {len(card['upstream'])}" if card.get('upstream') else ''))
    elif args.hide:
        print(f'card #{args.task}: hidden')
    for warning in (card or {}).get('screenshot_warnings', []):
        print(f'WARNING: {warning}', file=sys.stderr)
    for warning in args.source_warnings:
        print(f'WARNING: {warning}', file=sys.stderr)
    return 3 if args.source_warnings else 0


def new_package(line):
    """«NAME -> VER», «NAME (new) -> VER», «NAME new -> VER», «NAME - -> VER», «NAME VER (new package)»."""
    return bool(re.match(r'\S+ (\((new|new package)\) |new |- )?-> ', line) or re.match(r'\S+ \S+ \(new package\)', line))


def screenshot_warnings(card, queue):
    covered = {r['package'] for r in stapel_data.screenshot_pairs(stapel_data.screenshots(queue))
               if r['task'] == card['task']}
    index = stapel_data.tests_index()
    warnings = []
    for directory in card.get('dirs', []):
        path = Path(directory)
        name = path.name
        gui = (stapel_data.specific_test(name, index) or ('',))[0] == 'gui'
        tracked = subprocess.run(['git', '-C', directory, 'ls-files'], capture_output=True, text=True)
        gui = gui or any(f.endswith('.desktop') for f in tracked.stdout.splitlines())
        if not gui or name in covered:
            continue
        # Match the release review base; HEAD alone would miss the separate patch commits.
        base = subprocess.run(['git', '-C', directory, 'merge-base', 'HEAD', 'gear/sisyphus'],
                              capture_output=True, text=True).stdout.strip()
        if not base:
            base = subprocess.run(['git', '-C', directory, 'hash-object', '-t', 'tree', '--stdin'],
                                  input='', capture_output=True, text=True).stdout.strip()
        diff = subprocess.run(['git', '-C', directory, 'diff', '--name-only', base, 'HEAD', '--', '*.patch', '*.diff'],
                              capture_output=True, text=True)
        if diff.stdout.strip():
            warnings.append(f'{name}: GUI-исправление без скриншотов до/после')
    return warnings


def diff_level(line, dirs, queue=None):
    """The level the packaging diff of «NAME OLD -> NEW» needs at least, as update-facts.py of alt-packaging-agents
    decided it: 'rework' (big spec diff touching BuildRequires/%files/Patch/Source, or a broken commit structure),
    'spec' (any spec change besides Version/Release, or commits besides import + spec), else 'version'.
    Read from the facts it saved (`update-facts.py PKGDIR BASE --queue UPDATE_QUEUE`: evidence/facts/NAME.json) for
    the current HEAD of the checkout; None when unknown (no checkout, no facts or facts of another commit).
    An agent may not call such an update «simple» (python3-module-cliff #438794: three patches dropped,
    .gear/rules changed, card said «простое обновление»)."""
    match = re.match(r'(\S+)\s+(\S+)\s*->', line)
    if not match:
        return None
    name, old = match[1], match[2]
    directory = next((d for d in dirs if Path(d).name == name), None) or settings.package_dir(name)
    if not directory:
        return None
    try:
        facts = json.loads((Path(queue or settings.require_queue()) / 'evidence/facts' / f'{name}.json').read_text())
        head = subprocess.run(['git', '-C', str(directory), 'rev-parse', 'HEAD'], capture_output=True,
                              text=True).stdout.strip()
    except (OSError, ValueError, SystemExit):
        return None
    if not head or not head.startswith(str(facts.get('head') or '-')) or \
            not str(facts.get('old') or '').split(':')[-1].startswith(old.split(':')[-1].split('-alt')[0]):
        return None
    diff, commits = facts.get('spec_diff') or {}, facts.get('commits') or {}
    if diff.get('error') or commits.get('error'):
        return None
    if diff.get('heavy') or commits.get('structure_broken'):
        return 'rework'
    return 'spec' if diff.get('count') or not commits.get('clean_structure') else 'version'


def update_card(board, args):
    # every package new ("NAME -> VER" without an old version, or "(new package)"): the card is a new package
    # («NAME (new) -> VER», «NAME new -> VER», «NAME - -> VER» too)
    if args.level in ('version', 'spec') and all(new_package(line) for line in args.package):
        args.level = 'new'
    if not args.dir:  # the card's «Diff коммита» needs the checkouts: find them when not given
        args.dir = [str(d) for d in (settings.package_dir(line.split()[0]) for line in args.package) if d]
    # a relative --dir (an agent passes «.» from the package checkout) would point at the board's own directory
    args.dir = [str(Path(d).resolve()) for d in args.dir]
    # the board's own repository (an agent passes it when it adds a package test there) is not a package:
    # «Diff коммита» would show the board's last commit
    for d in [d for d in args.dir if Path(d) in OWN_REPOS]:
        print(f'WARNING: --dir {d} is the board repository, not a package checkout: dropped', file=sys.stderr)
    args.dir = [d for d in args.dir if Path(d) not in OWN_REPOS]
    # «Diff коммита» needs package checkouts: a group directory (dotnet/9.0) or a non-git path shows nothing
    for d in [d for d in args.dir if not (Path(d) / '.git').exists()]:
        print(f'WARNING: --dir {d} is not a git checkout of a package: «Diff коммита» will be empty; '
              'pass one --dir per package checkout', file=sys.stderr)
    if args.level in ('version', 'spec'):  # the diff decides the floor, not the agent's word
        order = ('version', 'spec', 'rework')
        for line in args.package:
            floor = diff_level(line, args.dir, args.screenshot_queue)
            if not floor and re.match(r'\S+\s+\S+\s*->', line):
                # the exact command (decision of lav, 2026-11-28): the checkout of this package, BASE the previous
                # release commit (gear/sisyphus), the script of the packaging agents (PACKAGING_AGENTS_DIR)
                name = line.split()[0]
                pkgdir = next((d for d in args.dir if Path(d).name == name), args.dir[0] if len(args.dir) == 1 else 'PKGDIR')
                print(f'WARNING: {line}: no update-facts evidence for the current HEAD, level {args.level} is unchecked: '
                      f'run {settings.agents_dir()}/scripts/update-facts.py {pkgdir} gear/sisyphus --name {name} '
                      f'--queue {args.screenshot_queue} (BASE: the previous release commit; gear/sisyphus for an update '
                      'of a published package) and this command again', file=sys.stderr)
            if floor and order.index(floor) > order.index(args.level):
                print(f'WARNING: {line}: level {args.level} -> {floor}: the packaging diff is more than '
                      f'{"a version bump" if args.level == "version" else "spec fixes"} (update-facts.py of alt-packaging-agents)',
                      file=sys.stderr)
                args.level = floor
    card = {'task': args.task, 'packages': args.package, 'dirs': args.dir, 'level': args.level,
            'comment': args.comment, 'history': args.history or [p.split()[0] for p in args.package]}
    if getattr(args, 'source_warnings', None):
        card['source_warnings'] = args.source_warnings
    tasks = board.setdefault('tasks', [])
    old = next((t for t in tasks if int(t['task']) == args.task), None)
    if old and not getattr(args, 'replace', False):
        # packages join a task one by one: keep the ones already on the card (a line of the same package is
        # replaced by the new one), the same for dirs and histories; the strongest level wins
        # a resend into the same task names the release already in it («NAME 1.2-alt1 -> 1.2-alt1»):
        # the card keeps its line against the repository (chimbabenchcl #439429 turned «new» into «rework»)
        old_lines = {line.split()[0]: line for line in old.get('packages', [])}
        card['packages'] = [old_lines.get(m[1], line) if (m := re.match(r'(\S+)\s+(\S+)\s*->\s*(\S+)$', line))
                            and m[2] == m[3] else line for line in card['packages']]
        if old.get('level') == 'new' and all(new_package(line) for line in card['packages']):
            card['level'] = 'new'  # a reworked new package is still a new package
        names = {line.split()[0] for line in card['packages']}
        card['packages'] =[line for line in old.get('packages', []) if line.split()[0] not in names] + card['packages']
        card['dirs'] = [d for d in dict.fromkeys(old.get('dirs', []) + card['dirs']) if Path(d) not in OWN_REPOS]
        card['history'] = list(dict.fromkeys(old.get('history', []) + card['history']))
        if old.get('comment') and card['comment'] not in old['comment']:  # each package adds its note
            card['comment'] = old['comment'] + '\n\n' + card['comment']
        elif old.get('comment'):
            card['comment'] = old['comment']
        order = ('new', 'version', 'spec', 'rework')
        # a new package stays «new» (only a requested rework is stronger); otherwise the strongest level wins
        if old.get('level') in order and card['level'] in order and order.index(old['level']) > order.index(card['level']) \
                and not (card['level'] == 'new' and old['level'] != 'rework'):
            card['level'] = old['level']
    # a test task (what breaks without a package...): never for a commit, stays so; only --replace with
    # another level corrects a card marked «test» by mistake (mailman-web #439426, a real release)
    if args.level == 'test' or old and old.get('level') == 'test' and not (getattr(args, 'replace', False) and args.level):
        card['level'] = 'test'
    elif card['packages'] and all(re.search(r'->\s*removal$|\(delete\)', line) for line in card['packages']):
        card['level'] = 'removal'  # only deletions («NAME VER -> removal»): nothing to review in a spec
    for key in ('rework', 'answers', 'upstream', 'bug_deps'):  # user requests, answers and upstream fixes survive a card update
        if old and old.get(key):
            card[key] = old[key]
    for fix in [f for f in args.upstream or [] if f.strip('| ')]:  # "TITLE|PROJECT|BUG,BUG" - a fix worth an upstream PR (an empty value is skipped)
        title, _, rest = fix.partition('|')
        project, _, bugs = rest.partition('|')
        entries = card.setdefault('upstream', [])
        if not any(entry['title'] == title for entry in entries):
            entries.append({'title': title, 'project': project, 'status': 'proposed',
                            'bugs': [int(b) for b in bugs.split(',') if b.strip().isdigit()]})
    if not args.hide:
        from board_patch_proposals import sync_card
        sync_card(card)
    card['screenshot_warnings'] = screenshot_warnings(card, getattr(args, 'screenshot_queue', settings.update_queue()))
    tasks[:] = [t for t in tasks if int(t['task']) != args.task] + ([] if args.hide else [card])
    if args.hide:
        board['hidden'] = sorted(set(board.get('hidden', [])) | {args.task})
    if not args.hide and not card.get('upstream'):
        unproposed_patches(card)



if __name__ == '__main__':
    sys.exit(main())
