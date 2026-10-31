"""Execute an explicit PR request only while its exact card entry still matches."""
import json
import re


def contract(queue, record, api):
    event = record['event']
    index = event.get('index')
    cards = api.journal_json(queue, queue / 'review-board.json', {}).get('tasks', [])
    card = next((c for c in cards if c.get('task') == event.get('task')), {})
    fixes = card.get('upstream') or []
    if (not event.get('user') or type(index) is not int or not 0 <= index < len(fixes)):
        raise ValueError('Missing explicit upstream request or exact card entry')
    fix = fixes[index]
    if (fix.get('status') != 'pr-requested' or fix.get('pr') or event.get('pr')
            or any(fix.get(k) != event.get(k) for k in ('title', 'project', 'bugs'))):
        raise ValueError('Upstream request changed or already has a PR; reconcile before execution')
    package = fix.get('package')
    if not isinstance(package, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9+_.-]*', package):
        raise ValueError('Missing unambiguous upstream package scope')
    instruction = (
        'Execute ONLY the explicit upstream PR request for this exact task/index and patch. '
        'Read docs/upstream-pr-task.md and docs/rules.md section Перед любым PR в апстрим, '
        'plus the packaging instruction router before touching package code. '
        'Recheck the exact card entry and current upstream issues/PRs before publication; '
        'reuse existing work, never duplicate a PR after an uncertain outcome. '
        'Identify the real upstream from package sources; project may be a package index or ALT gear URL. '
        'Follow upstream CONTRIBUTING, format and test the patch, and publish only the requested change '
        'through the accepted forge using lavtomate and normal approvals. Use gpush for Git publication. '
        'Mail is draft-only. No unrelated messages, package release, girar submission or commit. '
        'Record the resulting URL and status through board-record.py upstream for this exact task/index '
        'and timestamped history/PACKAGE.md. If no PR is needed, record concrete upstream evidence. '
        'Routine technical obstacles belong to the agent, not a user confirmation. '
        'Only a concrete missing user decision warrants a causally linked board-decision.py question '
        'with --source-event and --source-job below. Return evidence and remaining work in Russian.'
    )
    return dict(id=record['job_id'], description=f'{package}: отправить запрошенный патч в апстрим',
                cwd=str(api.REPO), role_file=str(api.REPO / '.claude/agents/queue-worker.md'),
                prompt=instruction + '\nQueue: ' + str(queue) + '\nSource event: ' + record['sha256']
                       + '\nSource job: ' + record['job_id'] + '\nRequest: '
                       + json.dumps(event, ensure_ascii=False) + '\nPatch: ' + json.dumps(fix, ensure_ascii=False),
                model='gpt-6-luna', reasoning_effort='medium', sandbox='workspace-write',
                allowed_scope=[instruction], authorized_actions=['upstream-pr'], input_artifacts=[],
                expected_outcome='Requested upstream change published or reconciled with concrete evidence.',
                packages=[package])
