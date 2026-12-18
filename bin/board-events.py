#!/usr/bin/python3
"""The main session's watch over the board events (UPDATE_QUEUE/review-events.jsonl).

  board-events.py wait [--from N]     wait for events not yet marked seen (--from can only go back, never skip:
                                      every event is printed again until `seen` marks it handled)
                                      and print them (line numbers first); while waiting, a heartbeat every 15 s
                                      tells the board "the session is watching". Starting a wait marks lines up
                                      to N as taken. It also wakes the session (exits) when the agent queue
                                      has a free place (board-agents.py: slots > 0 and jobs waiting) —
                                      «slot:» line, at most every SLOT_WAKE s — and when a running agent is
                                      silent past AGENT_STALE_MINUTES — «stale:» lines, once per silence.
                                      So the session never sleeps with work queued: after each wait it handles
                                      the events, takes `board-agents.py next`, checks stale agents, waits again.
                                      Board events the executor owns (board_event_execution) are not shown,
                                      except those waiting for a repair of the automation or handed to the
                                      session (SESSION_ACTION, kinds it owns): their line has an "execution"
                                      field and comes again until board-event-execution.py retry or close.
                                      When the session owns the queue (board-agents.py owner agent) the wait
                                      also runs the queue gate and the event executor the dispatcher runs
                                      otherwise.
  board-events.py seen N              mark the events up to line N as taken (never moves the mark back)
  board-events.py status [TEXT]       what the session is busy with (e.g. "переделываю кэш"); no TEXT - clear
  board-events.py pending [--json]    events not taken yet

State: UPDATE_QUEUE/evidence/events-watch.json {seen, heartbeat, pid, status, status_at}; the board shows
the number of events not taken, the oldest one's age and whether the session watches (heartbeat < 60 s).
Events the board itself completes (commit, rm, run, cancel, ignore, hold, rdeps-task...) need no handling.
"""

import argparse
import hashlib
import importlib.util
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import settings  # noqa: E402
import lavtomate_agent  # noqa: E402
from jsonstore import locked  # noqa: E402

# kinds the board completes itself: logged for history, nothing for the session to do
DONE_BY_BOARD = {'agent-bump', 'commit', 'gcommit', 'rm', 'run', 'cancel', 'ignore', 'hold', 'rdeps-task', 'group-commit',
                 'group-cleanup', 'branch-resync', 'mentee-approve', 'package-ignore', 'package-hold', 'branch-send', 'refresh',
                 'gitery-cleanup', 'branch-chain', 'rdeps-cleanup'}  # + results of external-action jobs
HEARTBEAT = 15
CHECK = 120      # s: how often the wait looks at the agent queue and silent agents
SLOT_WAKE = 600  # s: a free place in the agent queue wakes the session at most this often
SLOT_WAKE_MAX = 3600  # optional backoff applies only to unchanged queue reminders
ALIVE = 60  # s: heartbeat older than this - the session is not watching


def lavtomate_beat(directory, agent=None):
    """Keep the session's Lavtomate address online (it goes offline between the session's own calls) and
    return a wake-up line when unread mail is waiting; told once per unread count."""
    try:
        beat = lavtomate_agent.heartbeat(agent)
    except Exception as error:  # Lavtomate down must never stop the watch over board events
        print(f'lavtomate heartbeat: {type(error).__name__}: {error}', file=sys.stderr, flush=True)
        return ''
    if not beat:
        return ''
    name, unread = beat
    previous = state(directory)
    changed = previous.get('lavtomate_address') != name
    told = 0 if changed else previous.get('lavtomate_unread_told', 0)
    if changed or unread != told:
        update(directory, lavtomate_address=name, lavtomate_unread_told=unread)
    if unread > told:
        return (f'lavtomate: {unread} unread message(s) for {name} - read them: agent_inbox as={name}, '
                'answer or act, then start the wait again')
    return ''


def neighbour_only(task):
    """branch-watch.neighbour_failure(TASK): it failed only on girar's neighbour version check."""
    try:
        spec = importlib.util.spec_from_file_location('branch_watch', Path(__file__).with_name('branch-watch.py'))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.neighbour_failure(task)
    except Exception:  # an unreadable log keeps the ordinary «fix and resend»
        return False

def paths(directory):
    return directory / 'review-events.jsonl', directory / 'evidence/events-watch.json'


def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def events(directory, after=0):
    """[(line, event)] needing the session, after line AFTER."""
    path, _ = paths(directory)
    result = []
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return []
    from board_event_execution import projection, pending, digest, session_records
    receipts = {r['sha256']: r for r in projection(directory)['records'] + session_records(directory)}
    # a worker that asked the user on the board waits for the answer, which resumes it: its SESSION_ACTION
    # is not the session's to do, and showing it again made every wait return at once (scribus order #127)
    try:
        board = json.loads((Path(directory) / 'review-board.json').read_text())
        open_questions = [d for d in board.get('decisions', []) if not d.get('answer')]
        asking = {d['source_job'] for d in open_questions if d.get('source_job')}
        # the session's own question about an event (tdlib, xournalpp) and a worker's report whose job asked
        # (cef, statsmodels) wait for the answer too: shown again they made every wait return at once
        waiting = {d['source_event'] for d in open_questions if d.get('source_event')}
    except (OSError, ValueError):
        asking, waiting = set(), set()
    for number, line in enumerate(lines, 1):
        if not pending(line, number, after, receipts):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get('kind') not in DONE_BY_BOARD:
            record = receipts.get(digest(line))
            if record and record['state'] == 'session' and (
                    set(record.get('jobs') or []) & asking or event.get('job') in asking
                    or any(record['sha256'].startswith(sha) for sha in waiting)):
                continue
            if record:  # a repair: the executor stopped and the session fixes the automation
                event = dict(event, execution={'state': record['state'], 'reason': record.get('reason'),
                                               'event': record['sha256'][:16], 'jobs': record['jobs'][-3:]})
            result.append((number, event))
    return result


def line_count(directory):
    try:
        return len(paths(directory)[0].read_text().splitlines())
    except OSError:
        return 0


def state(directory):
    try:
        return json.loads(paths(directory)[1].read_text())
    except (OSError, ValueError):
        return {}


def update(directory, **fields):
    with locked(paths(directory)[1], {}) as data:
        data.update(fields)
        return dict(data)


def summary(directory):
    """For the board: {'pending', 'oldest', 'watching', 'heartbeat', 'status', 'status_at', 'seen'}."""
    data = state(directory)
    pending = events(directory, data.get('seen', 0))
    from board_event_status import counts
    categories, execution_error = counts(directory, data.get('seen', 0), DONE_BY_BOARD)
    beat = data.get('heartbeat')
    watching = bool(beat) and time.time() - datetime.fromisoformat(beat).timestamp() < ALIVE
    return {'counts': categories, 'execution_error': execution_error, 'pending': len(pending), 'oldest': pending[0][1].get('at') if pending else None,
            'kinds': sorted({e.get('kind') for _, e in pending}), 'watching': watching, 'heartbeat': beat,
            'status': data.get('status') or '', 'status_at': data.get('status_at'), 'seen': data.get('seen', 0),
            'agent': data.get('agent') or ''}


def agents_module():
    spec = importlib.util.spec_from_file_location('board_agents', Path(__file__).with_name('board-agents.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def failed_tasks():
    """Our FAILED tasks from the cached task list (girar_tasks; no request of its own)."""
    import cache
    import girar_tasks
    has, tasks, _, _ = cache.status('taskoteka-tasks', json.dumps({'user': girar_tasks.USER}, sort_keys=True), ttl=None)
    return [t for t in (tasks or []) if t.get('state') == 'FAILED'] if has else []


def nonnegative(value):
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError('must be nonnegative')
    return number


def agent_wakeups(directory, queue_slots=None, slot_backoff=False):
    """Lines that must wake the session: a free place with jobs queued, agents gone silent (each silence once)."""
    agents = agents_module()
    lines, data = [], state(directory)
    with agents.board_queue.ownership(directory) as owner:
        manual = owner['owner'] == 'agent'
    if manual:  # nobody else runs them: the dispatcher service does not start on a session-owned queue
        import board_event_execution
        if not agents.board_queue_health.tick(directory):
            board_event_execution.tick(directory)
    import board_ledger
    # a job waiting for its prerequisite task (branch send after the Sisyphus TESTED) is not startable: it must not
    # wake the session every 10 min with «slot: ... take them» while `next` has nothing to start (2026-11-26)
    queue = [job for job in board_ledger.queue_rows(directory) if agents.board_queue.ready(job)]
    running = board_ledger.agent_rows(directory)
    building = [job for job in queue if job.get('kind') not in agents.FREE_KINDS]
    free = 0 if agents.busy_host() else agents.limit() - len(agents.running(running))
    woke = data.get('slot_woke') or ''
    signature = json.dumps([queue, [(a.get('id'), a.get('done')) for a in running],
                            free, queue_slots], sort_keys=True)
    signature = hashlib.sha256(signature.encode()).hexdigest()
    changed = signature != data.get('slot_signature')
    delay = data.get('slot_delay', SLOT_WAKE) if slot_backoff and not changed else SLOT_WAKE
    if manual and queue and queue_slots != 0 and (free > 0 or len(building) < len(queue)) and (
            not woke or (slot_backoff and changed)
            or time.time() - datetime.fromisoformat(woke).timestamp() >= delay):
        command = 'board-agents.py next'
        capacity = f', session capacity {queue_slots}' if queue_slots is not None else ''
        if queue_slots is not None:
            command += f' --max-start {queue_slots}'
        lines.append(f'slot: {max(free, 0)} build slots{capacity}, {len(queue)} queued — take them: {command}')
        update(directory, slot_woke=now(), slot_signature=signature,
               slot_delay=min(delay * 2, SLOT_WAKE_MAX) if slot_backoff and woke and not changed else SLOT_WAKE)
    failed = failed_tasks()  # our tasks that went FAILED (each try once): nobody may leave them hanging
    seen_failed = set(data.get('failed_told') or [])
    new_failed = [t for t in failed if f"{t['id']}@{t['try']}.{t['iter']}" not in seen_failed]
    for t in new_failed:
        subs = ' '.join(sorted({(x.get('pkgname') or x.get('dir', '').rsplit('/', 1)[-1].removesuffix('.git'))
                                for x in (t.get('subtasks') or {}).values() if isinstance(x, dict)} - {''}))
        if t.get('repo') != 'sisyphus' and neighbour_only(t['id']):
            # mediawiki p11 #442411 (2026-11-26): «fix and resend» sent the session to a log with nothing to fix
            lines.append(f"failed: #{t['id']} {t.get('repo')} try {t['try']} FAILED ({subs}): only the neighbour version "
                         'check (Sisyphus task not committed yet) - nothing to fix: branch-watch.py chain links it '
                         'to the Sisyphus task (the board does it every 10 min)')
            continue
        lines.append(f"failed: #{t['id']} {t.get('repo')} try {t['try']} FAILED ({subs}): read the log, fix and resend "
                     '(rework into the same task)')
    if new_failed:
        update(directory, failed_told=sorted(seen_failed | {f"{t['id']}@{t['try']}.{t['iter']}" for t in new_failed})[-300:])
    told = set(data.get('stale_told') or [])
    silent = agents.stale(directory)
    for row in silent:
        key = f"{row['id']}@{row['last_activity']}"
        if key not in told:
            lines.append(f"stale: {row['id']} executor unconfirmed for {row['minutes']} min "
                         f"({row['description']}): check live executors (ListAgents), "
                         'alive: note; stopped: resume or done + enqueue')
            told.add(key)
    if silent:
        update(directory, stale_told=sorted(told)[-200:])
    if any(line.startswith(('stale:', 'failed:')) for line in lines):
        update(directory, slot_woke='', slot_delay=SLOT_WAKE)
    return lines


def wait(directory, start, agent=None, queue_slots=None, slot_backoff=False):
    # the seen mark moves only with `seen N` after the events are handled: a restarted wait shows them again
    update(directory, pid=os.getpid(), heartbeat=now(), **({'agent': agent} if agent else {}))
    checked = beat = 0
    while True:
        if time.time() - beat > lavtomate_agent.BEAT:
            beat = time.time()
            mail = lavtomate_beat(directory, agent or state(directory).get('agent'))
            if mail:
                print(mail)
                return 0
        found = events(directory, start)
        if found:
            # A concurrently appended event must not be acknowledged without being printed.
            # repair lines come again whatever the cursor (board_event_execution), so they may be older than START
            last = max([start] + [number for number, _ in found])
            update(directory, slot_woke='', slot_delay=SLOT_WAKE)
            print(f'{len(found)} event(s) to handle, lines {start + 1}..{last} - handle EVERY line '
                  f'below, then `board-events.py seen {last}`')
            for number, event in found:
                print(number, json.dumps(event, ensure_ascii=False)[:600])
            return 0
        if time.time() - checked > CHECK:
            checked = time.time()
            try:
                wake = agent_wakeups(directory, queue_slots, slot_backoff)
            except Exception as error:  # the queue check must never stop the watch over events
                wake = []
                print(f'agent check: {type(error).__name__}: {error}', file=sys.stderr, flush=True)
            if wake:
                print('\n'.join(wake))
                return 0
        update(directory, heartbeat=now(), pid=os.getpid())
        time.sleep(HEARTBEAT)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--queue', type=Path)
    sub = parser.add_subparsers(dest='command', required=True)
    p = sub.add_parser('wait')
    p.add_argument('--from', dest='start', type=int)
    p.add_argument('--queue-slots', type=nonnegative,
                   help='available session worker slots now; 0 suppresses only queue reminders; '
                        'recompute and restart after a worker finishes (default: host limit only)')
    p.add_argument('--slot-backoff', action='store_true',
                   help='back off unchanged queue reminders up to 1 hour; events still checked every 15 s')
    p.add_argument('--agent', default=os.environ.get('BOARD_WATCH_AGENT', ''),
                   help='who watches: agent name and model, shown on the board («агент следит: …»); '
                        'kept from the previous wait when not given (env BOARD_WATCH_AGENT)')
    sub.add_parser('seen').add_argument('line', type=int)
    sub.add_parser('status').add_argument('text', nargs='*')
    sub.add_parser('pending').add_argument('--json', action='store_true')
    args = parser.parse_args()
    directory = args.queue or settings.require_queue()
    if args.command == 'wait':
        seen = state(directory).get('seen', line_count(directory))
        start = min(args.start, seen) if args.start is not None else seen  # never past an unhandled event
        return wait(directory, start, args.agent, args.queue_slots, args.slot_backoff)
    if args.command == 'seen':
        # never back: an older number (a repair line shown again) must not re-open handled events
        update(directory, seen=max(args.line, state(directory).get('seen', 0)))
    elif args.command == 'status':
        update(directory, status=' '.join(args.text), status_at=now())
    else:
        found = events(directory, state(directory).get('seen', 0))
        if args.json:
            print(json.dumps([{'line': n, **e} for n, e in found], ensure_ascii=False, indent=1))
        for number, event in found if not args.json else ():
            print(number, json.dumps(event, ensure_ascii=False)[:300])
    return 0


if __name__ == '__main__':
    sys.exit(main())
