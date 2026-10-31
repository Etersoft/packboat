"""Automatic handover of the queue to the main session while Codex refuses to work, and back.

A worker whose Codex CLI ends with a provider refusal (usage limit, lost login) pauses the queue with the
category 'provider' (board_queue_health.report). The dispatcher service then waits for its other Codex
workers to finish, queues the held jobs again, gives the queue to the session (owner 'agent') and writes a
'queue-owner' event: the session takes the jobs with `board-agents.py next` and runs them itself.
The service stays up in standby and probes Codex with a one-line request - not before the reset time the
refusal named, then every PROBE_INTERVAL. When Codex answers and no session agent is running, the queue
goes back to the dispatcher (another 'queue-owner' event). An owner 'agent' the user chose by hand has no
failover state and is never taken back.
"""
import datetime as dt
import json
import re
import subprocess
import tempfile
import time

import board_ledger
import board_queue
import board_queue_health

PROBE_INTERVAL = 1800  # seconds between Codex probes when the refusal named no reset time
PROBE_TIMEOUT = 180


def retry_at(message):
    """Epoch seconds of «try again at Nov 30th, 2026 2:31 PM» (local time), or None."""
    match = re.search(r'try again at ([A-Z][a-z]{2}) (\d{1,2})(?:st|nd|rd|th)?, (\d{4}) (\d{1,2}:\d{2} [AP]M)', message)
    if not match:
        return None
    try:
        return dt.datetime.strptime(' '.join(match.groups()), '%b %d %Y %I:%M %p').timestamp()
    except ValueError:
        return None


def path(queue):
    return queue / 'evidence/dispatcher-service/failover.json'


def state(queue):
    try:
        return json.loads(path(queue).read_text())
    except (OSError, ValueError):
        return {}


def write(queue, value):
    target = path(queue)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix('.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')
    temporary.replace(target)


def announce(queue, owner, reason):
    record = {'at': board_queue_health.now(), 'kind': 'queue-owner', 'task': None, 'owner': owner, 'reason': reason[:1000]}
    with open(queue / 'review-events.jsonl', 'a') as stream:
        stream.write(json.dumps(record, ensure_ascii=False) + '\n')


def standby(queue):
    """True while the queue is the session's by failover (the service only probes Codex)."""
    with board_queue.ownership(queue) as owner:
        return owner['owner'] == 'agent' and bool(state(queue))


def codex_running(view):
    return [r for r in board_ledger.running(view) if r.get('executor') == 'codex-cli']


def handover(queue):
    """Give a provider-paused queue to the session once no Codex worker runs; True when done.
    The caller holds the service lock, so ownership changes here like board_queue.transfer."""
    with board_queue.ownership(queue) as owner, board_ledger.ledger(queue) as tx, \
            board_queue_health.guard(queue, tx) as health:
        if (owner['owner'] != 'dispatcher' or not health.get('paused')
                or 'provider' not in health.get('categories', []) or codex_running(tx)):
            return False
        reason = health.get('reason', '')
        board_queue_health.continuations(tx, queue, health, 'Codex is unavailable; the main session runs this job.')
        health.update(paused=False, resumed=board_queue_health.now(), automatic_resume='handed over to the session')
        owner['owner'] = 'agent'
        at = retry_at(reason)
        write(queue, {'at': board_queue_health.now(), 'reason': reason, 'retry_at': at,
                      'next_probe': at or time.time() + PROBE_INTERVAL})
    announce(queue, 'agent', 'Codex недоступен, очередь передана основной сессии: ' + reason)
    return True


def probe(codex):
    """True when Codex answers a one-line request."""
    with tempfile.TemporaryDirectory(prefix='codex-probe-') as directory:
        try:
            result = subprocess.run([codex, 'exec', '--sandbox', 'read-only', '--skip-git-repo-check', '--json',
                                     '--cd', directory, '-'], input='Reply with the word OK only.',
                                    capture_output=True, text=True, timeout=PROBE_TIMEOUT)
        except (OSError, subprocess.SubprocessError):
            return False
    return result.returncode == 0 and '"turn.completed"' in result.stdout


def take_back(queue, codex, now=None):
    """In standby: probe Codex when due; give the queue back when it answers and no session agent runs."""
    current = state(queue)
    now = now or time.time()
    if not current or now < current.get('next_probe', 0):
        return False
    if not current.get('answered'):
        if not probe(codex):
            current.update(next_probe=now + PROBE_INTERVAL, probed=board_queue_health.now())
            write(queue, current)
            return False
        current.update(answered=board_queue_health.now())
        write(queue, current)
    with board_queue.ownership(queue) as owner, board_ledger.snapshot(queue) as view:
        if owner['owner'] != 'agent' or board_ledger.running(view):
            return False  # session agents finish first; the queue waits for them
        owner['owner'] = 'dispatcher'
    path(queue).unlink()
    announce(queue, 'dispatcher', 'Codex снова отвечает: очередь возвращена диспетчеру')
    return True
