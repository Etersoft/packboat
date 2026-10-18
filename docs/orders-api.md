# API заказов сборки пакетов

Доска (`scripts/review-board.py`) принимает заказы на сборку пакета для ALT Sisyphus: пакет и
произвольный комментарий (что сделать: версия, ссылка на апстрим, баг, особенности). Заказ уходит
агенту основной сессии: обновление существующего пакета или сборка нового обычным путём (hasher,
проверки CVE и багов, docker-тест, ревью, отправка в girar test-only). Коммит задачи в репозиторий
делает сопровождающий.

Адрес: `http://HOST:PORT` — `REVIEW_BOARD_FQDN` и порт доски (по умолчанию `30000 + uid % 30000`,
у lav — `http://builder64.office.etersoft.ru:30502`).

## Авторизация

Чтение (`GET`) открыто. Создание заказа (`POST`) — с Kerberos (SPNEGO): заказ записывается от имени
вошедшего пользователя; разрешены владелец доски (`ВЛАДЕЛЕЦ@ЛЮБАЯ.ОБЛАСТЬ`) и `REVIEW_BOARD_PRINCIPALS`.
В curl: `--negotiate -u :` при действующем билете (`kinit`).

## Заказать сборку

```sh
curl --negotiate -u : -X POST -H 'Content-Type: application/json' \
     -d '{"package": "python3-module-foo", "text": "обновить до 2.1, нужен для bar"}' \
     http://builder64.office.etersoft.ru:30502/api/orders
```

Ответ `200` — заказ: `{"id": 24, "package": ..., "text": ..., "status": "requested", "user": ..., "at": ...}`.

Если пакет уже в работе (наша задача girar на Sisyphus, работающий агент, очередь обновлений, открытый
заказ), заказ тоже принимается — как дополнение к этой работе: ответ `200` со `"status": "attached"` и
`"attached_to": ["задача #N TESTED (sisyphus)", ...]`. Агент учтёт комментарий в текущей сборке (задача на
проверке — переделка в тот же релиз); если задача уже ушла на коммит, заказ ждёт её и выполняется потом.

С `"attach": false` занятый пакет не принимается: ответ `409`
`{"error": ..., "busy": ["задача #N TESTED (sisyphus)", ...]}`.

Ответ `400` — нет имени пакета или оно не из `[A-Za-z0-9._+-]`.

## Состояние заказа

```sh
curl http://builder64.office.etersoft.ru:30502/api/orders/24
```

```json
{
  "id": 24, "package": "radicale", "status": "sent", "meaning": "собран и отправлен в girar (задача task)",
  "task": "437061", "note": "radicale 3.8.3 sent",
  "girar": {"task": 437061, "state": "TESTED", "try": "1", "branch": "sisyphus",
            "url": "https://git.altlinux.org/tasks/437061/", "subtasks": "[test-only] radicale.git=3.8.3-alt1"},
  "artifacts": {
    "install": "epm install 437061",
    "apt_repo": "epm repo add 437061",
    "repo": "https://git.altlinux.org/tasks/437061/build/repo/",
    "rpms": ["https://git.altlinux.org/tasks/437061/build/repo/x86_64/RPMS.task/radicale-3.8.3-alt1.noarch.rpm"]
  }
}
```

Все заказы: `GET /api/orders` → `{"orders": [{..., "meaning", "task_state"}]}` (без списка RPM).

| `status` | значение |
|---|---|
| `requested` | принят, ждёт агента (агентов одновременно не больше `AGENT_CONCURRENCY`, остальные в очереди) |
| `attached` | добавлен к уже идущей работе над пакетом |
| `working` | агент работает |
| `sent` | собран и отправлен в girar: номер в `task`, состояние в `girar.state` |
| `done` | выполнен: задача в репозитории или дан ответ (`note`) |
| `needs-user` | нужен ответ заказчика или сопровождающего (`note`; вопрос — на доске) |
| `rejected` | отклонён (`note`) |

`girar.state`: `AWAITING`/`PENDING`/`BUILDING` — собирается; `TESTED` — собран и проверен, ждёт коммита;
`EPERM` — собран, ждёт одобрения; `POSTPONED` — ждёт другую задачу (`gita deps`); `FAILED` — не собрался;
`DONE` — в репозитории.

## Где взять пакет до попадания в репозиторий

Пока задача не закоммичена (`TESTED`, `EPERM`, `POSTPONED`), собранные пакеты лежат в репозитории
задачи girar — `artifacts` ответа:

- поставить из задачи: `epm install 437061` (или подключить её как репозиторий: `epm repo add 437061`,
  затем `epm install ИМЯ`);
- скачать RPM напрямую: `artifacts.rpms` (x86_64 и noarch); другие архитектуры —
  `https://git.altlinux.org/tasks/ЗАДАЧА/build/repo/ARCH/RPMS.task/`.

После коммита (`DONE`) — из репозитория: `epm install ИМЯ` (после ближайшей выкладки Sisyphus).
До отправки в girar (`requested`/`working`) пакетов снаружи нет: они в hasher агента.

## Комментарий к заказу

```sh
curl --negotiate -u : -X POST -H 'Content-Type: application/json' \
     -d '{"id": 24, "text": "нужна ещё сборка с systemd-юнитом"}' \
     http://builder64.office.etersoft.ru:30502/api/order-comment
```

`POST /api/order-comment {"id", "text"}` — комментарий добавляется в `comments` заказа (`{text, user, at}`) и
передаётся агенту, если заказ ещё не закрыт. Ответ — заказ.

