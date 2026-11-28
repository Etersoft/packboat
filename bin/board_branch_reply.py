"""Contract for a registered branch bug becoming ready; no new messaging authority."""
import json


def contract(queue, record, api):
    event = record['event']
    store = api.settings.state_dir() / 'manifests/branch-bugs.json'
    entries = api.journal_json(store.parent.resolve(), store, [])
    entry = next((e for e in entries if e.get('id') == event.get('id')), {})
    keys = ('bug', 'branch', 'package', 'task', 'version', 'text')
    if (entry.get('status') != 'waiting' or not entry.get('added') or not event.get('text')
            or any(entry.get(k) != event.get(k) for k in keys)):
        raise ValueError('Branch reply no longer matches the registered waiting request')
    instruction = (
        f'Complete ONLY this registered branch-bugs request. Read {api.BIN}/branch-bugs.py and '
        'the exact registration ID from its store, not the whole board. Verify the specified '
        'task is DONE in the specified branch (or the specified version is present). '
        'Read the current bug and its comments using lavtomate. If the exact reply already exists, '
        'do not post again. Otherwise post exactly the registered text, then resolve FIXED only '
        'if the bug still concerns this branch and the verified fix. If the outcome of a send is '
        'uncertain, do not repeat it. On verified completion run branch-bugs.py done ID --note EVIDENCE '
        'and board-record.py bug BUG --replied --closed FIXED with the appropriate queue. '
        'No package changes, builds, submissions, unrelated comments or scope expansion. '
        'If a human decision is necessary, use board-decision.py with the source event/job, '
        'then return needs-input with its ID. Record timestamped progress in history/PACKAGE.md. '
        'Return summaries in Russian.'
    )
    return dict(id=record['job_id'], description=f'{entry["package"]}: ответ в баг #{entry["bug"]} ({entry["branch"]})',
                cwd=str(api.REPO), role_file=str(api.REPO / '.claude/agents/branch-bug-reply.md'),
                prompt=instruction + '\nQueue: ' + str(queue) + '\nSource event: ' + record['sha256']
                       + '\nSource job: ' + record['job_id'] + '\nRegistration: ' + json.dumps(entry, ensure_ascii=False),
                model='gpt-6-luna', reasoning_effort='medium', sandbox='workspace-write',
                allowed_scope=[instruction], authorized_actions=['bug-reply'], input_artifacts=[],
                expected_outcome='Verified branch bug reply/resolution recorded, or a linked operator question.',
                packages=[entry['package']])
