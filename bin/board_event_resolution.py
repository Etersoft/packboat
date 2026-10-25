"""Positive completion evidence for event receipts and their reminder chains."""
import subprocess
import sys
from pathlib import Path


def research_approval(queue, order, record):
    """Deliver the recorded answer without another model call; retain any answer."""
    ident = f'check-order-{order["id"]}-result'
    text = (f'Заказ #{order["id"]}: {order["text"]}\n\n'
            f'Результат исследования:\n{order["note"]}\n\n'
            f'Доказательства и ограничения: history/{order["package"]}.md.\n\n'
            'Утвердить результат исследования? Изменение пакета и сборка требуют отдельного задания.')
    args = [sys.executable, str(Path(__file__).with_name('board-decision.py')), 'add',
            '--id', ident, '--if-absent', '--title', f'{order["package"]}: результат исследования',
            '--text', text, '--package', order['package'], '--option', 'Утвердить результат',
            '--source-job', record['job_id'], str(queue)]
    subprocess.run(args, check=True, capture_output=True, text=True, timeout=30)


def reconcile(queue, saved, read, save, now, orders_file):
    """Never infer completion from absence, cursor advancement, or failed workers."""
    bugs = read(queue, queue / 'evidence/bug-fix.json', {})
    changed = []
    decisions = read(queue, queue / 'review-board.json', {}).get('decisions', [])
    # Delivery retries are links, not new failed work or proof of completion.
    from board_event_identity import branch_key
    canonical = {}
    for record in sorted(saved.values(), key=lambda r: r['line']):
        key = branch_key(record['event'])
        if key is None:
            continue
        owner = canonical.setdefault(key, record)
        if owner is not record and record['status'] == 'blocked' and not record.get('contract'):
            record.update(status='linked', reason='Repeated notification; original event owns the work',
                          links=[{'line': owner['line'], 'job': owner['job_id']}])
            save(queue, record)
            changed.append(record['line'])

    for record in saved.values():
        event = record['event']
        if record['status'] not in {'blocked', 'failed'} or event.get('kind') != 'decision':
            continue
        decision = next((d for d in decisions if d.get('id') == event.get('id')), {})
        owner = saved.get(decision.get('source_event'))
        if not decision.get('answer'):
            continue
        if not owner:
            jobs = read(queue, queue / 'agents.json', []) + read(queue, queue / 'agent-queue.json', [])
            matches = [j for j in jobs if (j.get('decision') or {}).get('id') == event.get('id')
                       and (j.get('decision') or {}).get('answer') == event.get('answer')]
            if matches:
                record.update(status='linked', reason='Answered decision already dispatched to its registered jobs',
                              links=[{'job': j['id']} for j in matches])
                save(queue, record)
                changed.append(record['line'])
            continue
        # A new diagnostic round replaces decision_id, but retains the answer
        # that caused it. Exact ownership survives both rounds and attempts.
        histories = [owner, *owner.get('prior_attempts', []),
                     *({'triage': t} for t in owner.get('diagnostic_history', []))]
        owned = owner.get('scope_decision') == decision['id'] or any(
            (item.get('triage') or {}).get('decision_id') == decision['id']
            or ((item.get('triage') or {}).get('answer') or {}).get('id') == decision['id']
            for item in histories)
        if owned:
            record.update(status='linked', reason='Answer handled by its causal event continuation receipt',
                          decision_id=decision['id'], links=[{'line': owner['line'], 'job': owner['job_id']}])
            save(queue, record)
            changed.append(record['line'])

    def finish(record, reason):
        record['resolution'] = {'previous_status': record['status'], 'at': now(), 'reason': reason}
        record.update(status='done', finished=now(), reason=reason)
        save(queue, record)
        changed.append(record['line'])

    for record in saved.values():
        event = record['event']
        if record['status'] not in {'blocked', 'failed'}:
            continue
        if event.get('kind') == 'decision' and not event.get('text'):
            decision = next((d for d in decisions if d.get('id') == event.get('id')), {})
            if (event.get('answer') == 'Дождаться ответа upstream (рекомендация)'
                    and decision.get('answer') == event['answer'] and not decision.get('answer_text')
                    and decision.get('task') == event.get('task')):
                finish(record, 'Operator chose to await upstream; decision recorded, no package action requested')
        if event.get('kind') == 'branch-bug-sends' and not record.get('contract'):
            targets = {(m.get('package'), m.get('branch')) for m in event.get('missing', [])}
            owner = next((r for r in saved.values() if r['event'].get('kind') == 'security-branches'
                          and r['event'].get('task') == event.get('task')
                          and targets and targets <= {(m.get('package'), m.get('branch'))
                                                       for m in r['event'].get('missing', [])}), None)
            if owner:
                record.update(status='linked', reason='Same targets owned by the source security transfer',
                              links=[{'line': owner['line'], 'job': owner['job_id']}])
                save(queue, record)
                changed.append(record['line'])

    for record in saved.values():
        event = record['event']
        if record['status'] not in {'blocked', 'failed'} or event.get('kind') != 'bug-reply':
            continue
        entry = bugs.get(str(event.get('bug')), {})
        reply = entry.get('reply') or {}
        if (entry.get('package') == event.get('package') and entry.get('replied')
                and reply.get('status') == 'posted' and reply.get('posted_at')
                and all(reply.get(k) == event.get(k) for k in ('text', 'close', 'user'))
                and (not event.get('task') or reply.get('task') == event['task'])):
            finish(record, 'Matching requested bug reply confirmed posted by board record')

    by_line = {r['line']: r for r in saved.values()}
    agents = read(queue, queue / 'agents.json', [])
    board = read(queue, queue / 'review-board.json', {}).get('tasks', [])
    # The configured orders file can live outside the queue; retain bounded,
    # regular-file-only reads rooted at its explicit configured parent.
    orders = read(orders_file.parent.resolve(), orders_file, [])
    if isinstance(orders, dict):
        orders = orders.get('orders', [])
    for record in saved.values():
        event = record['event']
        if event.get('kind') != 'check-order':
            continue
        order = next((o for o in orders if o.get('id') == event.get('id')), {})
        if (order.get('kind') == 'check-order' and order.get('status') == 'done'
                and order.get('note') and all(order.get(k) == event.get(k) for k in ('package', 'text', 'user'))):
            ident = f'check-order-{order["id"]}-result'
            if not any(d.get('id') == ident for d in decisions):
                research_approval(queue, order, record)
            # Approval acknowledges this answer only; it never authorizes a build.
            for reply in saved.values():
                request = reply['event']
                if (request.get('kind') == 'decision' and request.get('id') == ident
                        and request.get('answer') == 'Утвердить результат'
                        and not request.get('text')
                        and any(d.get('id') == ident and d.get('answer') == request['answer']
                                and not d.get('answer_text') for d in decisions)
                        and reply['status'] in {'blocked', 'failed'}):
                    finish(reply, 'Research result approved; no package changes authorized')
    ftbfs = read(queue, queue / 'evidence/ftbfs-fix.json', {})
    prs = read(queue, queue / 'evidence/pr-reworks.json', {})

    for record in saved.values():
        event = record['event']
        if record['status'] not in {'blocked', 'failed'}:
            continue
        if event.get('kind') in {'build-order', 'check-order'}:
            order = next((o for o in orders if o.get('id') == event.get('id')), {})
            matching = all(order.get(k) == event.get(k) for k in ('package', 'text', 'user'))
            if matching and order.get('kind', 'build-order') == event['kind'] and order.get('status') == 'done' and order.get('note'):
                finish(record, 'Matching order has a recorded answer/completion')
            elif (matching and event['kind'] == 'build-order' and order.get('kind') == 'check-order'
                  and order.get('check_event')):
                finish(record, 'Build request superseded by explicit check-order reclassification; no build authorized')
        if event.get('kind') == 'rework' and event.get('at'):
            card = next((r for r in board if r.get('task') == event.get('task')), {})
            answer = (card.get('answers') or {}).get(event['at'], {})
            current = card.get('rework') or {}
            if answer.get('status') == 'done' or (current.get('asked') == event['at'] and current.get('status') == 'done'):
                finish(record, 'Exact rework request confirmed done by board answer')

    def resolved(item):
        kind = item.get('kind')
        if item.get('line'):
            return by_line.get(item['line'], {}).get('status') == 'done'
        if item.get('job'):
            matches = [r for r in saved.values() if r['job_id'] == item['job']]
            if matches:
                return all(r['status'] == 'done' for r in matches)
            rows = [r for r in agents if r.get('id') == item['job']]
            return bool(rows) and all(r.get('done') and r.get('outcome') == 'done' for r in rows)
        if kind == 'bug-reply':
            entry = bugs.get(str(item.get('bug')), {})
            reply = entry.get('reply') or {}
            return bool(entry.get('replied') and reply.get('status') == 'posted'
                        and reply.get('at') == item.get('since'))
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
                       and (r.get('rework') or {}).get('at', '') >= item.get('since', '') for r in board)
        if kind == 'upstream':
            cards = [r for r in board if r.get('task') == item.get('task')]
            entries = cards[0].get('upstream') or [] if cards else []
            index = item.get('index')
            if type(index) is int and 0 <= index < len(entries):
                return entries[index].get('status') == 'linked'
        if kind == 'mentee':
            entry = read(queue, queue / 'evidence/mentee-reviews' / (str(item.get('task')) + '.json'), {})
            return entry.get('status') == 'done'
        return False

    # A later reminder can refer to an earlier reminder. Iterate to a fixed point;
    # cycles and missing evidence stay linked and visible.
    while True:
        retired = False
        for record in saved.values():
            if record['status'] != 'linked':
                continue
            items = record['event'].get('items') or []
            if items and all(isinstance(i, dict) and resolved(i) for i in items):
                finish(record, 'All original work linked by this reminder has confirmed completion')
                retired = True
        if not retired:
            return changed
