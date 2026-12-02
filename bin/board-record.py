#!/usr/bin/python3
"""Records of the review board, written by script instead of ad-hoc JSON edits by agents.

Usage (UPDATE_QUEUE defaults to the newest manifests/updates-*):
  board-record.py bug ID... --status S [--task N] [--note TEXT] [--draft TEXT] [--package NAME]
      evidence/bug-fix.json: result of «Решить» (status: sent, fixed, fixed-in-task, not-reproduced,
      not-a-bug, needs-user, open, held); --draft is the Russian reply shown in «Мои баги»;
      --reply-after TASK (user decision only): a requested reply went stale, send the draft after TASK;
      --unschedule drops a reply scheduled after a wrong task (the draft stays)
  board-record.py ftbfs NAME --status S [--task N] [--note TEXT] [--evr EVR] | --remove
      evidence/ftbfs-fix.json: result of «Исправить» on the FTBFS page (sent, held, fixed);
      --remove drops a record written by mistake
  board-record.py upstream TASK --title T --project OWNER/REPO [--bugs N,N] [--status S] [--pr URL] [--note TEXT]
      review-board.json card TASK, list "upstream" (matched by title): fix worth an upstream PR;
      status proposed | pr-requested | prepared | needs-user | pr | sent | link-requested | linked | merged
      | closed (PR closed unmerged) | declined | not-sent | not-needed (only our packaging needs it)
      | archived (upstream repository archived/dead) | already-fixed-upstream (--pr: the upstream fix);
      --pr also goes to history/PKG.md
  board-record.py bug-dep TASK BUG [--note TEXT] [--remove]
      review-board.json card TASK, list "bug_deps": the task waits for ALT Bugzilla bug BUG (number or
      link); the card shows its status, Commit asks for a confirmation while it is open (bug_deps.py)
  board-record.py order ID --status requested|working|sent|done|needs-user|rejected [--task N] [--note TEXT]
      STATE_DIR/manifests/orders.json: progress of build order ID (Заказы page, «В сборку» in the queue)
  board-record.py ignore PKG --reason TEXT
      the update queue never checks PKG again (manual-overrides.json status «ignored», as the «Не проверять»
      button; the /ignored page lists them and «Вернуть» brings one back): a package that is not ours, or by decision
  board-record.py plan PKG [--text TEXT]      (user and main session only; refused inside a worker job)
      STATE_DIR/manifests/build-plan.json: a note in «План на сборку» (Заказы page); nothing starts until
      the user presses «Собрать» there (the item becomes a build order)
  board-record.py mentee-review TASK --try N --verdict V --summary TEXT [--message TEXT]
  board-record.py mentee-review TASK --try N --working      the review agent started (card: «агент проверяет»)
      evidence/mentee-reviews/TASK.json (verdict: "ГОТОВ К ОТПРАВКЕ" | "ТРЕБУЕТ ИСПРАВЛЕНИЙ")
  board-record.py ftbfs-answer ID TEXT
      evidence/ftbfs-asks.json: the answer to question ID from the FTBFS page (status done)
  board-record.py show bug|ftbfs ID|NAME
Writes are atomic and serialised with a lock file, so agents running in parallel don't lose
each other's records. Use "-" as TEXT to read it from stdin.
"""

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'bin'))
import settings  # noqa: E402
from jsonstore import locked  # noqa: E402
import upstream_prs  # noqa: E402
import bug_replies  # noqa: E402
import bug_deps  # noqa: E402

UPSTREAM_STATUSES = ('proposed', 'pr-requested', 'prepared', 'needs-user', 'pr', 'sent', 'link-requested',
                     'linked', 'merged', 'closed', 'declined', 'not-sent', 'not-needed', 'archived',
                     'already-fixed-upstream')


def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def text(value):
    return sys.stdin.read().strip() if value == '-' else value


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--queue', type=Path, help='UPDATE_QUEUE directory')
    sub = parser.add_subparsers(dest='command', required=True)
    p = sub.add_parser('bug-reconcile', help='retire legacy drafts with confirmed replies; preview by default')
    p.add_argument('--apply', action='store_true', help='apply under the board record lock; no network writes')
    p = sub.add_parser('bug')
    p.add_argument('ids', nargs='+', type=int)
    p.add_argument('--status', required=True)
    p.add_argument('--task', type=int)
    p.add_argument('--note')
    p.add_argument('--draft')
    p.add_argument('--resolution', type=str.upper,
                   choices=('FIXED', 'WONTFIX', 'INVALID', 'NOTABUG', 'WORKSFORME', 'DUPLICATE', 'NOTOURBUG', 'LATER'),
                   help='the resolution the draft proposes: «Ответить и закрыть» on the board closes with it')
    p.add_argument('--package')
    p.add_argument('--replied', action='store_true', help='our comment is posted in the bug (lavtomate)')
    p.add_argument('--closed', metavar='RESOLUTION', help='we closed the bug: FIXED, WORKSFORME, ...')
    p.add_argument('--reply-after', type=int, metavar='TASK',
                   help='the requested reply went stale (user decision): keep it in the history and send '
                   'the current draft after girar task TASK is DONE')
    p.add_argument('--unschedule', action='store_true',
                   help='drop a reply scheduled after a wrong task (written by mistake); the draft stays')
    p = sub.add_parser('ftbfs')
    p.add_argument('name')
    p.add_argument('--status')
    p.add_argument('--remove', action='store_true', help='drop a record written by mistake')
    p.add_argument('--task', type=int)
    p.add_argument('--note')
    p.add_argument('--evr', help='the release that fixes it (kept as fixed_evr: evr stays the failing one '
                   'the request is for, the event must still match it)')
    p = sub.add_parser('pr-dep', help='PR URL needs PR --on merged first (STATE_DIR/manifests/pr-deps.json)')
    p.add_argument('url')
    p.add_argument('--on', required=True)
    p.add_argument('--remove', action='store_true')
    p.add_argument('--note')
    p = sub.add_parser('bug-dep', help='card TASK waits for ALT Bugzilla bug BUG (review-board.json bug_deps)')
    p.add_argument('task', type=int)
    p.add_argument('bug')
    p.add_argument('--note', default='')
    p.add_argument('--remove', action='store_true')
    p = sub.add_parser('pr-rework')
    p.add_argument('url')
    p.add_argument('--status', choices=('working', 'done'), required=True)
    p.add_argument('--answer', default='', help='the answer/report shown under the PR on /prs; - reads stdin')
    p = sub.add_parser('upstream')
    p.add_argument('task', type=int)
    p.add_argument('--title', required=True)
    p.add_argument('--project', default='')
    p.add_argument('--bugs', default='')
    # the statuses the board shows (UST in review-board.py); an unknown one would be shown raw
    p.add_argument('--status', default='proposed', choices=UPSTREAM_STATUSES)
    p.add_argument('--pr')
    p.add_argument('--by', help='author of the upstream fix when it is not ours (GitHub login, or "upstream")')
    p.add_argument('--note')
    p = sub.add_parser('order')
    p.add_argument('id', type=int)
    p.add_argument('--status', required=True, choices=('requested', 'attached', 'working', 'sent', 'done', 'needs-user', 'waiting', 'rejected', 'planned'))
    p.add_argument('--task')
    p.add_argument('--note')
    p = sub.add_parser('order-check', help='narrow an idle build order to investigation; preserve its ID')
    p.add_argument('id', type=int)
    p.add_argument('--note', required=True)
    p = sub.add_parser('ignore')
    p.add_argument('package')
    p.add_argument('--reason', required=True)
    p = sub.add_parser('plan')
    p.add_argument('package')
    p.add_argument('--text', default='')
    p = sub.add_parser('mentee-review')
    p.add_argument('task', type=int)
    p.add_argument('--try', dest='try_', type=int, required=True)
    p.add_argument('--working', action='store_true', help='the review agent started (before the verdict)')
    p.add_argument('--verdict')
    p.add_argument('--summary')
    p.add_argument('--message', default='', help='text for the mentee (the task owner): concrete remarks, '
                   'each with file/line and what to change; «Отправить сопровождающему» on /mentees sends it')
    p = sub.add_parser('ftbfs-answer')
    p.add_argument('id', type=int)
    p.add_argument('text')
    p = sub.add_parser('show')
    p.add_argument('kind', choices=('bug', 'ftbfs'))
    p.add_argument('key')
    args = parser.parse_args()
    directory = args.queue or settings.require_queue()
    evidence = directory / 'evidence'

    if args.command == 'bug-reconcile':
        path = evidence / 'bug-fix.json'

        def reconcile(data):
            ids = [bug for bug, entry in data.items() if entry.get('draft') and bug_replies.posted(entry)]
            if args.apply:
                for bug in ids:
                    bug_replies.finish(data[bug])
            print(json.dumps({'applied': args.apply, 'bugs': ids}, ensure_ascii=False))

        if args.apply:
            # Refuse a corrupt file rather than replacing it with an empty store.
            json.loads(path.read_text())
            with locked(path, {}) as data:
                reconcile(data)
        else:
            reconcile(json.loads(path.read_text()))
    elif args.command == 'bug':
        with locked(evidence / 'bug-fix.json', {}) as data:
            for bug in args.ids:
                entry = data.setdefault(str(bug), {})
                entry.update(status=args.status, updated=now())
                for key in ('task', 'package'):
                    if getattr(args, key):
                        entry[key] = getattr(args, key)
                if args.note:
                    entry['note'] = text(args.note)
                if args.draft:
                    bug_replies.set_draft(entry, text(args.draft))
                if args.resolution:
                    entry['resolution'] = args.resolution
                if args.replied:
                    bug_replies.finish(entry, now())
                if args.closed:
                    entry['closed'] = {'resolution': args.closed.upper(), 'at': now()}
                if args.unschedule:
                    if (entry.get('reply') or {}).get('status') != 'after-commit':
                        sys.exit(f'#{bug}: no reply scheduled after a task')
                    entry.pop('reply')
                    entry.pop('task', None)
                if args.reply_after:
                    try:
                        bug_replies.reschedule(entry, args.reply_after, now())
                    except ValueError as error:
                        sys.exit(f'#{bug}: {error}')
    elif args.command == 'ftbfs':
        if not args.remove and not args.status:
            sys.exit('ftbfs: --status or --remove is required')
        with locked(evidence / 'ftbfs-fix.json', {}) as data:
            if args.remove:
                if data.pop(args.name, None) is None:
                    sys.exit(f'{args.name}: no FTBFS record')
                return
            entry = data.setdefault(args.name, {})
            if args.evr and args.evr == entry.get('evr'):
                sys.exit(f'--evr {args.evr} is the failing release itself: give the release that fixes it')
            entry.update(status=args.status, updated=now())
            if args.task:
                entry['task'] = args.task
            if args.evr:
                entry['fixed_evr'] = args.evr
            if args.note:
                entry['note'] = text(args.note)
    elif args.command == 'pr-dep':
        print(json.dumps(upstream_prs.set_dep(args.url, args.on, args.remove, args.note), ensure_ascii=False))
        return 0
    elif args.command == 'bug-dep':
        try:
            deps = bug_deps.set_dep(directory, args.task, args.bug, text(args.note), 'agent', args.remove)
        except ValueError as error:
            sys.exit(str(error))
        print(json.dumps(deps, ensure_ascii=False))
        return 0
    elif args.command == 'upstream':
        with locked(directory / 'review-board.json', {'tasks': []}) as board:
            card = next((t for t in board.get('tasks', []) if int(t['task']) == args.task), None)
            if card is None:
                sys.exit(f'no card for task {args.task}')
            fixes = card.setdefault('upstream', [])
            # a proposal is also named by its patch file alone
            fix = (next((f for f in fixes if f['title'] == args.title), None)
                   or next((f for f in fixes if args.title in (f.get('patch'), Path(f.get('patch') or '').name)), None))
            if fix is None:
                fix = {'title': args.title}
                fixes.append(fix)
            fix.update(project=args.project or fix.get('project', ''), status=args.status,
                       bugs=[int(b) for b in args.bugs.split(',') if b.strip().isdigit()] or fix.get('bugs', []))
            if args.pr:
                fix['pr'] = args.pr
                upstream_prs.note_history(upstream_prs.card_names(card), f"- upstream PR «{fix['title']}»: {args.pr}")
            if args.by:
                fix['by'] = args.by
            if args.note:
                fix['note'] = text(args.note)
    elif args.command == 'order':
        with locked(settings.orders_file(), []) as orders:
            order = next((o for o in orders if o['id'] == args.id), None)
            if order is None:
                sys.exit(f'no order {args.id}')
            order.update(status=args.status, updated=now())
            order.pop('orphaned', None)  # a new status: the orphan watch (review-board.py) looks again
            if args.task:
                order['task'] = args.task
            if args.note:
                order['note'] = text(args.note)
    elif args.command == 'order-check':
        # Same lock as event admission: no old build can be enqueued between the
        # scope change and its replacement event. A persisted event makes retries safe.
        with locked(evidence / 'event-execution/control.json', {}) as control:
            with locked(settings.orders_file(), []) as orders:
                order = next((o for o in orders if o['id'] == args.id), None)
                if not order:
                    sys.exit(f'no order {args.id}')
                import board_ledger
                rows = board_ledger.agent_rows(directory) + board_ledger.queue_rows(directory)
                if any(not r.get('done') and order['package'] in (r.get('packages') or []) for r in rows):
                    sys.exit('package has an active reservation; finish it before reclassification')
                if order.get('task') or order.get('status') not in ('requested', 'needs-user'):
                    sys.exit('only idle, unsubmitted orders can be reclassified')
                if not order.get('text', '').strip():
                    sys.exit('an investigation needs a question')
                event = order.get('check_event')
                if not event:
                    if order.get('kind', 'build-order') != 'build-order':
                        sys.exit('order is already an investigation')
                    event = dict(at=now(), kind='check-order', task=None,
                                 **{k: order[k] for k in ('id', 'package', 'text', 'source', 'user')})
                    order.update(kind='check-order', status='requested', updated=now(),
                                 note=text(args.note), check_event=event)
                    order.pop('attached_to', None)
            journal = directory / 'review-events.jsonl'
            events = [json.loads(line) for line in journal.read_text().splitlines()] if journal.exists() else []
            if event not in events:
                with journal.open('a') as stream:
                    stream.write(json.dumps(event, ensure_ascii=False) + '\n')
                history = settings.history_dir() / f"{order['package']}.md"
                with history.open('a') as stream:
                    stream.write(f"- Заказ #{args.id}: переведён в check-order; {text(args.note)}\n")
            control['updated'] = now()
        print(f'order #{args.id}: check-order')
    elif args.command == 'ignore':
        with locked(directory / 'manual-overrides.json', {}) as overrides:
            row = overrides.setdefault(args.package, {})
            for key in ('execution', 'build', 'review', 'existing_task'):
                row.pop(key, None)
            row.update(status='ignored', user_hold=True, reason='User: do not check: ' + ' '.join(args.reason.split()))
        history = settings.history_dir() / f'{args.package}.md'
        if history.parent.is_dir():
            with open(history, 'a') as stream:
                stream.write(f"- Не проверять ({now()[:16].replace('T', ' ')} UTC): {' '.join(args.reason.split())}\n")
        import subprocess
        subprocess.run([sys.executable, str(Path(__file__).with_name('package-update-queue.py')), str(directory)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False, timeout=600)
        print(f'{args.package}: ignored ({args.reason})')
    elif args.command == 'plan':
        # «План на сборку» is the user's list of builds to start later, not a progress log: workers wrote
        # their status there for every job (seafile/gitlab, 2026-11-29, 15+ notes the session had to remove)
        if os.environ.get('PACKBOAT_JOB'):
            sys.exit(f'board-record.py plan: not for workers (job {os.environ["PACKBOAT_JOB"]}): «План на сборку» '
                     'holds builds the user starts later; write progress to the package history and the report')
        with locked(settings.build_plan_file(), []) as plan:
            item = {'id': max((p['id'] for p in plan), default=0) + 1, 'package': args.package,
                    'text': text(args.text), 'status': 'planned', 'user': 'session', 'at': now()}
            plan.append(item)
        history = settings.history_dir() / f'{args.package}.md'
        if history.parent.is_dir():
            with open(history, 'a') as stream:
                stream.write(f"- В план на сборку #{item['id']} ({item['at'][:16].replace('T', ' ')} UTC)"
                             + (f": {' '.join(item['text'].split())}" if item['text'] else '') + '\n')
        print(f"plan #{item['id']}: {args.package}")
    elif args.command == 'pr-rework':
        with locked(evidence / 'pr-reworks.json', {}) as data:
            item = data.setdefault(args.url, {})
            item['status'] = args.status
            if args.answer:
                item.update(answer=text(sys.stdin.read() if args.answer == '-' else args.answer), answered_at=now())
    elif args.command == 'mentee-review':
        with locked(evidence / 'mentee-reviews' / f'{args.task}.json', {}) as data:
            if args.working:  # the request stays (tags, auto, reason); the card shows «агент проверяет»
                data.update({'status': 'working', 'try': args.try_, 'started': now()})
            elif not (args.verdict and args.summary):
                sys.exit('mentee-review: --verdict and --summary are required (or --working)')
            else:
                # the request's subtask tags show a re-upload after the review; auto/reason/previous — why it ran
                keep = {k: data[k] for k in ('tags', 'auto', 'reason', 'previous') if data.get(k)}
                data.clear()
                data.update({**keep, 'status': 'done', 'try': args.try_, 'at': now(), 'verdict': args.verdict,
                             'summary': text(args.summary), **({'message': text(args.message)} if args.message else {})})
    elif args.command == 'ftbfs-answer':
        with locked(evidence / 'ftbfs-asks.json', []) as asks:
            ask = next((a for a in asks if a['id'] == args.id), None)
            if ask is None:
                sys.exit(f'no question {args.id}')
            ask.update(status='done', answer=text(args.text), answered=now())
    elif args.command == 'show':
        name = 'bug-fix.json' if args.kind == 'bug' else 'ftbfs-fix.json'
        try:
            data = json.loads((evidence / name).read_text())
        except (OSError, ValueError):
            data = {}
        print(json.dumps(data.get(args.key), indent=2, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
