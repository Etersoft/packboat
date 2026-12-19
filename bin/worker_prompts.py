"""Prompts for package workers started from board events.

A worker gets a short working recipe: the goal, what the supervisor already
prepared, the steps with exact commands, when to ask the user and what counts
as done. Restrictions stay in the dispatcher header and the contract fields.
"""
import json
from pathlib import Path

import settings

BIN = Path(__file__).resolve().parent  # the board's scripts; {repo}/scripts/ are the packaging tools

KIND_TITLE = {
    'ftbfs-fix': 'исправление FTBFS',
    'build-order': 'сборка по заказу',
    'rework': 'переделка задачи',
    'decision': 'указание пользователя',
}

KIND_SCOPE = {
    'ftbfs-fix': 'Исправить сборку только этого пакета и отправить его в test-only задачу girar.',
    'build-order': 'Собрать или обновить только этот пакет по заказу и отправить в test-only задачу girar.',
    'rework': 'Сделать только запрошенную переделку этой задачи и переотправить пакет в ту же задачу girar.',
    'decision': 'Выполнить указание из ответа пользователя на доске для этого пакета.',
}

KIND_STEPS = {
    'ftbfs-fix': (
        '3. Работа. Причину ищи в логе сборки только grep-ом (±20 строк). Порядок: сначала '
        'новейшая версия апстрима (`rpmrb -n -U ВЕРСИЯ`), если она чинит сборку; иначе — патч '
        '(отдельным коммитом перед spec-коммитом) или правка spec. Release поднимается одной '
        'записью changelog (`add_changelog`). Ошибка компиляции или тестов — материал для '
        'исправления, а не завершение задания: разбери её, исправь и повтори проверку. '
        'Не возвращай failed только с предложением продолжить разбор в следующем запуске.\n'
    ),
    'build-order': (
        '3. Работа. Если пакет уже есть в Sisyphus — обновить до новейшей версии апстрима '
        '(`rpmrb -n -U ВЕРСИЯ`; без `-U` rpmrb сам отправит пакет, так нельзя). Если пакета нет — '
        'собрать новый по роли build ниже. Текст заказа уточняет, что именно нужно; '
        'если он противоречит правилам, задай вопрос (см. «Когда спрашивать»).\n'
    ),
    'rework': (
        '3. Работа. Сделай ровно то, что просит текст переделки, ничего сверх. Проверь задачу: '
        f'`python3 {BIN}/altrepo-query.py task ЗАДАЧА`. Если она ещё не DONE — релиз не выпущен: spec правь через `gamend` '
        '(тот же Release), исходники и патчи — отдельными коммитами перед spec-коммитом. '
        'Если задача уже DONE — новый Release и новая задача.\n'
    ),
}


def decision_step(event):
    return (
        f'3. Работа. На вопрос «{event.get("title", "")}» пользователь ответил своим текстом: '
        f'«{event.get("text", "")}». Сделай ровно то, что сказано в ответе; полный текст вопроса — '
        'в карточке ниже (decisions). Если для этого пакета уже есть задача girar и она не DONE — '
        'правка идёт в неё (`gamend`, `rpmbs -B -a ЗАДАЧА -F`), иначе — новый Release и `rpmbs -B -u`. '
        'Если ответ не требует изменения пакета, запиши его в history и заверши done.\n'
    )


def order_step(event, repo):
    """Step 2: is the request still needed. For a queue order the script already decided the version."""
    found = event.get('order_target')
    if found and found.get('target'):
        return (f"2. Целевая версия определена скриптом: {found['target']} (в Сизифе {found['current']}"
                + (f", источник {found['source']}" if found.get('source') else '') + '). '
                'Заказ не закрывай как устаревший: это решает только скрипт. Обнови до этой версии. '
                'Если её нет у апстрима или она негодна (отозвана, пред-релиз), — needs-input с доказательством '
                f'(ссылки, вывод команд). Проверь также другие задачи girar на пакет (`{BIN}/package-queue.py ПАКЕТ`: задачи всех пользователей по пакету; своя задача в другой ветке не мешает).\n')
    return ('2. Проверь, что запрос ещё актуален: нет ли уже новой версии/исправления в Sisyphus, '
            f'нет ли другой задачи girar на этот пакет (`{BIN}/package-queue.py ПАКЕТ`: задачи всех пользователей по пакету; своя задача в другой ветке не мешает). '
            'Устарел — заверши со статусом done и доказательством, ничего не собирая.\n')


def instruction(kind, event, repo):
    """The user's own words from the board come before the generic recipe."""
    text = (event.get('text') or '').strip()
    if not text or kind == 'decision':  # a decision answer has its own step
        return ''
    return (f'**Указание пользователя:** «{text}». Оно главнее цели и шагов ниже: если оно просит '
            'другое (например, удалить пакет, а не чинить), выполняй указание, а не рецепт. Удаление '
            f'из Сизифа — только после `{BIN}/package-rdeps.py ПАКЕТ`: есть зависимые — '
            'вопрос человеку; нет — задача `gita new`, `gita add ЗАДАЧА del ПАКЕТ`, '
            '`gita run ЗАДАЧА -m "причина"`.\n\n')


def package_prompt(kind, package, event, record, queue, repo, role):
    """Return (prompt, scope) for a package-build worker."""
    task = event.get('task')
    decision = (f'{BIN}/board-decision.py add --source-event {record["sha256"]} '
                f'--source-job {record["job_id"]} --package {package}'
                + (f' --task {task}' if task else '')
                + f' --title ... --text ... --option РЕКОМЕНДУЕМЫЙ --option ... {queue}')
    if kind == 'rework' and task:
        send = (f'переотправь в ту же задачу {task}, если она ещё не DONE. '
                'Выбери команду по результату package-source.py из шага 5. '
                f'Для gear используй `rpmbs -B -a {task} -F`. '
                f'Для src.rpm используй `rpmbs -B -a {task} -S`, проверь добавление SRPM '
                f'и состав задачи, затем запусти `gita run --test-only {task}`, если задача ещё не запущена. '
                'Новую задачу не создавай')
    else:
        send = '`rpmbs -B -u` (src.rpm-пакет — `rpmbs -B -u -S`)'
    if settings.get('PACKAGE_WORKER_SANDBOX') == 'danger-full-access':
        access = ('- Есть сеть, gear/gitery, hasher, docker и запись в каталог пакета и в репозиторий '
                  f'Packboat {repo}. Если команда упала из-за доступа, повтори её один раз; '
                  'если снова не вышло — это blocked с точной командой и текстом ошибки.\n')
    else:
        access = ('- Работа идёт в sandbox: сеть и запись вне каталога пакета могут быть закрыты. '
                  'Первая же такая ошибка — blocked с точной командой и текстом ошибки, без обходов.\n')
    prompt = (
        f'# Задание: {KIND_TITLE[kind]} — {package}\n\n'
        f'Запрос с доски Packboat (строка {record["line"]} журнала, отпечаток {record["sha256"]}):\n'
        + json.dumps(event, ensure_ascii=False) + '\n\n'
        f'Цель: {KIND_SCOPE[kind]} Ответ и все тексты для человека — по-русски.\n\n'
        + instruction(kind, event, repo)
        + (f'**Ответ пользователя о составе работы:** «{record["scope_answer"]}». Выбран пакет {package}; '
           'если ответ просит больше (например, оба пакета задачи), сделай это в той же задаче.\n\n'
           if record.get('scope_answer') else '') +
        '## Что уже готово\n'
        '- Текущий каталог — git-репозиторий пакета, подготовленный супервизором. '
        'Не клонируй заново и не создавай вложенный каталог.\n'
        + access +
        '- Карточка задачи (решения человека, комментарии, баги) — в конце промпта.\n'
        f'- Правила: прочитай один раз {repo}/docs/instructions/packaging.md и '
        f'{repo}/docs/instructions/minimum.md. Роль ниже уже в промпте — не перечитывай её. '
        'Из docs/ читай только нужный раздел (`grep -n "^## " ФАЙЛ`, затем этот кусок).\n\n'
        '## Шаги\n'
        '1. Проверь наличие пакета в Сизифе. Для существующего пакета выполни `git fetch gear`. Если `git merge-base --is-ancestor gear/sisyphus HEAD` успешен, пропусти `gpull -r gear` и продолжай работу. Иначе синхронизируйся через `gpull -r gear`. '
        '`gear` — канонический репозиторий Сизифа, `git.alt` — место отправки на сборку; '
        'git.alt не заменяет gear. У нового пакета gear ещё нет, требовать его нельзя. Для нового обновления запомни `BASE=$(git rev-parse HEAD)` до правок. '
        'При продолжении уже подготовленных коммитов используй прежнюю базу обновления из карточки/истории; '
        'если её нет — проверь `gear/sisyphus` или тег выпущенной версии как предка HEAD. '
        'Не подставляй текущий HEAD в BASE при возобновлении: это даёт пустой диапазон. '
        'Выбор подтверждённой базы — обычный шаг работы, нового разрешения не требует.\n'
        + order_step(event, repo)
        + (decision_step(event) if kind == 'decision' else KIND_STEPS[kind]) +
        f'4. Сборка: `{repo}/scripts/hasher-build.py --package {package} -- rpmbsh`. '
        'Логи — только grep. Три неудачных цикла подряд — остановись и задай вопрос.\n'
        '**Ожидание долгих команд** (rpmrb, сборка, docker-тест, rpmbs): каждый вызов команды заново '
        'отправляет весь контекст, поэтому не опрашивай `sleep 30; tail` — так одно обновление съедает '
        'миллионы токенов. Запусти команду в фоне '
        '(`setsid -f nohup bash -c \'КОМАНДА > LOG 2>&1; echo "rc=$?" >> LOG\'`) и жди одним вызовом '
        f'`{repo}/scripts/wait-job.py PID LOG` (блокирует до 9 минут; код 3 — ещё идёт, вызови снова; '
        'таймаут команды ставь не меньше 600 с). Короткую команду просто выполняй на переднем плане.\n'
        f'Текст для add_changelog формируй через `python3 {repo}/scripts/changelog-lint.py '
        '--format-entry SPEC -e "- текст"`: общий алгоритм взвешивает последние 15 записей '
        'по давности. Для форматирования дополнения уже созданной записи передавай `--current` '
        'только скрипту changelog-lint.py --format-entry, НЕ add_changelog (такого параметра у него нет). '
        'Добавь сформированные пункты в текущую новую неопубликованную запись; '
        'не создавай повторный заголовок EVR. После записи lint обязателен.\n'
        '5. Проверки перед отправкой. Хуков Claude Code здесь нет — запусти всё сам, '
        'каждая проверка должна пройти:\n'
        f'   - `{repo}/scripts/review-task.sh . $BASE`\n'
        f'   - `{repo}/scripts/changelog-lint.py {package}.spec` (или имя spec из «Runtime checkout facts»)\n'
        f'   - `{repo}/scripts/patch-audit.py .`\n'
        f'   - `{repo}/scripts/bugs-addressed.py {package}`\n'
        f'   - `{BIN}/package-source.py {package}` — gear или src.rpm\n'
        f'   - `{settings.stapel_dir()}/bin/package-docker-test.sh {package} last` и свой тест пакета '
        f'(`{settings.stapel_dir()}/bin/test-findings.py specific {package}`; нет теста — напиши его по роли)\n'
        f'6. Отправка: {send}. Отдельный `gpush` не нужен и запрещён: rpmbs сам отправляет тег или src.rpm. Никогда `gita commit` и `rpmbs -G`.\n'
        f'7. Карточка: `{BIN}/board-card.py ЗАДАЧА --package "{package} СТАРАЯ -> НОВАЯ" '
        '--dir . --level version|spec|rework --comment "что изменено, тесты, риски"`, '
        f'затем `{BIN}/queue-sync-tasks.py {queue}`.\n'
        f'8. Запиши в `{repo}/history/{package}.md`, что сделано, почему, номер задачи и тесты. Каждую запись начинай с даты и времени `YYYY-MM-DD HH:MM UTC` (текущее время получи командой `date -u`).\n\n'
        '## Когда спрашивать человека\n'
        'Если дальше нельзя без решения человека — не останавливайся с blocked, а задай вопрос:\n'
        f'`{decision}`\n'
        'Вопрос — абзацами: что случилось, что проверено, варианты; рекомендуемый вариант первым. '
        'Верни needs-input и ID вопроса в next_action. Ответ, который уже есть на карточке, '
        'применяй и не спрашивай снова. Типичные случаи:\n'
        '- пакет чужой по ACL (в том числе @nobody): продолжай работу и спроси только, '
        'оформлять ли как NMU (Release через точку); ответ примени до записи changelog;\n'
        '- нужна более старая версия зависимости, смена схемы исходников, удаление пакета, '
        'пересборка зависимых — это решения человека.\n\n'
        '## Итог\n'
        '- done — задача girar создана или обновлена, карточка заведена, история записана; '
        'или запрос устарел (с доказательством).\n'
        '- needs-input — вопрос заведён на доске (ID в next_action).\n'
        '- needs-input с `GPG_SIGNING:` — отправка упала только на подписи («not ready for batch signing»). '
        'Вопрос про `rpmbs -G` на доске НЕ заводи и `rpmbs -G` не запускай: next_action ровно '
        '`GPG_SIGNING: {"dir": "КАТАЛОГ_ПАКЕТА", "task": НОМЕР_ЗАДАЧИ_или_null, "command": "ТОЧНАЯ_КОМАНДА_rpmbs"}`. '
        'Доска сама ждёт, пока пользователь закеширует пароль, и продолжит эту сессию. '
        'Ошибка sandbox при доступе к gpg-agent сама по себе не значит, что пароль не закеширован.\n'
        '- blocked — только если препятствие не снимается ни тобой, ни ответом человека '
        '(например, нет сети после повтора). В summary — на каком шаге, точная команда и ошибка.\n'
        '- failed — сломалось что-то в самой автоматике (скрипт Packboat упал).\n'
        'В summary всегда: что сделано, на каком шаге остановился, номер задачи girar, если есть.\n'
    )
    if package in {'node', 'node24'}:
        prompt += ('\nДля Node: менять подчинённые библиотеки можно только свои (ACL и зависимость '
                   'подтверждены); без этого — вопрос на доске. Само обновление Node это не запрещает.\n')
    return prompt, KIND_SCOPE[kind]
