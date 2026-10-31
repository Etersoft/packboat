"""Queue an existing security backport request behind its Sisyphus task."""
import json
import re
from pathlib import Path


PAIRS = {'p11': 'c11f1', 'p10': 'c10f2'}
LEGACY_PLAN = 'Перенести в p11 и c11f1'  # the fixed option of older questions, whatever branches they listed


def branches(missing):
    """Target branches of MISSING with their certified pairs (p11 -> c11f1, p10 -> c10f2), in order."""
    result = []
    for m in missing:
        for branch in (m.get('branch'), PAIRS.get(m.get('branch'))):
            if branch and branch not in result:
                result.append(branch)
    return result


def plan_option(missing):
    """The answer that approves the transfer: it names the branches the question is about."""
    return 'Перенести в ' + ' и '.join(branches(missing))


def latest_changelog(card):
    """The newest %changelog entry of the card's specs: CVEs are listed there (- fixes:), not always in the
    card comment (libcurl4-openssl #438946 was refused as «lacks security evidence»)."""
    text = ''
    for directory in card.get('dirs') or []:
        for spec in sorted(Path(directory).glob('*.spec'))[:1]:
            try:
                log = spec.read_text(errors='replace').split('\n%changelog\n', 1)[1]
            except (OSError, IndexError):
                continue
            entry = log.split('\n\n', 1)[0]
            text += '\n' + entry
    return text


def contract(queue, record, api):
    event = record['event']
    task = event.get('task')
    missing = event.get('missing')
    cards = api.journal_json(queue, queue / 'review-board.json', {}).get('tasks', [])
    card = next((c for c in cards if c.get('task') == task), {})
    packages = card.get('history') or [p.split()[0] for p in card.get('packages', [])]
    if type(task) is not int or task <= 0 or not packages or not isinstance(missing, list) or not missing:
        raise ValueError('Branch request lacks an exact task card and targets')
    if any(not isinstance(m, dict) or m.get('package') not in packages
           or m.get('branch') not in ('p11', 'c11f1', 'p10', 'c10f2', 'c9f2') for m in missing):
        raise ValueError('Branch targets do not match the source task')
    security = event.get('kind') == 'security-branches'
    if security:
        if not re.search(r'CVE-\d{4}-\d+|GHSA-[\w-]+', card.get('comment', '') + latest_changelog(card)):
            raise ValueError('Security request lacks security evidence')
    else:
        decisions = api.journal_json(queue, queue / 'review-board.json', {}).get('decisions', [])
        choice = next((d for d in decisions if d.get('id') == 'branch-plan-' + record['sha256'][:24]
                       and d.get('source_event') == record['sha256']), {})
        if choice.get('answer') not in (plan_option(missing), LEGACY_PLAN) or choice.get('answer_text'):
            raise ValueError('Ordinary branch transfer requires the exact operator scope choice')
    targets = {(m['package'], m['branch']) for m in missing}
    for package, branch in list(targets):
        if branch in PAIRS:
            targets.add((package, PAIRS[branch]))
    instruction = (
        f'Продолжи только перенос исправления из задачи Sisyphus #{task} в указанные ветки. '
        'Сначала заново проверь TESTED/DONE исходной задачи и её состав через altrepo-query.py. '
        'Проверь версии и уже существующие задачи целевых веток; выполненное не отправляй повторно. '
        'Для отсутствующих переносов используй только branch-watch.py check, send --dry-run, '
        'затем send с короткой причиной security fixes или bug fix по содержанию исправления. Все задачи test-only, без --commit. '
        'Не меняй пакеты, не собирай новый Sisyphus, не отправляй сообщения. '
        'Сохрани карточки задач и ход в истории пакетов. При необходимости изменить набор пакетов '
        'или выбрать иной бэкпорт задай конкретный вопрос через board-decision.py с source-event/source-job. '
        'Не возвращайся с планом вместо разрешённой работы.\n'
    )
    return dict(id=record['job_id'], description=f'Перенос #{task} в ветки после TESTED Sisyphus',
                cwd=str(api.REPO), role_file=str(api.REPO / '.claude/agents/security-branches.md'),
                prompt=instruction + json.dumps({'targets': sorted(targets), 'source_event': record['sha256'],
                    'source_job': record['job_id'], 'queue': str(queue)}, ensure_ascii=False),
                model='gpt-6-luna', reasoning_effort='medium', sandbox='workspace-write',
                allowed_scope=[instruction], authorized_actions=['branch-send'], prerequisite_task=task,
                input_artifacts=[], packages=sorted({p for p, b in targets}),
                expected_outcome='Existing security backports verified or submitted test-only; local records updated.')
