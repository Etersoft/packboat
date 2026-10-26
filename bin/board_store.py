"""Active board plus archived cards. Call write only under review-board.json.lock."""
import json
from pathlib import Path

FIELDS = {'tasks': 'task', 'decisions': 'id'}


def archive_path(path):
    return path.with_name('review-board.archive.json')


def raw(path, default):
    if path.is_symlink():
        raise ValueError(f'Refusing symlinked board: {path}')
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return default


def read(path):
    path = Path(path)
    active = raw(path, {})
    archive = raw(archive_path(path), {})
    for field, key in FIELDS.items():
        values = {str(r[key]): r for r in archive.get(field, [])}
        values.update({str(r[key]): r for r in active.get(field, []) if key in r})
        if values or field in active:
            active[field] = list(values.values()) + [r for r in active.get(field, []) if key not in r]
    return active


def atomic(path, data):
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n')
    tmp.replace(path)


def write(path, data, selected=None):
    archive = raw(archive_path(path), {})
    active = dict(data)
    for field, key in FIELDS.items():
        ids = {str(r[key]) for r in archive.get(field, [])}
        ids.update((selected or {}).get(field, []))
        archive[field], active[field] = [], []
        for row in data.get(field, []):
            # Reopened work returns to the active board.
            reopened = (field == 'decisions' and not row.get('answer')) or (
                field == 'tasks' and (row.get('rework') or {}).get('status') in ('requested', 'working'))
            target = active if str(row.get(key)) not in ids or reopened else archive
            target[field].append(row)
    if any(archive.values()) or archive_path(path).exists():
        atomic(archive_path(path), archive)  # first: a crash can duplicate, never lose a moved row
    atomic(path, active)


def archive_completed(queue):
    import cache
    from jsonstore import locked
    path = queue / 'review-board.json'
    with locked(path, {}) as board:
        selected = {'tasks': set(), 'decisions': set()}
        for card in board.get('tasks', []):
            has, info, _, _ = cache.status('taskoteka-final', f'info-{card["task"]}')
            if has and (info or {}).get('state') in ('DONE', 'DELETED'):
                selected['tasks'].add(str(card['task']))
        # Answers can still drive continuations; retain them until all causally
        # related events have finished. Legacy unrelated answers stay visible.
        import board_ledger
        with board_ledger.snapshot(queue) as view:
            events = view.events()
        finished = ('done', 'linked', 'deferred')
        for decision in board.get('decisions', []):
            related = [r for r in events if r['sha'] == decision.get('source_event')
                       or r.get('decision_id') == decision.get('id')
                       or (r['event'].get('kind') == 'decision' and r['event'].get('id') == decision.get('id'))]
            if (decision.get('answer') and all(r['state'] in finished for r in related)
                    and (related or str(decision.get('task')) in selected['tasks'])):
                selected['decisions'].add(str(decision['id']))
        write(path, board, selected)
        return {k: len(v) for k, v in selected.items()}
