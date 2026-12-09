# Packboat

<img src="web/logo.svg" alt="Packboat" width="160" align="right">

**English.** Packboat is the service of the ALT Linux packaging agents: the local web board where the
work of the agents is seen and decided on (review cards, «Требуется решение», girar tasks, branches,
FTBFS, PRs, mentees, orders), the dispatcher that runs board events and queued jobs as Codex/Claude
CLI workers, the job ledger and the update queue, and the shared core the packaging scripts use too
(settings, caches, girar/taskoteka/RDB helpers, package groups, busy checks). It runs as two systemd
user services and needs no other repository: the workers it starts get the path of their instructions
(alt-packaging-agents) as data, and the package tests (packboat-stapel) are seen only through the files
they leave in `STATE_DIR`.

---

Packboat — сервис агентов сборки ALT Linux: веб-доска (карточки задач на проверку, «Требуется
решение», задачи girar, ветки, FTBFS, PR, подопечные, заказы), диспетчер, который выполняет события
доски и задания очереди исполнителями Codex/Claude CLI, единый журнал заданий и очередь обновлений,
а также общее ядро, которым пользуются и скрипты сборки (настройки, кэши, girar/taskoteka/RDB,
группы пакетов, проверка занятости пакета).

## Три репозитория

| Репозиторий | Что | Зависимости |
|---|---|---|
| `packboat` (этот) | сервис: доска, диспетчер, очередь, общее ядро | ни от кого |
| `alt-packaging-agents` | агенты, правила, инструкции и скрипты сборки пакетов | импортирует модули Packboat (`PACKBOAT_DIR`), вызывает его CLI |
| `packboat-stapel` | тесты пакетов: docker/GUI/сервисные/ВМ, описания тестов, образы | через alt-packaging-agents и Packboat (данные, `stapel_data.py`) |

Правило: работающий сервис не запускает и не импортирует код других репозиториев (его можно
упаковать отдельно). Исполнителям диспетчер передаёт путь к их инструкциям
(`PACKAGING_AGENTS_DIR`: `.claude/agents/*.md`, `docs/instructions/`) и окружение `STAPEL_DIR`,
`PACKAGING_AGENTS_DIR`, `PACKBOAT_DIR` — это данные для запускаемой программы, а не код Packboat.

## Состав

| Каталог | Что там |
|---------|---------|
| `bin/` | всё исполняемое и модули: `review-board.py` (доска), `board-dispatcher-service.py` и `board-dispatcher.py` (диспетчер), `board-*.py` (карточки, вопросы, записи, события, агенты, журнал заданий), очередь (`package-update-queue.py`, `queue-refresh.py`, `queue-sync-tasks.py`), знания об ALT, нужные доске (`girar_tasks.py`, `altrepo_sync.py`, `altrepo-query.py`, `package-source.py`, `package_busy.py`, `package_groups.py`, `package-rdeps.py`, `branch-watch.py`, `girar_quota.py`, `gitery-cleanup.py`, ...), ядро (`settings.py`, `cache.py`, `netlog.py`, `jsonstore.py`, `host_env.py`, `hostload.py`, `disk_space.py`, `poll_backoff.py`), `stapel_data.py` (данные stapel), `install-services.sh` |
| `bin/netlog/` | обёртки `eget`, `ssh` для журнала внешних запросов (`netlog.py` ставит их первыми в PATH) |
| `roles/` | роли собственных исполнителей доски (данные для исполнителя): `board-blocker.md` (разбор блокировки), `board-routing.md` (маршрутизация), `board-internal-repair.md` (внутренний ремонт); роли сборки пакетов остаются в `alt-packaging-agents/.claude/agents/` |
| `web/` | скрипты и картинки страницы (`dispatcher.js`, `agent-logs.*`, `screenshots.js`, логотип) |
| `systemd/` | `packboat.service` (доска), `packboat-dispatcher.service` (диспетчер) |
| `tests/` | офлайн-тесты: `tests/test-board.sh` прогоняет все |
| `docs/` | `board-dispatcher.md`, `board-dispatcher-service.md`, `orders-api.md`, `design/2026-10-26-job-ledger.md`, `scripts.md` (каталог скриптов) |

## Установка

```bash
git clone git@gitlab.eterfund.ru:etersoft/packboat.git ~/Projects/Claude/packboat
cd ~/Projects/Claude/packboat
cp config.local.md.example config.local.md      # и поправить
bin/settings.py --dump                          # итоговые настройки
bin/install-services.sh                         # юниты из systemd/ с вашим PATH, enable --now
loginctl enable-linger $USER                    # работать без входа в систему
journalctl --user -u packboat -u packboat-dispatcher -f
```

Сервисы запускаются из этого каталога (`WorkingDirectory`, `ExecStart=.../bin/...`) и только на
хосте установки (`ConditionHost`, `BOARD_SERVICE_HOST`). Рядом обычно лежат
`alt-packaging-agents` и `packboat-stapel` (пути — `PACKAGING_AGENTS_DIR`, `STAPEL_DIR`).
Периодические docker-тесты и уборку контейнеров выполняет не доска, а таймеры stapel
(`$STAPEL_DIR/bin/install-timers.sh`).

## Настройки

`config.md` (в git) — шаблон и описание всех ключей; личные значения — `config.local.md` (не в git,
образец `config.local.md.example`; другой файл — переменная `PACKBOAT_CONFIG`). Читает их
`bin/settings.py` (`bin/settings.py KEY|функция`, `--dump`). Относительный путь — от каталога файла,
где задан ключ.

Здесь все ключи сервиса и общие с агентами: `MAINTAINER`, `GITERY_USER`, `GIRAR_HOST`, `GITERY_HOST`,
`GITHUB_USER`, `GITLAB_ACCOUNTS`, `STATE_DIR`, `PACKAGING_AGENTS_DIR`, `STAPEL_DIR`, `PACKAGE_ROOT`,
`PACKAGE_CATEGORY_DIRS`, `PACKAGE_EXTRA_ROOTS`, `SPECS_DIR`, `HASHER_DIR`, лимиты диспетчера
(`AGENT_CONCURRENCY`, `AGENT_MAX_LOAD`, `AGENT_MIN_MEM_GB`, `LEDGER_STORE`, `INTERNAL_REPAIR_EXECUTOR`,
`SESSION_EVENT_KINDS`, `EXTERNAL_ACTION_CONCURRENCY`, `WORKER_WRITABLE_DIRS`, `PACKAGE_WORKER_*`, `RDEPS_TASK_MAX`), `TMP_MIN_FREE_GB`,
`UPDATE_QUEUE`, `UPDATE_ALSO_FOR`, `EBU_DIR`, `REVIEW_BOARD_*`, `AUTO_COMMIT_APPROVED*`,
`BOARD_SERVICE_HOST`, `DISTROS`, а также `STAND_IDLE_HOURS`, `PROXMOX_UI`.

alt-packaging-agents использует этот же модуль: её `scripts/settings.py` загружает `bin/settings.py`
отсюда и добавляет свои `config.md`/`config.local.md` (`add_layers`). Порядок, позже — главнее:
`config.md` Packboat < `config.md` агентов < `config.local.md` агентов < `config.local.md` Packboat,
так что ключ из `config.local.md` Packboat одинаков для сервиса и для агентов.

## Данные stapel (контракт)

Packboat не импортирует и не запускает код packboat-stapel; он читает только файлы в `STATE_DIR`,
формат и чтение которых описаны в `bin/stapel_data.py` (stapel пишет их и читает теми же функциями):
журнал находок тестов `manifests/test-findings.json`, стенды `manifests/test-stands.json`, индекс
тестов пакетов `manifests/stapel-tests.json`, скриншоты `UPDATE_QUEUE/evidence/screenshots/`,
результаты docker-тестов `UPDATE_QUEUE/evidence/docker-tests/`. В обратную сторону доска раз в
10 минут пишет `UPDATE_QUEUE/evidence/docker-tests-missing.json` — непрогнанные docker-тесты задач
TESTED, которые выполняет `stapel-docker-tests.timer`.

## Скрипты для агентов

Основная сессия и исполнители вызывают CLI доски по абсолютному пути: `"$PACKBOAT_DIR"/bin/board-card.py`,
`board-decision.py`, `board-record.py`, `board-events.py wait`, `board-agents.py`, `board-context.py`, ...
(`PACKBOAT_DIR` задаёт хук SessionStart alt-packaging-agents; каталог — `docs/scripts.md`).

## Проверки

```bash
tests/test-board.sh              # все наборы, строка на набор; без других репозиториев на sys.path
tests/test-board.sh -v NAME      # один набор (tests/test-NAME.py) подробно
```

## Лицензия

AGPL-3.0-or-later, текст — [LICENSE](LICENSE). Copyright (C) 2026 Etersoft, Vitaly Lipatov <lav@altlinux.ru>.
