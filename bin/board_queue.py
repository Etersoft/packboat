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
        import board_ledger
        with ownership(directory) as state, board_ledger.snapshot(directory) as view:
            if board_ledger.running(view):
                raise ValueError('Finish or reconcile active workers before handing over the queue')
            if owner not in ('dispatcher', 'agent'):
                raise ValueError('Invalid queue owner')
            state['owner'] = owner


def execution_contract(job):
    """Translate the public enqueue command into the same dispatcher contract."""
    from pathlib import Path
    import settings
    root = settings.agents_dir()  # the instructions and the working directory of the workers
    kind = job.get('type') or job.get('kind') or 'general-purpose'
    roles = {'build': 'build', 'update': 'update', 'review': 'review', 'research': 'queue-worker',
             'general-purpose': 'queue-worker', 'upstream': 'queue-worker'}
    if kind not in roles:
        raise ValueError(f'Job {job["id"]}: unsupported type {kind}; supply an explicit dispatcher contract')
    build = kind in ('build', 'update')
    packages = job.get('packages', [])
    if build and len(packages) != 1:
        # an update of a package group (package_groups.py) may cover the other members of the first
        # package's group: the group rules want them in one girar task (matrix-synapse + MAS, order #233)
        import package_groups
        if not (kind == 'update' and packages
                and set(packages[1:]) <= package_groups.partners(packages[0], required=False)):
            raise ValueError('Package jobs require exactly one package (or members of one package group for update)')
    cwd = settings.path('PACKAGE_ROOT') if build else root
    spec = dict(id=job['id'], description=job['description'], cwd=str(cwd),
                role_file=str(root / '.claude/agents' / (roles[kind] + '.md')),
                prompt=job['prompt'], model=job.get('model') or {'build': 'gpt-6.1-sol', 'update': 'gpt-6-astra'}.get(kind, 'gpt-6-luna'),
                # low finished 22% of package jobs, medium 82% (2026-10-31); a new package needs the stronger model;
                # gpt-6-luna medium finished 2 of 39 update jobs on 2026-12-18, gpt-6.1-sol high 4 of 4;
                # gpt-6-astra high: 3 of 3 runs of one update, fastest (docs/experiments in alt-packaging-agents)
                reasoning_effort='high' if kind in ('build', 'update') else 'medium',
                sandbox='workspace-write' if build or kind in ('general-purpose', 'upstream') else 'read-only',
                allowed_scope=[job['prompt']], input_artifacts=[], packages=packages,
                expected_outcome='Complete the queued request, report checks and artifacts; record any operator question on the board.')
    if build:
        spec['authorized_actions'] = ['package-build']
    elif kind == 'upstream':
        # a patch or bug report for upstream (PR, issue, mail draft): no package build
        spec['authorized_actions'] = ['upstream-pr']
    if kind == 'build':
        spec['package_setup'] = 'discover'
    return spec
