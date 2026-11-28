"""Bounded card evidence and pre-model checks for package workers."""
import json
import re
import subprocess
import sys
from pathlib import Path

POLICY = '''Package worker information boundary:
DO NOT read, search, summarize or reconstruct agent journals or previous CLI runs.
This includes evidence/cli-jobs, evidence/cli-inputs, events.jsonl, supervisor logs,
agent-log HTTP endpoints and previous agents' prompts/transcripts, even to debug a blocker.
Do not read review-board.json or its archive directly.
To retrieve a full exact request or answer use python3 {board_context} --event SHA or --decision ID, never grep the board JSON. Invoke this Python script through python3; execute permission is not required.
Work from the task card snapshot below: request, comments, operator decisions and
linked package artifacts. Missing facts must be obtained from the package itself or
reported on the card, never recovered from agent journals. Build/test logs are allowed.
Use {search_tool} for bounded searches in package artifacts; never search
the whole evidence tree with rg/grep or pipe JSON lines into head. Read mandatory
instructions once; the role snapshot already supplied need not be reread.
For resumed prepared commits, recover the original update BASE from card/history or verify the released tag/gear branch is an ancestor. BASE must precede all prepared changes, never reset it to current HEAD.
Capture BASE/HEAD with git rev-parse; reuse those exact values, never retype hashes.
Do not retry a green build/check without changes or new evidence.
An operator resume requires a fresh check of the reported environment failure.
Past failures in history are hypotheses: they do not establish a current blocker.
Run the relevant check or required unfinished build; if it passes, continue.
Report SYSTEM_BLOCKER only with the failing command and actual error from this attempt.
'''.format(search_tool=Path(__file__).with_name('worker-evidence.py').resolve(),
           board_context=Path(__file__).with_name('board-context.py').resolve())


CARD_COMMENT = 2000
# lav 2026-11-26: 32 KiB left the worker too little of the card history; prompts are cached anyway
CONTEXT_LIMIT = 128 * 1024


def read_json(path, default):
    try:
        with path.open('rb') as stream:
            raw = stream.read(8 * 1024 * 1024 + 1)
    except FileNotFoundError:
        return default
    if len(raw) > 8 * 1024 * 1024:
        raise ValueError(f'Card evidence exceeds read limit: {path}')
    return json.loads(raw)


def snapshot(queue, packages):
    from board_store import read
    board = read(queue / 'review-board.json')
    result = {'cards': [], 'decisions': [], 'bugs': {}, 'requests': {}}
    for card in board.get('tasks', []):
        names = set(card.get('history') or [])
        names.update(p.split()[0] for p in card.get('packages', []) if isinstance(p, str) and p)
        if names.intersection(packages):
            result['cards'].append({k: card[k] for k in (
                'task', 'branch', 'status', 'packages', 'rework', 'answers', 'comment', 'comments', 'note', 'text', 'dirs'
            ) if k in card})
    for decision in board.get('decisions', []):
        if set(decision.get('packages') or []).intersection(packages):
            result['decisions'].append({k: decision[k] for k in (
                'id', 'title', 'text', 'answer', 'answer_text', 'source_event', 'source_job'
            ) if k in decision})
    requests = read_json(queue / 'evidence/ftbfs-fix.json', {})
    for package in packages:
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9+_.-]*', package):
            raise ValueError('Invalid package name for card evidence')
        bugs = read_json(queue / 'evidence/bugs' / f'{package}.json', {})
        result['bugs'][package] = {k: bugs[k] for k in ('checked_at', 'bugs') if k in bugs}
        if package in requests:
            result['requests'][package] = requests[package]
    if len(json.dumps(result, ensure_ascii=False).encode()) > CONTEXT_LIMIT:
        # long card comments (security summaries of every branch copy) are context, not decisions:
        # shorten them before giving up (roundcube: 4 cards of 10-13 KiB lost its rework job)
        for card in result['cards']:
            if len(card.get('comment') or '') > CARD_COMMENT:
                card['comment'] = card['comment'][:CARD_COMMENT] + ' … (сокращено; полностью — карточка в review-board.json)'
    if len(json.dumps(result, ensure_ascii=False).encode()) > CONTEXT_LIMIT:
        # the open bugs of a big package are context too (apt: 129 bugs, 35 KiB): number, status, title;
        # the rest is in evidence/bugs/PKG.md and Bugzilla
        for entry in result['bugs'].values():
            entry['bugs'] = [{k: bug[k] for k in ('id', 'status', 'summary') if k in bug}
                             for bug in entry.get('bugs') or [] if isinstance(bug, dict)]
    if len(json.dumps(result, ensure_ascii=False).encode()) > CONTEXT_LIMIT:
        raise ValueError(f'Selected package card evidence exceeds {CONTEXT_LIMIT // 1024} KiB; narrow the task, do not truncate decisions')
    return result


def removal_conflicts(context):
    conflicts = []
    for package, data in context['bugs'].items():
        for bug in data.get('bugs', []):
            if bug.get('status') in {'RESOLVED', 'VERIFIED', 'CLOSED'} or bug.get('resolution'):
                continue
            title = bug.get('summary', '')
            name = re.escape(package)
            if re.search(r'(?i)\b(?:удалить|удаление|remove|removal of)\s+(?:пакет[а]?\s+|package\s+)?'
                         + name + r'(?![A-Za-z0-9+_.-])', title):
                conflicts.append((package, bug.get('id'), title))
    return conflicts


def prepare(queue, spec):
    """Never interpret a removal bug as authorization to delete a package."""
    context = snapshot(queue, spec.get('packages', []))
    conflicts = removal_conflicts(context) if 'package-build' in spec.get('authorized_actions', []) else []
    if not conflicts:
        return context, None
    # Stable across retries; an answer cannot accidentally disappear on relaunch.
    import hashlib
    ident = 'package-scope-' + hashlib.sha256(json.dumps(conflicts).encode()).hexdigest()[:20]
    question = next((d for d in context['decisions'] if d['id'] == ident), {})
    proceed = 'Продолжить сборочную работу несмотря на багу об удалении'
    if question.get('answer') == proceed and not question.get('answer_text'):
        return context, None
    if question.get('answer'):  # «Пересмотреть…» or a free answer: the worker goes on, with the removal bug as context
        context['removal_scope'] = {'bugs': [f'{pkg}: #{bug} — {title}' for pkg, bug, title in conflicts],
                                    'answer': question['answer'], 'answer_text': question.get('answer_text', '')}
        return context, None
    details = '\n'.join(f'{pkg}: #{bug} — {title}' for pkg, bug, title in conflicts)
    command = [sys.executable, str(Path(__file__).with_name('board-decision.py')), 'add',
               '--id', ident, '--if-absent', '--title', 'Проверить цель работы: есть бага об удалении',
               '--text', details + '\n\nСборочный исполнитель не запущен. Нужно сверить текущую цель '
               'с багой; удаление автоматически не разрешается.',
               '--option', 'Пересмотреть задание с учётом удаления пакета', '--option', proceed,
               '--source-job', spec['id']]
    source = re.search(r'--source-event ([0-9a-f]{64})\b', spec.get('prompt', ''))
    if source:
        command += ['--source-event', source[1]]
    for package in spec['packages']:
        command += ['--package', package]
    subprocess.run(command + [str(queue)], check=True, capture_output=True, timeout=30)
    return context, dict(status='needs-input', summary=details,
                        artifacts=[], checks=['Known removal bugs checked before model launch'],
                        next_action=f'Reconcile the package task through board decision {ident}; do not retry unchanged.')
