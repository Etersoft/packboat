# Packboat

<img src="web/logo.svg" alt="Packboat" width="160" align="right">

**English** | [Русский](README.ru.md)

Packboat is the service of the ALT Linux packaging agents: the local web board where the work of the
agents is seen and decided on (review cards, «Требуется решение» — decisions needed, girar tasks,
branches, FTBFS, PRs, mentees, orders, deferred jobs), the dispatcher that runs board events and queued jobs as
Codex/Claude CLI workers, the job ledger and the update queue, and the shared core the packaging
scripts use too (settings, caches, girar/taskoteka/RDB helpers, package groups, busy checks).

> **Status.** The project is not ready to be deployed by others yet. It runs for one ALT Linux
> maintainer and assumes that environment: access to girar and gitery, signing keys, hasher, Kerberos
> for the board login, and the sibling repositories `alt-packaging-agents` and `packboat-stapel`,
> which are not published yet. The code is open to be read and discussed; questions and remarks go to
> the [issues](https://github.com/Etersoft/packboat/issues). The board interface and most of the
> documentation are in Russian.

## Three repositories

| Repository | What | Depends on |
|---|---|---|
| `packboat` (this one) | the service: board, dispatcher, queue, shared core | nothing |
| `alt-packaging-agents` | agents, rules, instructions and packaging scripts | imports Packboat modules (`PACKBOAT_DIR`), calls its CLI |
| `packboat-stapel` | package tests: docker/GUI/service/VM, test descriptions, images | through alt-packaging-agents and Packboat (data, `stapel_data.py`) |

The rule: the running service neither starts nor imports code of the other repositories (it can be
packaged on its own). The dispatcher passes the workers the path to their instructions
(`PACKAGING_AGENTS_DIR`: `.claude/agents/*.md`, `docs/instructions/`) and the environment
`STAPEL_DIR`, `PACKAGING_AGENTS_DIR`, `PACKBOAT_DIR` — data for the program it starts, not Packboat
code.

## Layout

| Directory | Contents |
|-----------|----------|
| `bin/` | all executables and modules: `review-board.py` (the board), `board-dispatcher-service.py` and `board-dispatcher.py` (the dispatcher), `board-*.py` (cards, decisions, records, events, agents, job ledger), the queue (`package-update-queue.py`, `queue-refresh.py`, `queue-sync-tasks.py`), ALT knowledge the board needs (`girar_tasks.py`, `altrepo_sync.py`, `altrepo-query.py`, `package-source.py`, `package_busy.py`, `package_groups.py`, `package-rdeps.py`, `branch-watch.py`, `girar_quota.py`, `gitery-cleanup.py`, ...), the core (`settings.py`, `cache.py`, `netlog.py`, `jsonstore.py`, `host_env.py`, `hostload.py`, `disk_space.py`, `poll_backoff.py`), `stapel_data.py` (stapel data), `install-services.sh` |
| `bin/netlog/` | `eget`, `ssh` wrappers for the log of external requests (`netlog.py` puts them first in PATH) |
| `roles/` | roles of the board's own workers (data for the worker): `board-blocker.md` (blocker analysis), `board-routing.md` (routing), `board-internal-repair.md` (internal repair); packaging roles stay in `alt-packaging-agents/.claude/agents/` |
| `web/` | page scripts and images (`dispatcher.js`, `agent-logs.*`, `screenshots.js`, the logo) |
| `systemd/` | `packboat.service` (board), `packboat-dispatcher.service` (dispatcher) |
| `tests/` | offline tests: `tests/test-board.sh` runs them all |
| `docs/` | `board-dispatcher.md`, `board-dispatcher-service.md`, `orders-api.md`, `design/2026-10-26-job-ledger.md`, `scripts.md` (script catalogue) |

## Installation

```bash
git clone https://github.com/Etersoft/packboat.git ~/Projects/Claude/packboat
cd ~/Projects/Claude/packboat
cp config.local.md.example config.local.md      # and edit it
bin/settings.py --dump                          # resulting settings
bin/install-services.sh                         # units from systemd/ with your PATH, enable --now
loginctl enable-linger $USER                    # keep running without a login session
journalctl --user -u packboat -u packboat-dispatcher -f
```

The services run from this directory (`WorkingDirectory`, `ExecStart=.../bin/...`) and only on the
host they were installed on (`ConditionHost`, `BOARD_SERVICE_HOST`). `alt-packaging-agents` and
`packboat-stapel` usually sit next to it (paths: `PACKAGING_AGENTS_DIR`, `STAPEL_DIR`). Periodic
docker tests and container cleanup are run not by the board but by the stapel timers
(`$STAPEL_DIR/bin/install-timers.sh`).

## Settings

`config.md` (in git) is the template and description of every key; personal values go to
`config.local.md` (not in git, example `config.local.md.example`; another file — the `PACKBOAT_CONFIG`
variable). `bin/settings.py` reads them (`bin/settings.py KEY|function`, `--dump`). A relative path is
relative to the directory of the file that sets the key.

All service keys and the ones shared with the agents live here: `MAINTAINER`, `GITERY_USER`,
`GIRAR_HOST`, `GITERY_HOST`, `GITHUB_USER`, `GITLAB_ACCOUNTS`, `STATE_DIR`, `PACKAGING_AGENTS_DIR`,
`STAPEL_DIR`, `PACKAGE_ROOT`, `PACKAGE_CATEGORY_DIRS`, `PACKAGE_EXTRA_ROOTS`, `SPECS_DIR`, `HASHER_DIR`,
dispatcher limits (`AGENT_CONCURRENCY`, `AGENT_MAX_LOAD`, `AGENT_MIN_MEM_GB`, `LEDGER_STORE`,
`INTERNAL_REPAIR_EXECUTOR`, `SESSION_EVENT_KINDS`, `EXTERNAL_ACTION_CONCURRENCY`,
`WORKER_WRITABLE_DIRS`, `PACKAGE_WORKER_*`, `RDEPS_TASK_MAX`), `TMP_MIN_FREE_GB`, `UPDATE_QUEUE`,
`UPDATE_ALSO_FOR`, `EBU_DIR`, `REVIEW_BOARD_*`, `AUTO_COMMIT_APPROVED*`, `BOARD_SERVICE_HOST`,
`DISTROS`, `REPOLOGY_CONTACT`, and also `STAND_IDLE_HOURS`, `PROXMOX_UI`.

alt-packaging-agents uses the same module: its `scripts/settings.py` loads `bin/settings.py` from here
and adds its own `config.md`/`config.local.md` (`add_layers`). The order, later wins: Packboat
`config.md` < agents `config.md` < agents `config.local.md` < Packboat `config.local.md`, so a key in
Packboat's `config.local.md` is the same for the service and the agents.

## Stapel data (contract)

Packboat neither imports nor runs packboat-stapel code; it only reads files in `STATE_DIR` whose format
and reading are defined in `bin/stapel_data.py` (stapel writes them and reads them with the same
functions): the test findings log `manifests/test-findings.json`, stands `manifests/test-stands.json`,
the package test index `manifests/stapel-tests.json`, screenshots `UPDATE_QUEUE/evidence/screenshots/`,
docker test results `UPDATE_QUEUE/evidence/docker-tests/`. The other way round, every 10 minutes the
board writes `UPDATE_QUEUE/evidence/docker-tests-missing.json` — docker tests of TESTED tasks not run
yet, which `stapel-docker-tests.timer` runs.

## Scripts for agents

The main session and the workers call the board CLI by absolute path: `"$PACKBOAT_DIR"/bin/board-card.py`,
`board-decision.py`, `board-record.py`, `board-events.py wait`, `board-agents.py`, `board-context.py`, ...
(`PACKBOAT_DIR` is set by the alt-packaging-agents SessionStart hook; catalogue — `docs/scripts.md`).

## Tests

```bash
tests/test-board.sh              # every suite, one line per suite; no other repositories on sys.path
tests/test-board.sh -v NAME      # one suite (tests/test-NAME.py) in detail
```

## License

AGPL-3.0-or-later, see [LICENSE](LICENSE). Copyright (C) 2026 Etersoft, Vitaly Lipatov <lav@altlinux.ru>.
