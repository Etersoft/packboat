"""Tests: put jobs into a queue's job ledger from rows in the shape readers get them
(board_ledger.agent_rows / queue_rows), instead of writing the files the ledger replaced."""
import board_ledger


def seed(directory, agents=(), queue=()):
    """AGENTS: started jobs ({id, packages, executor, started, done, outcome, note, ...});
    QUEUE: waiting jobs in their order."""
    with board_ledger.ledger(directory) as tx:
        for row in agents:
            job = {k: v for k, v in row.items() if k not in ('started', 'done', 'outcome', 'note', 'queued')}
            job.update(packages=row.get('packages') or [], executor=row.get('executor') or 'claude-session',
                       started_at=row.get('started'), claimed_at=row.get('started'), seq=board_ledger.next_seq(tx))
            if row.get('done'):
                outcome = row.get('outcome')
                job.update(state=outcome if outcome in board_ledger.FINISHED else 'done', finished_at=row['done'],
                           result={'summary': row.get('note', ''), **({'status': outcome} if outcome else {})})
            else:
                job['state'] = 'running'
                if row.get('note'):
                    job['note'] = row['note']
            tx.put_job(board_ledger.check_job(job))
        for row in queue:
            board_ledger.enqueue(tx, dict(row, packages=row.get('packages') or []))
