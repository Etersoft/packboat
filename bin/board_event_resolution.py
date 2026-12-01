"""Positive completion evidence for ledger events (board_event_execution) and their reminders.

settle(ctx, row): a new event that needs no job of its own (a reminder, an answer to a question an
event asked, a repeated notification) is linked at once. resolve(ctx): an event closes when the
board records show its request done (a posted reply, a finished order, an answered rework); a
reminder closes when all work it points to is done. Completion is never inferred from absence.
"""
import re
import subprocess
import sys
from pathlib import Path

import board_ledger
from board_event_identity import branch_key

APPROVE = 'Утвердить результат'
# events that may still close by outside evidence (running ones finish through their job)
OPEN = ('open', 'waiting-human', 'waiting-gpg', 'repair', 'session')


def link(row, reason, links=None):
    board_ledger.move(row, 'linked', reason=reason, **({'links': links} if links is not None else {}))


def settle(ctx, row):
    event = row['event']
    kind = event.get('kind')
    rows = [r for r in ctx.tx.events() if r['sha'] != row['sha']]
    if kind == 'stuck':
        link(row, 'Reminder only; original work retains its reservation',
             [{k: item[k] for k in ('line', 'job', 'task', 'order') if k in item}
              for item in event.get('items', []) if isinstance(item, dict)])
    elif kind == 'decision':
        ident = str(event.get('id') or '')
        decision = ctx.decision(ident) or {}
        owner = next((r for r in rows if r['sha'] == decision.get('source_event') or r.get('decision_id') == ident), None)
        jobs = [j['id'] for j in ctx.tx.jobs() if (j.get('decision') or {}).get('id') == ident]
        if ident.startswith('queue-health-'):
            link(row, 'Queue environment decision handled by the health gate')
        elif owner:
            link(row, 'Answer handled by its event', [{'line': owner['line']}])
        elif jobs:
            link(row, 'Answered decision already dispatched to its registered jobs', [{'job': j} for j in jobs])
        elif (ident.startswith('check-order-') and event.get('answer') == APPROVE and not event.get('text')
              and decision.get('answer') == APPROVE and not decision.get('answer_text')):
            board_ledger.move(row, 'done', reason='Research result approved; no package changes authorized')
    elif branch_key(event) and any(branch_key(r['event']) == branch_key(event) for r in rows):
        owner = next(r for r in rows if branch_key(r['event']) == branch_key(event))
        link(row, 'Repeated notification; original event owns the work', [{'line': owner['line']}])
    elif kind == 'branch-bug-sends':
        targets = {(m.get('package'), m.get('branch')) for m in event.get('missing', [])}
        owner = next((r for r in rows if r['event'].get('kind') == 'security-branches'
                      and r['event'].get('task') == event.get('task') and targets
                      and targets <= {(m.get('package'), m.get('branch')) for m in r['event'].get('missing', [])}), None)
        if owner:
            link(row, 'Same targets owned by the source security transfer', [{'line': owner['line']}])


def research_approval(queue, order, job):
    """Deliver the recorded answer without another model call; retain any answer."""
    ident = f'check-order-{order["id"]}-result'
    text = (f'Заказ #{order["id"]}: {order["text"]}\n\n'
            f'Результат исследования:\n{order["note"]}\n\n'
            f'Доказательства и ограничения: history/{order["package"]}.md.\n\n'
            'Утвердить результат исследования? Изменение пакета и сборка требуют отдельного задания.')
    args = [sys.executable, str(Path(__file__).with_name('board-decision.py')), 'add',
            '--id', ident, '--if-absent', '--title', f'{order["package"]}: результат исследования',
            '--text', text, '--package', order['package'], '--option', APPROVE,
            '--source-job', job, str(queue)]
    subprocess.run(args, check=True, capture_output=True, text=True, timeout=30)


def read(ctx, path, default):
    from board_dispatcher_service import journal_json
    return journal_json(ctx.queue, path, default)


def resolve(ctx):
    import settings
    queue, rows = ctx.queue, ctx.tx.events()
    bugs = read(ctx, queue / 'evidence/bug-fix.json', {})
    cards = ctx.board.get('tasks', [])
    orders_file = settings.orders_file()
    from board_dispatcher_service import journal_json
    orders = journal_json(orders_file.parent.resolve(), orders_file, [])
    if isinstance(orders, dict):
        orders = orders.get('orders', [])
    ftbfs = read(ctx, queue / 'evidence/ftbfs-fix.json', {})
    prs = read(ctx, queue / 'evidence/pr-reworks.json', {})

    def finish(row, reason):
        asked = row.get('decision_id') if row['state'] == 'waiting-human' else None
        if asked and not (ctx.decision(asked) or {}).get('answer'):
            ctx.closes.append(asked)  # the question is moot: close it if still unanswered
        row.pop('question', None)
        board_ledger.save_event(ctx.tx, board_ledger.move(row, 'done', reason=reason, resolved_from=row['state']))

    for row in rows:
        event = row['event']
        kind = event.get('kind')
        if kind == 'external-action' and row['state'] in OPEN and event.get('request'):
            # the request ran (by its job or by hand, board-external-action.py run): its marker tells
            from board_external_actions import marker
            mark = marker(queue, event['request'])
            if mark.get('finished') and not mark.get('refused'):  # a refusal stays for the session
                finish(row, f"External action finished: rc {mark.get('rc')}")
                continue
        if kind == 'check-order':
            order = next((o for o in orders if o.get('id') == event.get('id')), {})
            if (order.get('kind') == 'check-order' and order.get('status') == 'done' and order.get('note')
                    and all(order.get(k) == event.get(k) for k in ('package', 'text', 'user'))
                    and not ctx.decision(f'check-order-{order["id"]}-result')):
                job = row['jobs'][-1] if row['jobs'] else 'event-exec-' + row['sha'][:40]
                ctx.after.append(lambda order=order, job=job: research_approval(queue, order, job))
        if row['state'] not in OPEN:
            continue
        if kind == 'bug-reply':
            entry = bugs.get(str(event.get('bug')), {})
            reply = entry.get('reply') or {}
            if (entry.get('package') == event.get('package') and entry.get('replied')
                    and reply.get('status') == 'posted' and reply.get('posted_at')
                    and all(reply.get(k) == event.get(k) for k in ('text', 'close', 'user'))
                    and (not event.get('task') or reply.get('task') == event['task'])):
                finish(row, 'Matching requested bug reply confirmed posted by board record')
        elif kind in ('build-order', 'check-order'):
            order = next((o for o in orders if o.get('id') == event.get('id')), {})
            matching = all(order.get(k) == event.get(k) for k in ('package', 'text', 'user'))
            if matching and order.get('kind', 'build-order') == kind and order.get('status') == 'done' and order.get('note'):
                finish(row, 'Matching order has a recorded answer/completion')
            elif matching and kind == 'build-order' and order.get('kind') == 'check-order' and order.get('check_event'):
                finish(row, 'Build request superseded by explicit check-order reclassification; no build authorized')
        elif kind == 'rework' and event.get('at'):
            card = next((r for r in cards if r.get('task') == event.get('task')), {})
            answered = (card.get('answers') or {}).get(event['at'], {})
            current = card.get('rework') or {}
            if answered.get('status') == 'done' or (current.get('asked') == event['at'] and current.get('status') == 'done'):
                finish(row, 'Exact rework request confirmed done by board answer')

    by_line = {r['line']: r for r in rows}

    def resolved(item):
        kind = item.get('kind')
        if item.get('line'):
            return by_line.get(item['line'], {}).get('state') == 'done'
        if item.get('job'):
            owners = [r for r in rows if item['job'] in r['jobs']]
            if owners:
                return all(r['state'] == 'done' for r in owners)
            job = ctx.job(item['job'])
            return bool(job) and job['state'] == 'done'
        if kind == 'bug-reply':
            entry = bugs.get(str(item.get('bug')), {})
            reply = entry.get('reply') or {}
            return bool(entry.get('replied') and reply.get('status') == 'posted' and reply.get('at') == item.get('since'))
        if kind == 'bug-fix':
            return bugs.get(str(item.get('bug')), {}).get('status') in {
                'fixed', 'not-reproduced', 'not-a-bug', 'done', 'already-done'}
        if kind == 'order':
            return any(r.get('id') == item.get('order') and r.get('status') == 'done' for r in orders)
        if kind == 'ftbfs':
            names = item.get('packages') or []
            return bool(names) and all(ftbfs.get(p, {}).get('status') == 'fixed' for p in names)
        if kind == 'pr-rework':
            return prs.get(item.get('url'), {}).get('status') == 'done'
        if kind == 'rework':
            return any(r.get('task') == item.get('task') and (r.get('rework') or {}).get('status') == 'done'
                       and (r.get('rework') or {}).get('at', '') >= item.get('since', '') for r in cards)
        if kind == 'upstream':
            found = [r for r in cards if r.get('task') == item.get('task')]
            entries = found[0].get('upstream') or [] if found else []
            index = item.get('index')
            if type(index) is int and 0 <= index < len(entries):
                return entries[index].get('status') == 'linked'
        if kind == 'mentee':
            entry = read(ctx, queue / 'evidence/mentee-reviews' / (str(item.get('task')) + '.json'), {})
            return entry.get('status') == 'done'
        return False

    # A later reminder can refer to an earlier reminder. Iterate to a fixed point;
    # cycles and missing evidence stay linked and visible.
    while True:
        retired = False
        for row in rows:
            items = row['event'].get('items') or []
            if (row['state'] == 'linked' and row['event'].get('kind') == 'stuck' and items
                    and all(isinstance(i, dict) and resolved(i) for i in items)):
                board_ledger.save_event(ctx.tx, board_ledger.move(
                    row, 'done', reason='All original work linked by this reminder has confirmed completion'))
                retired = True
        if not retired:
            return


def link_branch(queue, identifiers, apply=False):
    """Link a never-started branch notification to exact existing branch submissions."""
    from girar_tasks import task_full
    from board_event_execution import find
    from board_dispatcher_service import journal_json
    if len(identifiers) < 2:
        raise ValueError('Specify the notification event (or its job ID) and existing target task IDs')
    ident, *targets = identifiers
    with board_ledger.ledger(queue) as tx:
        row = find(tx, ident)
        event = row['event']
        if event.get('kind') != 'branch-bug-sends' or row['jobs'] or row['state'] == 'running':
            raise ValueError('Only a never-started branch notification can be linked')
        source = task_full(event['task'])
        if source.get('repo') != 'sisyphus' or source.get('state') not in ('DONE', 'TESTED'):
            raise ValueError('Source task is not verified TESTED/DONE in Sisyphus')

        def releases(task):
            result = {}
            for sub in task.get('subtasks', {}).values():
                package = sub.get('pkgname')
                if not package:
                    continue
                if re.fullmatch(r'[0-9a-f]{40}', sub.get('tag_id') or ''):
                    result[package] = ('tag', sub['tag_id'])
                elif sub.get('version') and sub.get('release'):
                    result[package] = ('evr', sub.get('epoch') or 0, sub['version'], sub['release'])
            return result

        source_releases = releases(source)
        expected = {(m['package'], m['branch']) for m in event.get('missing', [])}
        if not expected or any(p not in source_releases for p, _ in expected):
            raise ValueError('Missing exact source package releases')
        covered, links = set(), []
        cards = journal_json(queue, queue / 'review-board.json', {}).get('tasks', [])
        for target_id in targets:
            task = int(target_id)
            target = task_full(task)
            matched = {(p, target.get('repo')) for p, release in releases(target).items()
                       if (p, target.get('repo')) in expected and release == source_releases.get(p)}
            if (not matched or target.get('owner') != source.get('owner')
                    or target.get('state') not in ('FAILED', 'TESTED', 'DONE', 'BUILDING', 'AWAITING', 'PENDING', 'EPERM')
                    or not any(c.get('task') == task for c in cards)):
                raise ValueError('Target lacks a matching release, owner, state or board card')
            covered.update(matched)
            links.append({'task': task})
        if covered != expected:
            raise ValueError('Existing tasks do not cover every requested branch target')
        if apply:
            link(row, 'Existing branch submissions own this notification; target task cards retain build failures', links)
            board_ledger.save_event(tx, row)
        return {'applied': apply, 'line': row['line'], 'links': links}
