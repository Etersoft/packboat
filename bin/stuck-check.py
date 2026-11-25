#!/usr/bin/python3
"""Stuck work on the board: things marked as being done («PR готовится», «ответ отправляется», «решается»,
«переделка запрошена», a working order...) with no sign of activity for a long time.

  stuck-check.py [UPDATE_QUEUE] [--hours H] [--json] [--report]

Sources (each with the time of the request):
  upstream    card upstream entries pr-requested / link-requested (time: the upstream-pr / upstream-pr-link event)
  bug-reply   bug-fix.json: reply requested (Ответить), not posted (no `replied`)
  bug-fix     bug-fix.json: status requested / working («Решить» taken, no result)
  rework      review card: rework requested / working (Переделать)
  order       orders.json: requested / attached / working
  ftbfs       ftbfs-fix.json: requested / working («Исправить» on /ftbfs)
  pr-rework   pr-reworks.json: requested / working («Переделать» on /prs)
  mentee      mentee-reviews/TASK.json: requested («Проверить» on /mentees)
  agent-queue a job waiting in the agent queue (the job ledger)
  agent       a registration without a recent explicit start/note
  event       review-events.jsonl lines the session has not marked seen
  task-failed our girar task in FAILED (board-events `failed:` tells the session only once; a missed line was lost:
              tdlib #439737, xarray #437038, iprange #425653, libsnappy #438818 hung for weeks, found 2026-11-26)
  stand       a test stand (VM/container) nobody works on: its task is closed, or no running agent for
              STAND_IDLE_HOURS (board-stand.py idle; lav 2026-11-26: stands must not hang)

An item is stuck when its request and every later sign of life of its packages (history/PKG.md, the git of
the package checkout, the docker test) are older than --hours (STUCK_HOURS, default 3), and no recently
confirmed agent has the package. Agent registrations use AGENT_STALE_MINUTES and explicit start/note
only, regardless of --hours or package file activity.
--report: write evidence/stuck.json and send the event `stuck` {items} for the items not
reported before (the board does this every 10 minutes); the session then resumes or restarts that work.
"""
import argparse
import importlib.util
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import settings  # noqa: E402
from jsonstore import locked  # noqa: E402

SCRIPTS = Path(__file__).resolve().parent


def agents_module():
    spec = importlib.util.spec_from_file_location('board_agents', SCRIPTS / 'board-agents.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def ts(value):
    try:
        return datetime.fromisoformat(str(value).replace('Z', '+00:00')).timestamp()
    except (TypeError, ValueError):
        return 0


def load(path, default):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def card_packages(card):
    return [str(p).split()[0] for p in card.get('packages') or []]


def collect(directory):
    """[{key, kind, title, packages, task, since}]: everything that claims to be in progress."""
    items = []
    events = []
    for line in (directory / 'review-events.jsonl').read_text().splitlines() \
            if (directory / 'review-events.jsonl').exists() else []:
        try:
            events.append(json.loads(line))
        except ValueError:
            pass
    board = __import__('board_store').read(directory / 'review-board.json')
    try:  # a rework counts only for a task still in girar (cards of DONE/removed tasks stay in the file)
        from girar_tasks import task_rows
        rows = task_rows()
        live = {int(r['task']) for r in rows}
    except Exception:
        rows, live = [], None
    waiting = {str(d.get('task')) for d in board.get('decisions', []) if d.get('task') and not d.get('answer')}
    waiting |= {m for d in board.get('decisions', []) if not d.get('answer')
                for m in __import__('re').findall(r'#(\d{6})', f"{d.get('title', '')} {d.get('text', '')}")}
    for row in rows:
        if row.get('state') == 'FAILED' and str(row['task']) not in waiting:  # a question on the board waits
            packages = sorted({i.get('pkgname') for i in row.get('items') or [] if i.get('pkgname')})
            items.append({'kind': 'task-failed', 'title': f"задача #{row['task']} {row.get('branch')} FAILED "
                          f"(try {row.get('try')}): разобрать лог, исправить и переотправить",
                          'task': int(row['task']), 'packages': packages,
                          'since': row.get('build_time') or row.get('created') or ''})
    upstream_asked = {}
    for e in events:
        if e.get('kind') in ('upstream-pr', 'upstream-pr-link') and e.get('task') is not None:
            upstream_asked[(int(e['task']), int(e.get('index', 0)), e['kind'])] = e.get('at', '')
    for card in board.get('tasks', []):
        task = int(card['task'])
        for i, entry in enumerate(card.get('upstream') or []):
            status = entry.get('status')
            if status == 'pr-requested' and not entry.get('pr'):
                at = upstream_asked.get((task, i, 'upstream-pr'), '')
                items.append({'kind': 'upstream', 'title': f"PR готовится: {entry.get('title', '')}",
                              'project': entry.get('project', ''), 'task': task, 'index': i, 'since': at})
            elif status == 'link-requested':
                at = upstream_asked.get((task, i, 'upstream-pr-link'), '')
                items.append({'kind': 'upstream', 'title': f"ссылка на PR отправляется в баг: {entry.get('title', '')}",
                              'task': task, 'index': i, 'since': at})
            else:
                continue
            items[-1]['packages'] = card_packages(card)
        rework = card.get('rework') or {}
        if rework.get('status') in ('requested', 'working') and (live is None or task in live):
            items.append({'kind': 'rework', 'title': f"переделка: {(rework.get('text') or '')[:120]}",
                          'task': task, 'packages': card_packages(card),
                          'since': rework.get('at') or rework.get('asked') or ''})
    # rework requests newer than the card record (the board merges them on the fly)
    seen_rework = {i['task'] for i in items if i['kind'] == 'rework'}
    cards = {int(c['task']): c for c in board.get('tasks', [])}
    last_rework = {}
    for e in events:
        if e.get('kind') == 'rework' and e.get('task'):
            last_rework[int(e['task'])] = e
    for task, e in last_rework.items():
        card = cards.get(task)
        if not card or task in seen_rework or (live is not None and task not in live):
            continue
        answers = card.get('answers') or {}
        done = (card.get('rework') or {}).get('at', '') >= e.get('at', '') or answers.get(e.get('at'))
        if not done:
            items.append({'kind': 'rework', 'title': f"переделка: {(e.get('text') or '')[:120]}", 'task': task,
                          'packages': card_packages(card), 'since': e.get('at', '')})
    for bug, entry in load(directory / 'evidence/bug-fix.json', {}).items():
        reply = entry.get('reply') or {}
        package = [entry['package']] if entry.get('package') else []
        if reply.get('status') == 'requested' and not entry.get('replied'):
            items.append({'kind': 'bug-reply', 'title': f'ответ отправляется в баг #{bug}', 'bug': int(bug),
                          'packages': package, 'since': reply.get('at', '')})
        elif entry.get('status') in ('requested', 'working'):
            items.append({'kind': 'bug-fix', 'title': f"«Решить» баг #{bug}: {entry.get('status')}", 'bug': int(bug),
                          'packages': package, 'since': entry.get('updated') or entry.get('at', '')})
    for order in load(settings.orders_file(), []):
        if order.get('status') in ('requested', 'attached', 'working'):
            items.append({'kind': 'order', 'title': f"заказ #{order['id']} {order.get('package')}: {order['status']}",
                          'order': order['id'], 'packages': [order.get('package')] if order.get('package') else [],
                          'since': order.get('updated') or order.get('at', '')})
    for name, entry in load(directory / 'evidence/ftbfs-fix.json', {}).items():
        if entry.get('status') in ('requested', 'working'):
            items.append({'kind': 'ftbfs', 'title': f"FTBFS «Исправить» {name}: {entry['status']}", 'packages': [name],
                          'since': entry.get('updated') or entry.get('at', '')})
    for url, entry in load(directory / 'evidence/pr-reworks.json', {}).items():
        if entry.get('status') in ('requested', 'working'):
            items.append({'kind': 'pr-rework', 'title': f"переделка PR {url}: {entry['status']}", 'url': url,
                          'packages': entry.get('packages') or [], 'since': entry.get('updated') or entry.get('at', '')})
    for path in sorted((directory / 'evidence/mentee-reviews').glob('*.json')):
        entry = load(path, {})
        if entry.get('status') == 'requested':
            items.append({'kind': 'mentee', 'title': f'ревью задачи подопечного #{path.stem}', 'task': int(path.stem),
                          'packages': entry.get('packages') or [], 'since': entry.get('at', '')})
    import board_ledger
    for job in board_ledger.queue_rows(directory):
        items.append({'kind': 'agent-queue', 'title': f"в очереди агентов: {job.get('description', job.get('id'))}",
                      'job': job.get('id'), 'packages': job.get('packages') or [],
                      'since': job.get('queued') or job.get('at', '')})
    watch = load(directory / 'evidence/events-watch.json', {})
    seen = int(watch.get('seen') or watch.get('line') or 0)
    from board_event_preview import module
    pending_events = module('stuck_events', 'board-events.py').events(directory, seen)
    for n, e in pending_events:
        if e.get('kind') != 'stuck':
            items.append({'kind': 'event', 'title': f"событие #{n} {e.get('kind')} не разобрано", 'line': n,
                          'task': e.get('task'), 'packages': [e['package']] if e.get('package') else [],
                          'since': e.get('at', '')})
    for item in items:
        item['title'] = ' '.join(item['title'].split())
        ident = item.get('task') or item.get('bug') or item.get('order') or item.get('url') or item.get('job') \
            or item.get('line') or ','.join(item.get('packages') or [])
        item['key'] = f"{item['kind']}:{ident}:{item.get('index', '')}:{item['since']}"
    return items


def stuck(directory, hours):
    """Stalled work without a confirmed agent, plus unconfirmed agent registrations."""
    agents = agents_module()
    import board_ledger
    running = [a for a in board_ledger.agent_rows(directory) if not a.get('done')]
    confirmed_after = time.time() - agents.stale_minutes() * 60
    busy = {p for a in running if agents.last_confirmation(a) > confirmed_after
            for p in agents.agent_packages(a)}
    limit = time.time() - hours * 3600
    result = []
    for row in agents.stale(directory):
        result.append({'kind': 'agent', 'title': f"исполнитель не подтверждён: {row['description']}",
                       'job': row['id'], 'packages': row['packages'], 'since': row['last_activity'],
                       'last_activity': row['last_activity'], 'work_last_activity': row['work_last_activity'],
                       'reason': row['reason'], 'hours': round(row['minutes'] / 60, 1),
                       'key': f"agent:{row['id']}:{row['last_activity']}"})
    stands = importlib.util.spec_from_file_location('board_stand_idle', SCRIPTS / 'board-stand.py')
    board_stand = importlib.util.module_from_spec(stands)
    stands.loader.exec_module(board_stand)
    for row in board_stand.idle(directory):
        s = row['stand']
        result.append({'kind': 'stand', 'title': f"стенд #{s['id']} {board_stand.describe(s)} висит: {row['reason']}",
                       'packages': s.get('packages') or [], 'task': s.get('task'), 'since': s.get('created', ''),
                       'hours': round((time.time() - (ts(s.get('created')) or time.time())) / 3600, 1),
                       'reason': row['reason'], 'key': f"stand:{s['id']}:{row['reason']}"})
    for item in collect(directory):
        since = ts(item['since'])
        if not since or since > limit:
            continue  # fresh, or no request time to judge by
        packages = [p for p in item.get('packages') or [] if p]
        if item['kind'] != 'agent-queue' and busy & set(packages):
            continue  # an agent is on it
        life = [since]
        for name in packages:
            life.append(agents.mtime(settings.history_dir() / f'{name}.md'))
            checkout = settings.package_dir(name)
            if checkout:
                git = checkout / '.git'
                life += [agents.mtime(git / 'index'), agents.mtime(git / 'logs/HEAD')]
            tests = directory / 'evidence/docker-tests'
            life += [agents.mtime(tests / f'{name}.json')]
        last = max(life)
        if last > limit and item['kind'] not in ('agent-queue', 'event'):
            continue
        item['last_activity'] = datetime.fromtimestamp(last, timezone.utc).isoformat(timespec='seconds')
        item['hours'] = round((time.time() - last) / 3600, 1)
        result.append(item)
    return sorted(result, key=lambda i: -i['hours'])


def event(directory, kind, **fields):
    record = {'at': datetime.now(timezone.utc).isoformat(timespec='seconds'), 'kind': kind, 'task': None, **fields}
    with (directory / 'review-events.jsonl').open('a') as f:
        f.write(json.dumps(record, ensure_ascii=False) + '\n')


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('directory', nargs='?')
    parser.add_argument('--hours', type=float, default=float(settings.get('STUCK_HOURS') or 3))
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--report', action='store_true')
    args = parser.parse_args()
    directory = Path(args.directory) if args.directory else settings.require_queue()
    items = stuck(directory, args.hours)
    if args.report:
        (directory / 'evidence/stuck.json').write_text(json.dumps(
            {'at': datetime.now(timezone.utc).isoformat(timespec='seconds'), 'hours': args.hours, 'items': items},
            ensure_ascii=False, indent=1) + '\n')
        with locked(directory / 'evidence/stuck-sent.json', {}) as sent:
            new = [i for i in items if i['key'] not in sent]
            for i in new:
                sent[i['key']] = i['since']
            current = {i['key'] for i in items}
            for key in [k for k in sent if k not in current]:
                del sent[key]  # resolved: report again if it gets stuck anew
        if new:
            event(directory, 'stuck', items=[{k: i[k] for k in ('kind', 'title', 'packages', 'since', 'hours',
                                                                 'last_activity', 'work_last_activity', 'reason') if k in i}
                                             | {k: i[k] for k in ('task', 'bug', 'order', 'url', 'job', 'line', 'index')
                                                if i.get(k) is not None} for i in new])
    if args.json:
        print(json.dumps(items, ensure_ascii=False, indent=1))
    else:
        for i in items:
            where = f" #{i['task']}" if i.get('task') else ''
            print(f"{i['hours']:6.1f} ч  {i['kind']:11} {i['title'][:110]}{where}"
                  + (f"  [{', '.join(i['packages'])}]" if i.get('packages') else ''))
        if not items:
            print(f'nothing stuck longer than {args.hours:g} h')
    return 0


if __name__ == '__main__':
    sys.exit(main())
