#!/usr/bin/python3
"""Put a girar task on the review board ("Задачи на проверку").

Usage:
  board-card.py TASK --package "NAME OLD -> NEW" [--package ...] --dir PKGDIR [--dir ...]
                --level new|version|spec|rework --comment TEXT [--history NAME ...] [--replace]
  Calling it again for the same task ADDS the given packages to the card (packages join a task one by one);
  --replace writes the card anew.
                [--upstream 'TITLE|PROJECT|BUG,...' ...] [UPDATE_QUEUE]

Every task sent to girar for review needs a card: without it the task is only
in "Остальные задачи", the queue does not learn about it (queue-sync-tasks.py
reads the cards) and the package stays "built"/"in progress". The card is
replaced when the task is already on the board. --history defaults to the
package names. Then run scripts/queue-sync-tasks.py. A package built in Sisyphus
from src.rpm (scripts/package-source.py) but sent from git is marked on the card
and the exit code is 3: resend it with rpmbs -B -a TASK -S. A task the user put on hold
and that must not show up as "Карточка не заведена": --hide (drops the card).
"""

import argparse
import re
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


sys.path.insert(0, str(Path(__file__).resolve().parent))
from jsonstore import locked  # noqa: E402
import netlog  # noqa: E402
import settings  # noqa: E402


def source_warnings(task):
    """Packages built in Sisyphus from src.rpm (scripts/package-source.py) but sent to TASK from git."""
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


def main():
    netlog.enable()  # log external requests (urllib, eget, ssh) with the caller
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('task', type=int)
    parser.add_argument('--package', action='append', required=True)
    parser.add_argument('--dir', action='append', default=[])
    parser.add_argument('--level', required=True, choices=('new', 'version', 'spec', 'rework'))
    parser.add_argument('--upstream', action='append',
                        help='"TITLE|PROJECT|BUG,..." fix made in the package that should go upstream as a PR')
    parser.add_argument('--comment', required=True)
    parser.add_argument('--history', action='append')
    parser.add_argument('--replace', action='store_true',
                        help='replace the card (by default packages are added to an existing card of the task)')
    parser.add_argument('--hide', action='store_true', help='user hold: remove the card, never show the task')
    parser.add_argument('directory', nargs='?')
    args = parser.parse_args()
    directory = Path(args.directory) if args.directory else settings.require_queue()
    path = directory / 'review-board.json'
    try:
        args.source_warnings = [] if args.hide else source_warnings(args.task)
    except Exception as error:  # network: the card matters more than the check
        args.source_warnings = []
        print(f'source check failed: {error}', file=sys.stderr)
    with locked(path, {'tasks': []}) as board:
        update_card(board, args)
    for warning in args.source_warnings:
        print(f'WARNING: {warning}', file=sys.stderr)
    return 3 if args.source_warnings else 0


def update_card(board, args):
    # every package new ("NAME -> VER" without an old version, or "(new package)"): the card is a new package
    if args.level in ('version', 'spec') and all(re.match(r'\S+ (->|\S+ \(new package\))', line) and
                                                not re.match(r'\S+ \S+ ->', line) for line in args.package):
        args.level = 'new'
    if not args.dir:  # the card's «Diff коммита» needs the checkouts: find them when not given
        args.dir = [str(d) for d in (settings.package_dir(line.split()[0]) for line in args.package) if d]
    card = {'task': args.task, 'packages': args.package, 'dirs': args.dir, 'level': args.level,
            'comment': args.comment, 'history': args.history or [p.split()[0] for p in args.package]}
    if getattr(args, 'source_warnings', None):
        card['source_warnings'] = args.source_warnings
    tasks = board.setdefault('tasks', [])
    old = next((t for t in tasks if int(t['task']) == args.task), None)
    if old and not getattr(args, 'replace', False):
        # packages join a task one by one: keep the ones already on the card (a line of the same package is
        # replaced by the new one), the same for dirs and histories; the strongest level wins
        names = {line.split()[0] for line in card['packages']}
        card['packages'] = [line for line in old.get('packages', []) if line.split()[0] not in names] + card['packages']
        card['dirs'] = list(dict.fromkeys(old.get('dirs', []) + card['dirs']))
        card['history'] = list(dict.fromkeys(old.get('history', []) + card['history']))
        if old.get('comment') and card['comment'] not in old['comment']:  # each package adds its note
            card['comment'] = old['comment'] + '\n\n' + card['comment']
        elif old.get('comment'):
            card['comment'] = old['comment']
        order = ('new', 'version', 'spec', 'rework')
        if old.get('level') in order and card['level'] in order and order.index(old['level']) > order.index(card['level']):
            card['level'] = old['level']
    for key in ('rework', 'upstream'):  # user requests and upstream fixes survive a card update
        if old and old.get(key):
            card[key] = old[key]
    for fix in args.upstream or []:  # "TITLE|PROJECT|BUG,BUG" - a fix worth an upstream PR
        title, _, rest = fix.partition('|')
        project, _, bugs = rest.partition('|')
        entries = card.setdefault('upstream', [])
        if not any(entry['title'] == title for entry in entries):
            entries.append({'title': title, 'project': project, 'status': 'proposed',
                            'bugs': [int(b) for b in bugs.split(',') if b.strip().isdigit()]})
    tasks[:] = [t for t in tasks if int(t['task']) != args.task] + ([] if args.hide else [card])
    if args.hide:
        board['hidden'] = sorted(set(board.get('hidden', [])) | {args.task})



if __name__ == '__main__':
    sys.exit(main())
