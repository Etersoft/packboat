"""Read-only event categories shared by the watcher and event journal."""
import hashlib
import json


CATEGORIES = ('unprocessed', 'queued', 'reserved', 'running', 'failed', 'blocked', 'linked', 'processed')


def category(event, number, seen, receipt, done_by_board):
    if event.get('kind') in done_by_board:
        return 'processed'
    if receipt:
        work_status = (receipt.get('pending_work') or {}).get('status')
        if work_status in ('queued', 'running'):
            return work_status
        status = receipt.get('status')
        if status in ('intent', 'queued'):
            return 'queued'
        if status in CATEGORIES:
            return status
        if status == 'done':
            return 'processed'
        return 'blocked'  # Unknown execution state must remain visible.
    return 'unprocessed' if number > seen else 'processed'


def counts(directory, seen, done_by_board):
    from board_event_execution import projection
    execution = projection(directory)
    receipts = {r['sha256']: r for r in execution['records']}
    result = dict.fromkeys(CATEGORIES, 0)
    try:
        lines = (directory / 'review-events.jsonl').read_text().splitlines()
    except OSError:
        lines = []
    for number, raw in enumerate(lines, 1):
        try:
            event = json.loads(raw)
        except ValueError:
            continue
        if isinstance(event, dict):
            receipt = receipts.get(hashlib.sha256(raw.encode()).hexdigest())
            result[category(event, number, seen, receipt, done_by_board)] += 1
    return result, execution.get('error')
