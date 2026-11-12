#!/usr/bin/python3
"""Questions for the user on the review board ("Требуется решение").

Usage:
  board-decision.py add --title T --text TEXT [--option O ...] [--package P ...] [--task N] [--id ID]
                        [--until-done TASK [--done-option O]] [UPDATE_QUEUE]
  board-decision.py list [--all] [UPDATE_QUEUE]
  board-decision.py close ID [UPDATE_QUEUE]
  board-decision.py rework-done TASK --note TEXT [UPDATE_QUEUE]
  board-decision.py rework-note TASK --note TEXT [UPDATE_QUEUE]

Every question that needs the user's decision goes here instead of (or in addition
to) the chat: the first --option is the recommendation. The answer (option and/or
comment) comes back as event "decision" in review-events.jsonl, is stored in the
item and appended to history/PKG.md of every --package. `close` removes an item
that became moot. `rework-done` marks a "Переделать" request of a review card as done
(the Commit button stays blocked while a rework is requested/working): run it after
every resend that answers a rework. `rework-note` puts an answer on the card at once while the work goes on
(status «в работе»: the answer to a question in the request, what is being done). Every request keeps its
answer on the card (`answers`, keyed by the request time): older ones stay under «Прежние переделки», so the
result is read on the card, not in the history. UPDATE_QUEUE defaults to the newest manifests/updates-*.

A question that waits for a girar task to be committed («ответь, когда #N закоммитят») names it with
--until-done N: the board answers it itself with --done-option (default: the first option) once the task is
DONE (user «auto:task-done»), and the answer goes on as the usual «decision» event. Without it the board
still recognizes an option «Закоммитил #N …». perl-HTTP-Body: the question waited for #440263 long after
it was DONE (lav 2026-11-12: «нет связи между вопросом и задачей»).
"""

import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'scripts'))
import settings  # noqa: E402


def answered_ids(queue, source_event):
    """Question ids of the event SOURCE_EVENT whose answers the job ledger has already taken."""
    if not source_event:
        return set()
    try:
        import board_ledger
        with board_ledger.snapshot(queue) as view:
            row = view.event(source_event)
    except Exception:  # no ledger for this queue: nothing taken
        return set()
    return set((row or {}).get('answers') or [])

def board_path(directory):
    directory = directory or settings.require_queue()
    return Path(directory) / 'review-board.json'


_LOCK = None


def load(path):
    """Read the board holding its lock (jsonstore protocol) until the process exits."""
    global _LOCK
    import fcntl
    _LOCK = open(path.with_name(path.name + '.lock'), 'w')
    fcntl.flock(_LOCK, fcntl.LOCK_EX)
    from board_store import read
    return read(path)


def save(path, board):
    from board_store import write
    write(path, board)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='command', required=True)
    add = sub.add_parser('add')
    add.add_argument('--title', required=True)
    add.add_argument('--text', required=True)
    add.add_argument('--option', action='append', default=[])
    add.add_argument('--package', action='append', default=[])
    add.add_argument('--task', type=int)
    add.add_argument('--branch', default='sisyphus', help='the repository the question is about (p11, c11f1...; default sisyphus)')
    add.add_argument('--id')
    add.add_argument('--if-absent', action='store_true', help='preserve an existing question, including its answer')
    add.add_argument('--refresh-unanswered', action='store_true', help='refresh text/options only while no answer exists')
    add.add_argument('--source-event', help='original execution event fingerprint')
    add.add_argument('--source-job', help='original dispatcher job ID')
    add.add_argument('--diagnostic-job', help='read-only diagnostic job ID')
    add.add_argument('--until-done', type=int, help='girar task: answer the question by itself once it is DONE')
    add.add_argument('--done-option', help='the answer given when --until-done is DONE (default: the first option)')
    add.add_argument('directory', nargs='?')
    show = sub.add_parser('list')
    show.add_argument('--all', action='store_true', help='answered ones too')
    show.add_argument('directory', nargs='?')
    branch = sub.add_parser('branch', help='set the repository an existing question is for')
    branch.add_argument('id')
    branch.add_argument('branch')
    branch.add_argument('directory', nargs='?')
    close = sub.add_parser('close')
    close.add_argument('id')
    close.add_argument('--if-unanswered', action='store_true')
    close.add_argument('directory', nargs='?')
    for command in ('rework-done', 'rework-note'):
        done = sub.add_parser(command)
        done.add_argument('task', type=int)
        done.add_argument('--note', required=True)
        done.add_argument('directory', nargs='?')
    args = parser.parse_args()
    path = board_path(args.directory)
    if args.command in ('rework-done', 'rework-note'):  # «Переделать» on a task without a card: make it from girar first (before the lock)
        try:
            has_card = any(int(t['task']) == args.task for t in json.loads(path.read_text()).get('tasks', []))
        except (OSError, ValueError):
            has_card = True
        if not has_card:
            import subprocess
            subprocess.run([sys.executable, str(Path(__file__).with_name('board-card.py')), str(args.task), '--from-task',
                            str(path.parent)], check=False, timeout=300)
    board = load(path)
    decisions = board.setdefault('decisions', [])
    if args.command == 'add':
        ident = args.id or re.sub(r'[^a-z0-9]+', '-', ('-'.join(args.package) or args.title).lower()).strip('-')[:40]
        existing = next((d for d in decisions if d['id'] == ident), None)
        # --if-absent keeps an open question or the answered one of the same work; an old answer to another
        # question under that id is not this question (matrix-synapse order #115: a p10 answer hid it)
        job = os.environ.get('PACKBOAT_JOB') or args.source_job
        if existing and existing.get('answer') and not (
                (args.source_event and existing.get('source_event') == args.source_event)
                or (job and existing.get('source_job') == job)):
            existing = None
        if args.if_absent and existing:
            if args.refresh_unanswered and not existing.get('answer'):
                changes = dict(title=args.title, text=args.text, options=args.option)
                if any(existing.get(key) != value for key, value in changes.items()):
                    existing.update(changes)
                    save(path, board)
            print(ident)
            return 0
        same = next((d for d in decisions if d['id'] == ident and not d.get('answer')), None)
        if same and same.get('title') == args.title:
            sys.exit(f'open question {ident} already exists')
        # a worker asking again in other words and without its event (mpage / mpage-2): the answer would miss
        # the event; a really different question about the package names its own --id
        if same and same.get('source_event') and not args.source_event and not args.id:
            sys.exit(f'open question {ident} about {", ".join(args.package) or "this"} is already waiting for the user '
                     f'({same["title"]}): update it with --id {ident} --if-absent --refresh-unanswered, '
                     f'or give a different question its own --id')
        # An id once answered names that answer: the executor adopts every answer once (board_ledger.grant)
        # and finds its worker's question by an id not answered yet, so a new question takes a new id;
        # so does another question about the same package while the first one is open (the id printed is the real one).
        used = {d['id'] for d in decisions if d.get('answer') or d is same} | answered_ids(path.parent, args.source_event)
        base, n = ident, 1
        while ident in used:
            n += 1
            ident = f'{base}-{n}'
        decisions[:] = [d for d in decisions if d['id'] != ident]
        decisions.append({'id': ident, 'title': args.title, 'text': args.text, 'options': args.option,
                          'packages': args.package, 'task': args.task, 'branch': args.branch,
                          'at': datetime.now(timezone.utc).isoformat(timespec='seconds')})
        if args.source_event:
            decisions[-1]['source_event'] = args.source_event
        if args.until_done:
            decisions[-1]['until_done'] = args.until_done
            decisions[-1]['done_option'] = args.done_option or (args.option[0] if args.option else 'задача закоммичена')
        if os.environ.get('PACKBOAT_JOB'):
            # a dispatcher worker: its answer resumes this job. The environment wins over a typed
            # --source-job: a worker once mistyped the long id and the executor, not finding the
            # question, asked the same one again (python3-module-httplib2, 2026-10-31)
            args.source_job = os.environ['PACKBOAT_JOB']
        for key in ('source_job', 'diagnostic_job'):
            if getattr(args, key):
                decisions[-1][key] = getattr(args, key)
        save(path, board)
        print(ident)
    elif args.command == 'list':
        for d in decisions:
            if args.all or not d.get('answer'):
                state = f"answered: {d['answer']}" + (f" ({d.get('answer_text')})" if d.get('answer_text') else '') \
                    if d.get('answer') else 'open'
                print(f"{d['id']}: {d['title']} [{state}]")
    elif args.command in ('rework-done', 'rework-note'):
        card = next((t for t in board.get('tasks', []) if int(t['task']) == args.task), None)
        if not card:
            sys.exit(f'no review card for task {args.task} (and board-card.py --from-task could not make one)')
        events = path.parent / 'review-events.jsonl'
        text, asked, times = '', '', []
        for line in events.read_text().splitlines() if events.exists() else []:
            event = json.loads(line)
            if event.get('kind') == 'rework' and event.get('task') == args.task:
                text, asked = event.get('text', ''), event.get('at', '')
                times.append(asked)
        old = card.get('rework') or {}
        if old.get('note') and not old.get('asked'):  # an answer from before `answers`: keep it with its request
            before = [t for t in times if t <= old.get('at', '')]
            if before:
                card.setdefault('answers', {}).setdefault(before[-1], {'status': old.get('status', 'done'),
                                                                       'note': old['note'], 'at': old['at']})
        now = datetime.now(timezone.utc).isoformat(timespec='seconds')
        status = 'done' if args.command == 'rework-done' else 'working'
        if asked:  # the answer stays with its request when the next one comes
            card.setdefault('answers', {})[asked] = {'status': status, 'note': args.note, 'at': now}
        card['rework'] = {'status': status, 'at': now, 'asked': asked, 'text': text, 'note': args.note}
        save(path, board)
    elif args.command == 'branch':
        question = next((d for d in decisions if d['id'] == args.id), None)
        if not question:
            sys.exit(f'no question {args.id}')
        question['branch'] = args.branch
        save(path, board)
    else:
        if args.if_unanswered and any(d['id'] == args.id and d.get('answer') for d in decisions):
            sys.exit('Refusing to remove an answered question')
        before = len(decisions)
        decisions[:] = [d for d in decisions if d['id'] != args.id]
        if len(decisions) == before:
            sys.exit(f'no question {args.id}')
        save(path, board)
    return 0


if __name__ == '__main__':
    sys.exit(main())
