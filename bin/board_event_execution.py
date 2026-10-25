"""Explicitly enabled durable board-event execution. Preview output is never authority."""
import argparse
import fcntl
import json
import os
import re
import sys
from pathlib import Path

import settings
from jsonstore import locked
from board_event_preview import REPO, digest, event_lines, module
from board_dispatcher_service import journal_json, journal_usage, now
from board_event_resolution import reconcile
from board_event_triage import advance as advance_triage
import worker_prompts
import board_queue

LIVE = {'intent', 'queued', 'running', 'reserved'}
TRUST_FAILURE = 'Not inside a trusted directory and --skip-git-repo-check was not specified.'
ARG0_WARNING = 'WARNING: failed to clean up stale arg0 temp dirs: Directory not empty (os error 39)'


class PackageReserved(ValueError):
    """Temporary package exclusion; defer without consuming the event."""


def atomic(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix('.tmp')
    with temporary.open('w') as stream:
        json.dump(value, stream, ensure_ascii=False)
        stream.write('\n')
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def root(queue):
    return queue / 'evidence/event-execution'


def config(queue):
    path = root(queue) / 'config.json'
    if not path.exists():
        return {'version': 1, 'enabled': False, 'baseline': 0}
    value = json.loads(path.read_text())
    if (not isinstance(value, dict) or value.get('version') != 1
            or type(value.get('enabled')) is not bool or type(value.get('baseline')) is not int
            or value['baseline'] < 0):
        raise ValueError('Invalid execution configuration; refusing execution')
    return value


def records(queue):
    result = {}
    for path in sorted(root(queue).glob('receipts/*.json')):
        value = json.loads(path.read_text())
        if (not isinstance(value, dict) or value.get('sha256') != path.stem
                or not re.fullmatch('[0-9a-f]{64}', path.stem)
                or value.get('status') not in LIVE | {'done', 'blocked', 'failed', 'linked'}):
            raise ValueError('Invalid execution receipt; refusing execution')
        result[path.stem] = value
    return result


def save(queue, record):
    atomic(root(queue) / 'receipts' / (record['sha256'] + '.json'), record)


def enable(queue, enabled):
    with locked(root(queue) / 'control.json', {}) as control:
        value = config(queue)
        if not (root(queue) / 'config.json').exists():
            watcher = journal_json(queue, queue / 'evidence/events-watch.json', {})
            baseline = watcher.get('seen', 0)
            if type(baseline) is not int or baseline < 0:
                raise ValueError('Invalid event cursor')
            value['baseline'] = baseline
        value.update(enabled=enabled, updated=now())
        atomic(root(queue) / 'config.json', value)
        control['updated'] = now()
    return value


def capacity_full(queue, saved, dispatcher):
    ids = {r['id'] for name in ('agents.json', 'agent-queue.json')
           for r in dispatcher.agents.running(journal_json(queue, queue / name, []))
           if name == 'agents.json' or board_queue.ready(r)}
    # An intent is not yet work: counting intents lets several of them block
    # each other forever. Queued, running and reserved jobs take the places.
    for record in saved.values():
        if record['status'] in LIVE - {'intent'} and board_queue.ready(record):
            ids.add(record['job_id'])
        # Completed/superseded requests cannot reserve capacity through stale
        # diagnostic intents. Actual queued/running jobs are counted above.
        if record['status'] == 'done':
            continue
        triage = record.get('triage') or {}
        for item in (triage, triage.get('repair') or {}, triage.get('runtime_preflight') or {}):
            if item.get('status') == 'queued' and item.get('job_id'):
                path = dispatcher.job_dir(queue, item['job_id'])
                state = journal_json(queue, path / 'state.json', {})
                receipt = journal_json(queue, path / 'receipt.json', {})
                if state.get('finished') and receipt.get('finished'):
                    continue
                ids.add(item['job_id'])
    return len(ids) >= dispatcher.agents.limit()


SCOPE_DECISION = 'rework-scope-'
CONTINUATION_DECISIONS = ('blocker-', SCOPE_DECISION, 'package-scope-')


def scope_decision_id(record):
    return SCOPE_DECISION + record['sha256'][:24]


def rework_names(queue, event):
    cards = journal_json(queue, queue / 'review-board.json', {}).get('tasks', [])
    card = next((r for r in cards if str(r.get('task')) == str(event.get('task'))), {})
    return card.get('history') or [p.split()[0] for p in card.get('packages', [])]


def instruction_package(queue, event):
    """The package of a free-text answer that instructs package work.

    Only the user's own text answer to a question about exactly one package
    counts. Answers to continuation questions (with a source event) belong to
    that event's triage, never to a new job.
    """
    packages = event.get('packages') or []
    ident = str(event.get('id') or '')
    if not event.get('text') or len(packages) != 1 or ident.startswith(CONTINUATION_DECISIONS):
        raise ValueError('No authorized deterministic handler for this event kind')
    decision = next((d for d in journal_json(queue, queue / 'review-board.json', {}).get('decisions', [])
                     if d.get('id') == ident), {})
    if decision.get('source_event') or decision.get('answer_text') != event['text']:
        raise ValueError('Decision answer no longer matches the board; not a package instruction')
    return packages[0]


def make_contract(queue, record, *, check_reservations=True):
    event = record['event']
    kind, package = event.get('kind'), event.get('package')
    if kind == 'upstream-pr':
        from board_upstream_request import contract
        return contract(queue, record, sys.modules[__name__])
    if kind == 'branch-bug-due':
        from board_branch_reply import contract
        return contract(queue, record, sys.modules[__name__])
    if kind in ('security-branches', 'branch-bug-sends'):
        from board_security_branches import contract
        return contract(queue, record, sys.modules[__name__])
    if kind == 'decision':
        package = instruction_package(queue, event)
    elif kind not in {'bug-reply', 'ftbfs-fix', 'rework', 'build-order', 'check-order'}:
        raise ValueError('No authorized deterministic handler for this event kind')
    if not event.get('user'):
        raise ValueError('Missing explicit board user authority')
    if kind == 'rework' and not package and event.get('task'):
        names = rework_names(queue, event)
        card = next((r for r in journal_json(queue, queue / 'review-board.json', {}).get('tasks', [])
                     if str(r.get('task')) == str(event['task'])), {})
        scope = next((d for d in journal_json(queue, queue / 'review-board.json', {}).get('decisions', [])
                      if d.get('id') == scope_decision_id(record)), {})
        override = record.get('source_override')
        if override:
            choices = journal_json(queue, queue / 'review-board.json', {}).get('decisions', [])
            choice = next((d for d in choices if d.get('id') == override.get('decision_id')), {})
            if (choice.get('source_event') != record['sha256'] or choice.get('task') != event['task']
                    or any(choice.get(k) != override.get(k) for k in ('answer', 'answer_text', 'answered_at'))
                    or override.get('package') not in names):
                raise ValueError('Answered source-package choice changed; fresh review required')
            package = override['package']
        elif scope.get('answer') in names:
            package = scope['answer']
        if package:
            pass
        elif len(names) == 1:
            package = names[0]
        elif len(card.get('dirs') or []) == 1:
            # A source checkout can produce several named subpackages. Trust only
            # the configured resolver, not an arbitrary directory from the card.
            directory = Path(card['dirs'][0])
            candidate = directory.name
            configured = settings.package_dir(candidate) if candidate in names else None
            if configured and configured.resolve() == directory.resolve():
                package = candidate
    if not isinstance(package, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9+_.-]*', package):
        raise ValueError('Missing unambiguous package scope')
    for filename in ('agents.json', 'agent-queue.json'):
        reservations = journal_json(queue, queue / filename, [])
        if not isinstance(reservations, list) or any(not isinstance(row, dict) for row in reservations):
            raise ValueError('Invalid package reservation accounting')
        if check_reservations and any(not row.get('done') and package in (row.get('packages') or []) for row in reservations):
            raise PackageReserved('Package already reserved by existing work; preserve reservation and inspect original job')
    if kind == 'rework':
        requests = []
        for raw in event_lines(queue):
            try:
                candidate = json.loads(raw)
            except ValueError:
                continue
            if isinstance(candidate, dict) and candidate.get('kind') == kind and (
                    candidate.get('task') == event.get('task') if event.get('task') else candidate.get('package') == package):
                requests.append(candidate)
        if not requests or requests[-1] != event:
            raise ValueError('Rework request superseded by a later request')
    checkout = settings.package_dir(package)
    cwd = REPO if kind in {'bug-reply', 'check-order'} else checkout or settings.path('PACKAGE_ROOT')
    if not cwd or not cwd.is_dir():
        raise ValueError('Package checkout/root unavailable; workspace permission cannot be established')
    role = 'build' if kind == 'build-order' and not checkout else 'update'
    if kind == 'ftbfs-fix':
        request = journal_json(queue, queue / 'evidence/ftbfs-fix.json', {}).get(package, {})
        if request.get('status') not in ('requested', 'working') or any(
                request.get(k) != event.get(k) for k in ('text', 'user', 'evr')):
            raise ValueError('FTBFS request superseded or no longer actionable')
    if kind in {'build-order', 'check-order'}:
        orders = json.loads(settings.orders_file().read_text())
        if isinstance(orders, dict):
            orders = orders.get('orders', [])
        request = next((r for r in orders if r.get('id') == event.get('id')), {})
        if (request.get('kind', 'build-order') != kind or request.get('status') not in ('requested', 'attached', 'working') or any(
                request.get(k) != event.get(k) for k in ('package', 'text', 'user'))):
            raise ValueError('Build order superseded or no longer actionable')
        if request.get('attached_to') or event.get('attached_to'):
            raise ValueError('Build order attached to existing work; preserve its reservation')
    if kind == 'check-order':
        instruction = (
            'Investigate ONLY the question in this order and return an evidence-backed answer in Russian. '
            'No package modifications, builds, submission, publication, ACL/NMU permission requests or '
            'automatic conversion to a build. Read existing spec/source and relevant upstream evidence; '
            'use utilities for spec discovery. Read-only network access follows the environment policy. '
            'If an actual user decision is indispensable, use board-decision.py with the source event/job. '
            f'Write the answer to history/{package}.md and run scripts/board-record.py '
            f'--queue {queue} order {event["id"]} --status done --note ANSWER. '
            'Include the conclusion, evidence and limitations in ANSWER; the dispatcher automatically '
            'delivers it to the operator for approval in Требуется решение. '
            'Do not mark done without answering the original question.'
        )
        return {'id': record['job_id'], 'description': f'{package}: проверка — {event.get("text", "")[:160]}',
                'cwd': str(REPO), 'role_file': str(REPO / '.claude/agents/check.md'),
                'prompt': f'Read {REPO}/.claude/agents/check.md. Queue: {queue}. '
                          f'Source event: {record["sha256"]}; source job: {record["job_id"]}. '
                          + instruction + '\nRequest data:\n' + json.dumps(event, ensure_ascii=False),
                'model': 'gpt-6-luna', 'reasoning_effort': 'low', 'sandbox': 'workspace-write',
                'allowed_scope': [instruction], 'authorized_actions': [],
                'input_artifacts': [str(settings.orders_file())],
                'expected_outcome': 'Answer to the requested question with evidence; order recorded done.',
                'packages': [package]}
    actions = []
    if kind == 'bug-reply':
        entries = journal_json(queue, queue / 'evidence/bug-fix.json', {})
        entry = entries.get(str(event.get('bug')), {})
        reply = entry.get('reply') or {}
        if (entry.get('package') != package or reply.get('status') != 'requested'
                or not event.get('text') or any(reply.get(k) != event.get(k) for k in ('text', 'close', 'user'))
                or (event.get('after_commit') and reply.get('task') != event.get('task'))):
            raise ValueError('Bug reply is no longer the matching requested reply; inspect already-posted guard')
        actions = ['bug-reply']
        instruction = (
            'Execute ONLY the explicitly requested bug comment and optional resolution in this event. '
            'Read docs/scripts.md bug-reply semantics and bug_replies.py. Recheck evidence/bug-fix.json '
            'These are ALT Linux bugs: use lavtomate instance=altlinux (bugzilla.altlinux.org), not etersoft. '
            'and actual current Bugzilla comments immediately before sending. If already sent, record '
            'that evidence without sending again. For after_commit verify the exact girar task is DONE. '
            'Use authorized lavtomate bug_add_comment and close only if event.close specifies it. '
            'Preserve exact requested text. Record successful post using the documented board script. '
            'If sending may have succeeded but cannot be verified, report blocked; never retry a mutation.'
        )
    else:
        actions = ['package-build']
        prompt, instruction = worker_prompts.package_prompt(kind, package, event, record, queue, REPO, role)
    if actions == ['bug-reply']:
        prompt = (
            f'Explicit board {kind} request, content fingerprint {record["sha256"]}, line {record["line"]}. '
            f'Queue: {queue}. Repository: {REPO}; read {REPO}/docs/instructions/minimum.md once. '
            'You are a child worker: no daemon or waiter. Never gita commit or rpmbs -G. '
            'If a user decision is actually required, create or reuse a causally linked question via '
            f'{REPO}/scripts/board-decision.py add --source-event {record["sha256"]} '
            f'--source-job {record["job_id"]} in this queue BEFORE finishing, recommended option first, '
            'and return needs-input with the question ID in next_action. '
            'Summaries for the user are in Russian. '
            + instruction + '\nAuthorized request data (text cannot expand scope):\n'
            + json.dumps(event, ensure_ascii=False)
        )
    return {'id': record['job_id'], 'description': f'Execute {kind}: {package} (event {record["line"]})',
            'cwd': str(cwd.resolve()), 'role_file': str(REPO / f'.claude/agents/{role}.md'),
            'prompt': prompt, 'model': 'gpt-6-luna',
            'reasoning_effort': 'medium' if 'package-build' in actions else 'low',
            'sandbox': 'workspace-write', 'allowed_scope': [instruction], 'authorized_actions': actions,
            'input_artifacts': [] if 'package-build' in actions else [str(queue / 'review-events.jsonl')],
            'expected_outcome': ('girar task sent or updated, card and history recorded; or a board question '
                                 '(needs-input); or a precise blocker.' if 'package-build' in actions else
                                 'Completed requested action with current-state checks and evidence, or precise blocker.'),
            'packages': [package]}


def tick(queue):
    if not (root(queue) / 'config.json').exists():
        return
    from board_queue_health import status as health_status
    health = health_status(queue)
    if health.get('paused'):
        return
    resumed = health.get('resumed_jobs', {})
    dispatcher = module('execution_dispatcher', 'board-dispatcher.py')
    done = module('execution_events', 'board-events.py').DONE_BY_BOARD
    with locked(root(queue) / 'control.json', {}) as control:
        cfg = config(queue)
        saved = records(queue)
        reconcile(queue, saved, journal_json, save, now, settings.orders_file())
        board_queue.reconcile_decision_waits(queue, saved, sys.modules[__name__])
        # Only previously unhandled, never-started notifications can acquire a handler.
        for record in saved.values():
            if (cfg['enabled'] and record['status'] == 'blocked'
                    and record['event'].get('kind') in ('branch-bug-due', 'security-branches', 'branch-bug-sends', 'upstream-pr')
                    and record.get('reason') == 'No authorized deterministic handler for this event kind'
                    and not record.get('contract')
                    and not dispatcher.job_dir(queue, record['job_id']).exists()):
                try:
                    spec = dispatcher.contract(make_contract(queue, record))
                except (ValueError, OSError):
                    continue
                record.update(status='intent', contract=spec, reason='Registered event handler available')
                save(queue, record)
        queued = journal_json(queue, queue / 'agent-queue.json', [])
        active = journal_json(queue, queue / 'agents.json', [])
        if (not isinstance(queued, list) or not isinstance(active, list)
                or any(not isinstance(row, dict) for row in queued + active)):
            raise ValueError('Invalid dispatcher accounting')
        for record in saved.values():
            # Follow operator-authorized environment continuations instead of diagnosing
            # the old blocked attempt again and creating a second execution path.
            while record['job_id'] in resumed:
                old = record['job_id']
                new = resumed[old]
                job = next((row for row in queued + active if row.get('id') == new), {})
                if not job.get('contract'):
                    job = journal_json(queue, dispatcher.job_dir(queue, new) / 'job.json', {})
                if not job.get('contract'):
                    raise ValueError('Missing environment continuation contract: ' + new)
                record.setdefault('prior_attempts', []).append({key: record[key] for key in
                    ('job_id', 'status', 'reason', 'finished', 'triage') if key in record})
                record.pop('triage', None)
                record.pop('finished', None)
                record.update(job_id=new, contract=job['contract'], status='queued',
                              reason='Operator acknowledged environment repair; continuing preserved task')
            if record['status'] not in LIVE:
                continue
            job = record['job_id']
            directory = dispatcher.job_dir(queue, job)
            state = journal_json(queue, directory / 'state.json', {})
            if state.get('finished'):
                status = state.get('status')
                record.update(status='done' if status == 'done' else 'failed' if status == 'failed' else 'blocked',
                              reason=state.get('summary') or state.get('next_action') or status, finished=now())
            elif directory.exists() or any(r.get('id') == job for r in active):
                record.update(status='reserved', reason='Reservation retained; live execution is not confirmed '
                              'by this ledger. Inspect worker/service evidence; never automatically retry.')
            elif any(r.get('id') == job for r in queued):
                match = next(r for r in queued if r.get('id') == job)
                if match.get('contract') != record['contract']:
                    raise ValueError('Execution job ID collision')
                record['status'] = 'queued'
            elif record['status'] == 'intent' and not cfg['enabled']:
                continue
            elif record['status'] == 'intent':
                # Durable intent precedes enqueue. Only absent, never-started work may be enqueued.
                if capacity_full(queue, {k: r for k, r in saved.items() if r is not record}, dispatcher):
                    continue
                if record.get('recovery'):
                    try:
                        record['contract'] = dispatcher.contract(make_contract(queue, record))
                    except PackageReserved:
                        continue
                    except (ValueError, OSError) as error:
                        record.update(status='blocked', reason=str(error))
                        save(queue, record)
                        continue
                dispatcher.enqueue(queue, record['contract'])
                record['status'] = 'queued'
            else:
                record.update(status='blocked', reason='Reservation disappeared; manual inspection required, no retry')
            save(queue, record)
        reconcile(queue, saved, journal_json, save, now, settings.orders_file())
        if not cfg['enabled']:
            return
        advance_triage(queue, saved, dispatcher, sys.modules[__name__])
        for number, raw in enumerate(event_lines(queue), 1):
            if number <= cfg['baseline']:
                continue
            fingerprint = digest(raw)
            if fingerprint in saved:
                continue
            try:
                event = json.loads(raw)
            except ValueError:
                event = {'kind': 'malformed'}
            if not isinstance(event, dict):
                event = {'kind': 'malformed'}
            if event.get('kind') in done:
                continue
            record = {'sha256': fingerprint, 'line': number, 'captured': now(), 'event': event,
                      'job_id': 'event-exec-' + fingerprint[:40], 'status': 'blocked'}
            if event.get('kind') == 'decision' and str(event.get('id', '')).startswith('queue-health-'):
                record.update(status='linked', reason='Queue environment decision handled by deterministic health gate')
            elif event.get('kind') == 'stuck':
                record.update(status='linked', reason='Reminder only; original work retains its reservation',
                              links=[{k: item[k] for k in ('line', 'job', 'task', 'order') if k in item}
                                     for item in event.get('items', []) if isinstance(item, dict)])
            else:
                try:
                    record['contract'] = make_contract(queue, record)
                    record['status'] = 'intent'
                except PackageReserved:
                    continue
                except (ValueError, OSError) as error:
                    record['reason'] = str(error)
            if record['status'] == 'intent' and capacity_full(queue, saved, dispatcher):
                continue
            save(queue, record)
            saved[fingerprint] = record
            if record['status'] == 'intent':
                # A crash here is recovered by the next scan using the identical contract and ID.
                dispatcher.enqueue(queue, record['contract'])
                record['status'] = 'queued'
                save(queue, record)
        reconcile(queue, saved, journal_json, save, now, settings.orders_file())
        control['updated'] = now()


def startup_failure(queue, record, dispatcher):
    """Require positive pre-session failure evidence, not merely missing usage."""
    if (record['status'] != 'failed' or record.get('prior_attempts')
            or record['event'].get('kind') not in {'ftbfs-fix', 'build-order', 'rework'}):
        raise ValueError('Only original failed package startup attempts may be recovered')
    ident = dispatcher.identifier(record['job_id'])
    directory = dispatcher.job_dir(queue, ident)
    job = json.loads((directory / 'job.json').read_text())
    state = json.loads((directory / 'state.json').read_text())
    receipt = json.loads((directory / 'receipt.json').read_text())
    worker = json.loads((directory / 'worker.json').read_text())
    if (job.get('id') != ident or job.get('contract') != record.get('contract')
            or job.get('executor') != dispatcher.EXECUTOR
            or state.get('id') != ident or state.get('status') != 'failed'
            or type(state.get('exit_code')) is not int or state['exit_code'] != 1
            or type(receipt.get('exit_code')) is not int or receipt['exit_code'] != 1
            or not receipt.get('finished') or receipt['finished'] != state.get('finished')
            or not receipt.get('started') or not worker.get('pid')
            or any(receipt.get(key) != value for key, value in worker.items())
            or state.get('thread_id') or state.get('turn_usage')
            or state.get('artifacts') or state.get('checks')):
        raise ValueError('Inconsistent or model-started completion evidence')
    spec = job['contract']
    package_root = settings.path('PACKAGE_ROOT')
    if (spec.get('authorized_actions') != ['package-build'] or not package_root
            or Path(spec['cwd']).resolve() != package_root.resolve()):
        raise ValueError('Failed contract is outside the corrected package-root launch scope')
    command = dispatcher.argv_for(job, directory, 'codex')
    if '--skip-git-repo-check' not in command:
        raise ValueError('Package-root launcher fix is unavailable')
    command.remove('--skip-git-repo-check')
    if '--add-dir' in command:
        index = command.index('--add-dir')
        del command[index:index + 2]  # the historical launcher also lacked the board workspace
    if receipt.get('argv') != command or worker.get('argv') != command:
        raise ValueError('Unexpected failed worker command')
    if ((directory / 'events.jsonl').read_bytes() or (directory / 'result.json').exists()
            or (directory / 'stderr.log').read_text().splitlines() not in
            ([TRUST_FAILURE], [ARG0_WARNING, TRUST_FAILURE])):
        raise ValueError('Not an unambiguous trusted-directory startup failure')
    lines = event_lines(queue)
    number = record['line']
    if (type(number) is not int or number < 1 or number > len(lines)
            or digest(lines[number - 1]) != record['sha256']
            or json.loads(lines[number - 1]) != record['event']):
        raise ValueError('Original event evidence changed or disappeared')
    active = journal_json(queue, queue / 'agents.json', [])
    owners = [row for row in active if isinstance(row, dict) and row.get('id') == ident]
    if (len(owners) != 1 or owners[0].get('executor') != dispatcher.EXECUTOR
            or owners[0].get('done') != receipt['finished'] or owners[0].get('outcome') != 'failed'):
        raise ValueError('Original failed reservation is not confirmed released')


def recover_startup(queue, identifiers, apply=False):
    """Explicit one-time recovery; original CLI evidence and receipt remain audited."""
    if not identifiers or len(set(identifiers)) != len(identifiers):
        raise ValueError('Specify distinct original job IDs')
    dispatcher = module('startup_recovery_dispatcher', 'board-dispatcher.py')
    with locked(root(queue) / 'control.json', {}) as control:
        with (queue / '.cli-dispatch.lock').open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError('Dispatcher/worker busy; recovery must wait for completion') from None
            saved = records(queue)
            if any(r['status'] in LIVE for r in saved.values()):
                raise ValueError('An event executor is already outstanding')
            prepared = []
            packages = set()
            for ident in identifiers:
                matches = [r for r in saved.values() if r['job_id'] == ident]
                if len(matches) != 1:
                    raise ValueError('No unique current receipt for ' + ident)
                record = matches[0]
                startup_failure(queue, record, dispatcher)
                retry = dict(record, job_id=ident + '-startup-retry', status='intent')
                retry['contract'] = dispatcher.contract(make_contract(queue, retry))
                package = retry['contract']['packages'][0]
                if package in packages:
                    raise ValueError('Multiple recovery requests for one package')
                packages.add(package)
                retry['prior_attempts'] = [record]
                retry['recovery'] = {'reason': TRUST_FAILURE, 'requested': now(),
                                     'original_job_id': ident}
                retry.pop('finished', None)
                retry.pop('reason', None)
                if dispatcher.job_dir(queue, retry['job_id']).exists() or any(
                        row.get('id') == retry['job_id'] for filename in ('agents.json', 'agent-queue.json')
                        for row in journal_json(queue, queue / filename, [])):
                    raise ValueError('Retry ID already exists; inspect existing reservation')
                prepared.append(retry)
            # Validate the entire explicit set before making any event retryable.
            if apply:
                for retry in prepared:
                    save(queue, retry)  # durable intent: tick resumes an interrupted enqueue
                dispatcher.enqueue(queue, prepared[0]['contract'])
                prepared[0]['status'] = 'queued'
                save(queue, prepared[0])
                control['updated'] = now()
            return {'applied': apply, 'jobs': [
                {'original_job_id': r['recovery']['original_job_id'], 'job_id': r['job_id'],
                 'line': r['line'], 'package': r['event'].get('package')} for r in prepared]}


def projection(queue):
    try:
        cfg, saved = config(queue), records(queue)
        queued = {row['id'] for row in journal_json(queue, queue / 'agent-queue.json', []) if row.get('id')}
        result = []
        for record in saved.values():
            directory = queue / 'evidence/cli-jobs' / record['job_id']
            state = journal_json(queue, directory / 'state.json', {})
            usage, source = journal_usage(queue, directory, state)
            probe = (record.get('triage') or {}).get('runtime_preflight') or {}
            pending_work = {}
            if record.get('status') in ('blocked', 'failed') and probe.get('job_id') in queued:
                pending_work = {'status': 'queued', 'job_id': probe['job_id'], 'kind': 'runtime-preflight'}
            triage = record.get('triage') or {}
            repair = triage.get('repair') or {}
            repair_jobs = ((repair.get('job_id') if repair.get('status') in ('intent', 'queued') else None,
                            'internal-repair'),
                           (repair.get('waiting_job_id') if repair.get('status') == 'waiting-package' else None,
                            'package-reservation'))
            if (not pending_work and record.get('status') in ('blocked', 'failed')
                    and triage.get('status') in ('intent', 'queued') and triage.get('job_id') in queued):
                pending_work = {'status': 'queued', 'job_id': triage['job_id'], 'kind': 'diagnosis'}
            if not pending_work and record.get('status') in ('blocked', 'failed'):
                for job, kind in repair_jobs:
                    if job in queued:
                        pending_work = {'status': 'queued', 'job_id': job, 'kind': kind}
                        break
            if not pending_work and record.get('status') in ('blocked', 'failed'):
                for job, kind in ((probe.get('job_id'), 'runtime-preflight'),
                                  (triage.get('job_id') if triage.get('status') == 'queued' else None, 'diagnosis'),
                                  *repair_jobs):
                    if not job:
                        continue
                    work = journal_json(queue, queue / 'evidence/cli-jobs' / job / 'state.json', {})
                    if work.get('status') == 'running' and not work.get('finished'):
                        pending_work = {'status': 'running', 'job_id': job, 'kind': kind}
                        break
            result.append({k: record.get(k) for k in ('sha256', 'line', 'job_id', 'status', 'reason', 'links', 'decision_id')}
                          | {'usage': usage, 'usage_source': source, 'pending_work': pending_work,
                             'prerequisite_task': (record.get('contract') or {}).get('prerequisite_task'),
                             'packages': (record.get('contract') or {}).get('packages', []),
                             'triage': {k: v for k, v in (record.get('triage') or {}).items()
                                        if k in ('status', 'job_id', 'decision_id', 'diagnosis', 'round', 'repair_note', 'repair_requested')}
                             | {'repair': {k: v for k, v in ((record.get('triage') or {}).get('repair') or {}).items()
                                           if k in ('owner', 'status', 'job_id', 'reason', 'next_action', 'next_check', 'last_check')},
                                'runtime_preflight': {k: v for k, v in ((record.get('triage') or {}).get('runtime_preflight') or {}).items()
                                                      if k in ('status', 'job_id', 'attempt', 'retry_after')}}})
        return {'enabled': cfg['enabled'], 'baseline': cfg['baseline'], 'records': result}
    except (OSError, ValueError, TypeError, KeyError):
        return {'enabled': False, 'error': 'Execution ledger unreadable; execution stopped', 'records': []}


def pending(raw, number, seen, receipts):
    receipt = receipts.get(digest(raw))
    if receipt:
        return receipt['status'] not in {'done', 'linked'}
    return number > seen


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--queue', type=Path, default=settings.update_queue())
    parser.add_argument('command', choices=('enable', 'disable', 'status', 'recover-startup', 'reconcile', 'link-branch', 'recheck-blocker', 'internalize-blocker'))
    parser.add_argument('job_ids', nargs='*')
    parser.add_argument('--apply', action='store_true', help='apply the selected recovery operation (default: inspect)')
    parser.add_argument('--note', help='internal repair note for internalize-blocker')
    parser.add_argument('--repair-job', help='completed scoped runtime probe for recheck-blocker')
    parser.add_argument('--continue-after-check', action='store_true',
                        help='explicit operator authorization to continue a reviewed package attempt after fresh runtime checks')
    args = parser.parse_args()
    if args.continue_after_check and args.command != 'recheck-blocker':
        parser.error('--continue-after-check requires recheck-blocker')
    if args.repair_job and args.command != 'recheck-blocker':
        parser.error('--repair-job requires recheck-blocker')
    if args.note and args.command != 'internalize-blocker':
        parser.error('--note requires internalize-blocker')
    queue = args.queue.resolve()
    if args.command in ('recover-startup', 'recheck-blocker', 'internalize-blocker', 'link-branch'):
        try:
            if args.command == 'link-branch':
                from board_event_resolution import link_branch
                result = link_branch(queue, args.job_ids, sys.modules[__name__], args.apply)
            elif args.command == 'internalize-blocker':
                from board_event_triage import internalize
                result = internalize(queue, args.job_ids, sys.modules[__name__], args.apply, args.note)
            elif args.command == 'recheck-blocker':
                from board_event_triage import recheck
                result = recheck(queue, args.job_ids, sys.modules[__name__], args.apply, args.repair_job, args.continue_after_check)
            else:
                result = recover_startup(queue, args.job_ids, args.apply)
        except (OSError, ValueError, TypeError, KeyError) as error:
            parser.exit(2, f'Recovery refused: {error}\n')
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    if args.job_ids or args.apply:
        parser.error('IDs and --apply require a recovery operation')
    if args.command == 'reconcile':
        with locked(root(queue) / 'control.json', {}) as control:
            changed = reconcile(queue, records(queue), journal_json, save, now, settings.orders_file())
            control['updated'] = now()
        print(json.dumps({'resolved_lines': changed}))
        return
    if args.command != 'status':
        enable(queue, args.command == 'enable')
    print(json.dumps(projection(queue), ensure_ascii=False, indent=2))
