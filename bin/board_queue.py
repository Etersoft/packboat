"""One queue, with an explicit exclusive choice of consumer."""
import fcntl
import json
from contextlib import contextmanager

from jsonstore import locked


def ready(job):
    """Dependency waits remain queued without occupying an execution slot."""
    task = (job.get('contract') or {}).get('prerequisite_task')
    if not task:
        return True
    from girar_tasks import task_info
    try:
        info = task_info(task)
        return info.get('repo', info.get('branch')) == 'sisyphus' and info.get('state') in ('TESTED', 'DONE')
    except (OSError, ValueError, KeyError):
        return False


def reconcile_decision_waits(queue, saved, api):
    """Suspend dependent queued work while its source task has an open question."""
    if not any((r.get('contract') or {}).get('prerequisite_task') for r in saved.values()):
        return
    decisions = api.journal_json(queue, queue / 'review-board.json', {}).get('decisions', [])
    with locked(queue / 'agent-queue.json', []) as jobs:
        for record in saved.values():
            task = (record.get('contract') or {}).get('prerequisite_task')
            if not task:
                continue
            question = next((d for d in decisions if d.get('task') == task and not d.get('answer')), None)
            waiting = record.get('decision_wait_job')
            if question and record['status'] in ('intent', 'queued'):
                row = next((j for j in jobs if j['id'] == record['job_id']), None)
                # A queued launch without a row may already be claimed. Leave it to its supervisor.
                if record['status'] == 'queued' and row is None:
                    continue
                if row:
                    jobs.remove(row)
                record['decision_wait_job'] = row or {'id': record['job_id']}
                record.setdefault('diagnostic_history', []).append(record.get('triage') or {})
                record.update(status='blocked', reason='Waiting for the source task operator decision',
                    triage={'status': 'question', 'decision_id': question['id'], 'dependency': True, 'round': 0})
                api.save(queue, record)
            elif waiting and not question:
                record.pop('decision_wait_job')
                record.pop('triage', None)
                record.update(status='intent', reason='Source question answered; waiting for prerequisite task')
                api.save(queue, record)


@contextmanager
def ownership(directory, expected=None):
    with locked(directory / 'queue-owner.json', {'owner': 'dispatcher'}) as state:
        path = directory / 'queue-owner.json'
        if path.exists():
            saved = json.loads(path.read_text())
            if not isinstance(saved, dict):
                raise ValueError('Invalid queue owner state')
        owner = state.get('owner')
        if owner not in ('dispatcher', 'agent'):
            raise ValueError('Invalid queue owner')
        if expected and owner != expected:
            raise ValueError(f'Queue is managed by {owner}; explicit handover required')
        yield state


def transfer(directory, owner):
    # Same lock as the daemon, not a PID/heartbeat guess; closes the start race.
    path = directory / 'evidence/dispatcher-service'
    path.mkdir(parents=True, exist_ok=True)
    with (path / 'service.lock').open('a') as service:
        try:
            fcntl.flock(service, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError('Stop the dispatcher before handing over the queue') from error
        with ownership(directory) as state, locked(directory / 'agents.json', []) as active:
            agents_path = directory / 'agents.json'
            if agents_path.exists():
                saved = json.loads(agents_path.read_text())
                if not isinstance(saved, list) or any(not isinstance(row, dict) for row in saved):
                    raise ValueError('Invalid active worker state')
            if any(not row.get('done') for row in active):
                raise ValueError('Finish or reconcile active workers before handing over the queue')
            if owner not in ('dispatcher', 'agent'):
                raise ValueError('Invalid queue owner')
            state['owner'] = owner


def execution_contract(job):
    """Translate the public enqueue command into the same dispatcher contract."""
    from pathlib import Path
    import settings
    root = Path(__file__).resolve().parent.parent
    kind = job.get('type') or job.get('kind') or 'general-purpose'
    roles = {'build': 'build', 'update': 'update', 'review': 'review', 'research': 'queue-worker',
             'general-purpose': 'queue-worker'}
    if kind not in roles:
        raise ValueError(f'Job {job["id"]}: unsupported type {kind}; supply an explicit dispatcher contract')
    build = kind in ('build', 'update')
    packages = job.get('packages', [])
    if build and len(packages) != 1:
        raise ValueError('Package jobs require exactly one package')
    cwd = settings.path('PACKAGE_ROOT') if build else root
    spec = dict(id=job['id'], description=job['description'], cwd=str(cwd),
                role_file=str(root / '.claude/agents' / (roles[kind] + '.md')),
                prompt=job['prompt'], model=job.get('model') or 'gpt-6-luna', reasoning_effort='low',
                sandbox='workspace-write' if build or kind == 'general-purpose' else 'read-only',
                allowed_scope=[job['prompt']], input_artifacts=[], packages=packages,
                expected_outcome='Complete the queued request, report checks and artifacts; record any operator question on the board.')
    if build:
        spec['authorized_actions'] = ['package-build']
    if kind == 'build':
        spec['package_setup'] = 'discover'
    return spec
