# Настройки Packboat

Общий шаблон с умолчаниями (в git). Личные значения — в `config.local.md` рядом
(не в git, образец — `config.local.md.example`; другой файл — переменная `PACKBOAT_CONFIG`):
ключ из `config.local.md` заменяет такой же ключ отсюда. Оба файла читает `bin/settings.py`
(`bin/settings.py --dump` — итоговые значения).
Синтаксис: `КЛЮЧ: значение`; список — `КЛЮЧ:` и строки `- элемент` сразу под ним;
`~` и `$ПЕРЕМЕННЫЕ` раскрываются; пустое значение — умолчание. Относительный путь — от
каталога файла, где задан ключ.

Здесь — всё, что нужно сервису (доска, диспетчер, очередь) и общее с агентами сборки:
alt-packaging-agents читает этот же `bin/settings.py` и добавляет свои файлы
(порядок: этот `config.md` < `config.md` агентов < `config.local.md` агентов < этот `config.local.md`;
ключ из `config.local.md` Packboat одинаков для сервиса и для агентов).

## Сопровождающий

Подпись в changelog и ник (логин на git.altlinux.org): по умолчанию `%packager`
из `~/.rpmmacros`; ник — часть e-mail до `@`.

MAINTAINER:

GITERY_USER:
GIRAR_HOST: gyle
GITERY_HOST: gitery

`GITERY_USER` — логин на gitery (по умолчанию ник), `GIRAR_HOST`/`GITERY_HOST` —
ssh-алиасы girar и gitery из `~/.ssh/config` (см. `docs/prerequisites.md`).

GPG_SIGN_KEY:
GPG_SIGN_CHECK: yes

Ключ подписи (`gpg2 -u`), которым `rpmbs -B` подписывает теги; пусто — MAINTAINER. Диспетчер раз в
минуту проверяет, закеширован ли его пароль в gpg-agent (`bin/gpg_cache.py`, `evidence/gpg-cache.json`):
работы, чья отправка упала на подписи, ждут кеша и продолжаются сами; `GPG_SIGN_CHECK: no` выключает
проверку (тогда продолжить — `board-event-execution.py retry`).

GITHUB_USER:

Логин на GitHub, от которого отправляются PR в апстрим (страница «PR» доски
и сверка карточек с PR); пусто — эти функции выключены.

GITLAB_ACCOUNTS:

Учётные записи на GitLab-инстансах (`HOST:USER` через пробел, например
`gitlab.gnome.org:vitlav gitlab.com:itlav`; логин на инстансе — `gitlab_get_user` lavtomate): их MR и issues тоже
показываются на странице «PR» доски; пусто — только GitHub.

## Состояние (очереди, истории, события доски)

STATE_DIR: ~/.local/share/alt-packaging-agents

Изменяемые данные: `STATE_DIR/manifests/updates-*` (очереди, `review-board.json`,
`review-events.jsonl`, evidence), `STATE_DIR/manifests/mentees.json`,
`STATE_DIR/manifests/package-groups.json` (группы пакетов, собираемых вместе:
`docs/package-groups.md`; другой файл — ключ PACKAGE_GROUPS),
`STATE_DIR/history/ПАКЕТ.md`. Относительный путь — от корня репозитория.
Создать каталог и первую очередь: `$PACKAGING_AGENTS_DIR/scripts/doctor.py --init`.

## Агенты сборки (alt-packaging-agents)

PACKAGING_AGENTS_DIR: ../alt-packaging-agents

Репозиторий агентов сборки: диспетчер даёт исполнителям путь к их инструкциям
(`.claude/agents/*.md`, `docs/instructions/`) и запускает их там; сам Packboat код оттуда
не запускает и не импортирует. Роли собственных исполнителей доски (разбор блокировки, маршрутизация,
внутренний ремонт, внешние действия) лежат в Packboat: `roles/`. Переменная окружения `PACKAGING_AGENTS_DIR` важнее настройки.

## Тесты пакетов (packboat-stapel)

STAPEL_DIR: ../packboat-stapel

Репозиторий packboat-stapel: docker-тесты пакетов, описания тестов, скриншоты, стенды. Packboat
только сообщает путь исполнителям (окружение `STAPEL_DIR`, промпты) и читает данные stapel в
`STATE_DIR` (`bin/stapel_data.py`); код stapel не запускает. Переменная окружения `STAPEL_DIR`
важнее настройки. Стенды: `STAND_IDLE_HOURS` (по умолчанию 2), `PROXMOX_UI`.

## Каталоги пакетов

PACKAGE_ROOT: ~/Projects/git-alt

Новые каталоги пакетов (новый пакет, `rpmgp -g`, клон для обновления) создавать
только в `PACKAGE_ROOT/КАТЕГОРИЯ/ПАКЕТ`, где КАТЕГОРИЯ — существующий подкаталог
по технологии/теме (`python`, `perl`, `php`, `node`, `go`, `rust`, `java`,
`dotnet`, `libs`, `games`, `telegram`...). Если пакет уже есть — работать в найденном
`dirs_search.sh` каталоге. Никогда не создавать каталоги пакетов в репозитории
агентов (`alt-packaging-agents`) и в `~/tmp`.

Каталог категории для новых checkout `$PACKAGING_AGENTS_DIR/scripts/update-job-stream.py` по экосистеме
задания (если `dirs_search.sh` не нашёл существующий checkout):

PACKAGE_CATEGORY_DIRS:
- python: python
- perl: perl
- php: pear
- node: node
- dotnet: dotnet
- native: main
- default: main

## Репозиторий спеков Sisyphus (для поиска примеров)

SPECS_DIR: ~/Projects/specs

Все спеки Sisyphus: git-клон https://github.com/altlinux/specs (обновляется
ежедневно; первый раз — `git clone https://github.com/altlinux/specs SPECS_DIR`).
Перед поиском — `git -C $SPECS_DIR pull -q --ff-only`. Не клонировать заново.

## Hasher

HASHER_DIR:

Пусто — `$TMPDIR/hasher-sisyphus-64` (`/tmp/.private/ПОЛЬЗОВАТЕЛЬ/hasher-sisyphus-64`).

## Диспетчер и исполнители
AGENT_CONCURRENCY: 4

Автоматические записи доски в girar без нажатия (gita deps задач веток по цепочке Сизиф → ветка, удаление
тестовых пересборок и задач группового коммита — `bin/board_external_actions.py`) выполняет сам диспетчер,
без модели: место `AGENT_CONCURRENCY` они не занимают и сборок не ждут; одновременно их не больше:

EXTERNAL_ACTION_CONCURRENCY: 1

Хранилище единого журнала заданий (`bin/board_ledger_store.py`): `json` — файл
`jobs.json` в каталоге очереди, `sqlite` — `jobs.sqlite` (без WAL, он не работает на NFS).
Перенос между ними — `bin/board-ledger.py export | import --store`.

LEDGER_STORE: json
INTERNAL_REPAIR_EXECUTOR: coordinator
COORDINATOR_FALLBACK_MINUTES: 5

В режиме agent после указанного числа минут без сигнала основной сессии и
без движения задания в repair диспетчер назначает один резервный разбор
пакетного задания. Ноль отключает резервный разбор.

События доски, которые исполнитель не берёт, а отдаёт основной сессии (состояние `session`):
запись в Bugzilla и на форджи идёт через lavtomate, а исполнители codex не вызывают MCP с
подтверждением (политика never). Пустое значение — все события с обработчиком берёт исполнитель.

SESSION_EVENT_KINDS: bug-reply branch-bug-due upstream-pr

# Explicit additional write roots for workspace-write CLI workers; empty by default.
WORKER_WRITABLE_DIRS:

`INTERNAL_REPAIR_EXECUTOR: agent` автоматически назначает внутренний разбор
через существующую очередь, с её ограничением числа исполнителей. Уже поставленная
работа по тому же пакету не дублируется. Завершение разбора требует новой проверки
перед продолжением исходного действия; повтор без доказательств запрещён.

Выбранный режим `INTERNAL_REPAIR_EXECUTOR: coordinator` не создаёт ремонтных агентов: внутренняя
ошибка автоматики получает владельца `coordinator` и ждёт разбора основным
агентом, без автоматического вопроса оператору. Основной агент исправляет
код, маршрут или условия запуска; только неразрешимый им вопрос выносит на доску,
откладывает это задание и берёт следующее. Попытка,
которая доказуемо ничего не изменила (только чтение, заметки в `history/` и
каталоге очереди, чистый checkout без новых коммитов), один раз повторяется
автоматически и без вопроса. Скриптовые проверки доступа продолжаются; уже
запущенные задания завершаются и учитываются как обычно.

PACKAGE_WORKER_APPROVAL_ROUTING: inherit
PACKAGE_WORKER_SANDBOX: workspace-write

Политика запросов разрешения только для `workspace-write` заданий с явным
`package-build`: `inherit` сохраняет обычный режим CLI; `automatic-review`
включает автоматическое рассмотрение запросов с сохранением workspace-write.
Менять на `automatic-review` можно только с разрешения пользователя.
`PACKAGE_WORKER_SANDBOX: danger-full-access` отключает файловую и сетевую
изоляцию только этих пакетных заданий и требует явного разрешения пользователя;
при этом `PACKAGE_WORKER_APPROVAL_ROUTING` должен быть `inherit`.

RDEPS_TASK_MAX: 100

Больше этого числа зависимых `bin/rdeps-task.py create` (кнопка «Пересобрать
зависимых» на карточке) задачу не создаёт без `--force`: решение пользователя.

Сколько фоновых агентов (сборка, обновление, заказы, «Решить», FTBFS) работает
одновременно: `bin/board-agents.py start` не регистрирует агента сверх
лимита (код 4) — основная сессия оставляет заказ/событие в очереди («принят»)
и запускает его, когда освободится место (`board-agents.py slots`). Агенты
ревью и короткие исследования без сборки — с `--kind review`/`--kind research`,
они в лимит не входят.

AGENT_MAX_LOAD:

AGENT_MIN_MEM_GB: 4

Нагрузка машины (`bin/hostload.py`): при load average за минуту выше
AGENT_MAX_LOAD (пусто — 3/4 числа процессоров) или MemAvailable меньше
AGENT_MIN_MEM_GB `board-agents.py next`/`slots`/`start` не выдают новых агентов
со сборкой (ревью и исследования идут), а `$PACKAGING_AGENTS_DIR/scripts/hasher-build.py` ждёт перед
новой сборкой. За один `next` выдаётся не больше одного агента со сборкой: его
сборка поднимает нагрузку раньше, чем решается про следующего.

## Свободное место
TMP_MIN_FREE_GB: 20

Минимум свободного места в $TMPDIR (там hasher, rpmbuild, $TMPDIR/claude) для
`update-job-stream.py --run`/`--resume`; меньше — цикл не стартует. Кто занял
место: `$PACKAGING_AGENTS_DIR/scripts/tmp-usage.py` (по категориям, владельцам, busy/stale; ничего не
удаляет, `--list-stale` для xargs -0 rm -r).

## Каталоги вне PACKAGE_ROOT
PACKAGE_EXTRA_ROOTS:

Каталоги, где пакеты лежат прямо как `КАТАЛОГ/ИМЯ` и которые важнее `PACKAGE_ROOT`
(например, вся wine-семья ведётся в `~/Projects/WINE`): список `- /путь`. Если там
есть git-checkout пакета — работать в нём (`settings.package_dir`), а не в копии в
`PACKAGE_ROOT`.

## Очередь обновлений
UPDATE_QUEUE:

Пусто — самая новая `STATE_DIR/manifests/updates-*`; относительный путь — от STATE_DIR.

UPDATE_ALSO_FOR:

Сопровождающие (ники через пробел), чьи пакеты вы тоже обновляете: их watcher
(`site/watch_by_maintainer`) добавляется в ту же очередь, строка помечается
`update_for: НИК` («за НИК»; при пересечении с вашими пакетами побеждают ваши).
Такие пакеты обновляются как свои: обычная процедура, не NMU, changelog
подписываете вы; ACL и проверка «свой пакет» учитывают и этот ник.

## etersoft-build-utils

EBU_DIR:

Пусто — команды системного пакета `etersoft-build-utils` из PATH; иначе
git-checkout утилит, команды берутся из `EBU_DIR/bin`.

## Страница согласования

Адреса для `bin/review-board.py`; порт у каждого пользователя свой: 30000 + uid % 30000
(uid 502 → 30502, переопределяется `REVIEW_BOARD_PORT` или `--port`); без аргументов страница
берёт последнюю `STATE_DIR/manifests/updates-*`.

REVIEW_BOARD_HOSTS: localhost

Автокоммит одобренных задач: наша test-only задача в TESTED, которой кто-то другой дал approve (и нет disapprove),
коммитится доской сама (`gita commit`, в ветках с `-m "approved by ..."`), с теми же проверками, что у
кнопки Commit (docker-тесты, переделка, тестовые пересборки). Только test-only задачи и только ветки из
`AUTO_COMMIT_APPROVED_BRANCHES` (пусто — `sisyphus`: в ветках commit лишь доводит задачу до EPERM).
Проверка раз в 2 минуты; `no` — выключить.

AUTO_COMMIT_APPROVED: yes
AUTO_COMMIT_APPROVED_BRANCHES:

Режим входа — REVIEW_BOARD_AUTH:
- `none` (по умолчанию) — без аутентификации: кнопки (Commit, Переделать, run/commit/remove…)
  доступны всем, кто открыл страницу, поэтому она слушает только localhost; с другим адресом
  в REVIEW_BOARD_HOSTS страница не запустится. Снаружи — через `ssh -L ПОРТ:localhost:ПОРТ хост`.
  Локальные пользователи того же хоста тоже могут открыть localhost: на общем хосте — `kerberos`.
- `kerberos` — вход через Kerberos (ниже); прежняя запись `REVIEW_BOARD_KERBEROS: yes` означает то же.

Пусто — `none` (или `kerberos` при старом `REVIEW_BOARD_KERBEROS: yes`).

REVIEW_BOARD_AUTH:

Проверка пользователя через Kerberos (SPNEGO, REVIEW_BOARD_AUTH: kerberos):
просмотр открыт, действия (Commit, Переделать, run/commit/remove) — только владельцу процесса доски
(принципал ИМЯ@REALM, где ИМЯ — пользователь, под которым запущена доска) и дополнительно
перечисленным в REVIEW_BOARD_PRINCIPALS (по умолчанию пусто);
пользователь пишется в review-events.jsonl. Вход принимает gssproxy (`GSS_USE_PROXY=yes`, доска
выставляет сама): у пользователя доски должна быть секция `[service/...]` в /etc/gssproxy с ключом
`HTTP/<FQDN>` (заводит администратор Kerberos);
своего keytab у доски нет и не поддерживается. Нужен python3-module-gssapi; проверка — `$PACKAGING_AGENTS_DIR/scripts/doctor.py`. Открывать только по http://REVIEW_BOARD_FQDN:порт/ (127.0.0.1
слушается, т.к. FQDN локально резолвится в него, но перенаправляется на FQDN); короткие
имена хоста перенаправляются на REVIEW_BOARD_FQDN. В браузере разрешить Negotiate для
хоста (Firefox: network.negotiate-auth.trusted-uris). REVIEW_BOARD_REALM — только для
подсказки `kinit ИМЯ@REALM` на странице.

REVIEW_BOARD_FQDN:
REVIEW_BOARD_REALM:
REVIEW_BOARD_PRINCIPALS:

Хост, на котором единственно работают доска и диспетчер (`review-board.py`,
`board-dispatcher-service.py run/start`). $HOME (и `~/.config/systemd/user`) бывает общим
для многих машин по NFS: копия сервиса на другой машине забрала бы блокировку очереди.
На чужом хосте оба выходят с кодом 3 (юниты не перезапускают их: RestartPreventExitStatus=3).
Пусто — берётся REVIEW_BOARD_FQDN; оба пусты — без ограничения.

BOARD_SERVICE_HOST:

## Другие дистрибутивы

DISTROS: fedora, aur, arch, rosa, ubuntu, debian

Ссылка для User-Agent запросов к Repology: публичный репозиторий исходников с открытым трекером задач
(https://...). Так требуют правила Repology (https://repology.org/api); клиент с `Mozilla/...` банится.
Пусто или не ссылка — Repology не спрашивается, используются только ответы из кэша. Задавать в `config.local.md`.

REPOLOGY_CONTACT:

Прокси для запросов к Repology (`socks5://HOST:PORT`, `http://HOST:PORT`): когда прямой путь к repology.org
закрыт. Пусто — напрямую. Задавать в `config.local.md`.

REPOLOGY_PROXY:
