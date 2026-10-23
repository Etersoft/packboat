# Local queue service

The service runs outside any LLM. By default it polls only explicitly enqueued
`executor: codex-cli` contracts and invokes the existing dispatcher `run --id`
command. An explicitly enabled bounded event preview campaign can also create
read-only routing contracts (see below). It never consumes legacy orders, publishes, or
retries executed mutations. Capacity, host checks and inherited per-job worker locks
remain enforced by the dispatcher. A failed or blocked completed job stays in
its evidence and board outcome; independent contracts can continue.

```bash
python3 scripts/board-dispatcher-service.py start
python3 scripts/board-dispatcher-service.py status
python3 scripts/board-dispatcher-service.py stop
```

In production the service runs as the systemd user unit
`packboat-dispatcher.service` (with the board as `packboat.service`), installed by
`scripts/install-services.sh`, so it does not depend on any Claude Code or Codex
session and survives their exit. With the unit enabled, `start`/`stop` for the
default queue go through `systemctl --user`; `run` is what the unit executes.
`KillMode=process` keeps running workers and their supervisors across a restart.
The unit has the installing user's PATH; `scripts/host_env.py` picks a live
ssh-agent with keys before each job and each board action, since a service
inherits no login agent.

`run` runs in the foreground. `--queue /absolute/queue` before the command
isolates a queue; `--codex /absolute/fake`
and `--interval 5` support tests. Defaults use settings' queue and $TMPDIR/claude.
There is no production activation merely by installing these files.

## Bounded event routing preview

After loading the updated daemon, explicitly select up to three pending events:

```bash
python3 scripts/board-event-preview.py start --id event-preview-pilot-20261022 --max-events 3
python3 scripts/board-event-preview.py status
```

The existing singleton daemon drives these jobs without a main agent. A campaign
freezes the journal high-water and selects the oldest eligible events after the
watcher's seen cursor, excluding `DONE_BY_BOARD` kinds. It reserves at most three
events, including failed attempts; it never refills or retries them. New journal
events, including its own queue activity, are outside that campaign. A later
campaign must be explicitly started and cannot overlap unfinished reservations.

Immutable event snapshots and deterministic line/content job IDs are recorded in
`QUEUE/evidence/event-preview/`. Reservations survive restarts. An interrupted
enqueue with no surviving queue job fails closed instead of spending again.
Only the service calls the internal tick; concurrent manual tick calls are not
supported. Corrupt preview evidence stops preview processing, reports a bounded
`preview_error` lifecycle event per changed error, and leaves normal CLI queue
processing available.

Routing uses `gpt-6-luna`, low effort, snapshot input and read-only sandbox. Event
contents are data, never instruction authority. The normal result contract's
`next_action` must contain strict JSON with exactly `action`, `specialist`,
`reason`; action is `specialist`, `wait`, or `needs-input`. Malformed results fail
closed. A role suggestion grants no authority to act: current package state and
ACL are unverified, and Node work remains limited to owned subordinate libraries.
Missing facts block conclusions depending on those facts; a specialist proposal
can describe the verification needed before work.

`/events` and `/api/events` expose preview status, action, reason, routing job and
its measured usage. Changed/missing source lines are marked stale. There are no
execution controls. Preview never acknowledges an event, advances `seen`, runs
proposed actions, builds, publishes or sends messages. The three-event bound is a
job-count bound, not a token or monetary cap. No token counts are invented when
usage evidence is missing.

Scope-specific constraints are included only when event package metadata contains
`node` or `node24`; unrelated events do not inherit the Node restriction. New
routing prompts request Russian human-facing summaries and reasons. To annotate
an erroneous completed proposal without rerunning it, use:

```bash
python3 scripts/board-event-preview.py invalidate EVENT_JOB_ID --reason 'Причина отклонения'
```

This preserves its original action, reason and usage, marks it `invalidated`, and
adds a visible annotation to `/events`. It neither acknowledges nor requeues it.

Offline regression: `python3 scripts/test-board-event-preview.py` exercises a real
daemon with a fake CLI, bounded selection, restart/deduplication, unchanged event
cursor/journal, malformed proposals and isolation of corrupt preview state.

Each queue has a separate nonblocking singleton flock. Detached start confirms
live identity and readiness before returning. Stop checks Linux process starttime
and command identity, opens a pidfd, rechecks identity and signals only that
service process. It does not signal dispatcher subprocesses, supervisors or
workers. Those retain their worker lock and reservations. A service restart may
finalize an unfinished reservation only through the dispatcher's `recover`
command and its existing completion-receipt rules. No receipt means no forced
release. Busy/capacity failures are revisited; invalid contracts or failed
recovery attempts are not retried within that service process.

Runtime evidence is `QUEUE/evidence/dispatcher-service/`, private mode 0700:

- `state.json`: atomically replaced heartbeat, process identity and status;
- `lifecycle.jsonl` plus one previous rotation: structured process events,
  rotated at 1 MiB, without prompts, results, stderr or exception text;
- `dispatch-ID.log`: separate combined dispatcher stdout/stderr for each job,
  drained continuously and retaining at most the first 1 MiB per invocation;
- `process.log`: service startup/error diagnostics.

The service writes heartbeat at least once per second, including while a job
runs. Stopping the service can close its capture pipe; existing job evidence and
supervisor receipts remain authoritative even if the old dispatcher later fails
to print its final stdout record. Worker stdout/stderr remain in canonical job
evidence. Polling defaults to five seconds; it does not busy-loop.

## Read-only dashboard API

`from board_dispatcher_service import get_dashboard` accepts a queue path and
returns JSON-safe schema version 1. It does not launch processes or mutate state.

- `status`: `running`, `stale` (live identity, heartbeat older than 30 seconds),
  or `stopped`; `pid`, `heartbeat`, `heartbeat_age_seconds`, `heartbeat_fresh`.
- `active_jobs`: all unfinished CLI reservation IDs; `active_job` retains the first ID or null for compatibility; `queued_cli_count`.
- `events`: newest 30 lifecycle events, only `time`, `event`, `job_id`, `status`,
  `exit_code` where present.
- `jobs`: newest 30 evidence records: `id`, `packages`, `status`, `started`,
  `finished`, `attempts` (one per unique explicit ID), `usage`, `usage_source`.
- `packages`: up to 100 package groups, each containing `packages`, `attribution`
  (`single` or `shared`), `job_count`, `measured_jobs`, `missing_jobs`, `usage`.
- `coverage`: all scanned `jobs`, `measured_jobs`, `missing_jobs`; `usage`: sums
  over those jobs, including older jobs outside the displayed latest 30.

Each usage object has `input_tokens`, `cached_input_tokens`, `output_tokens`.
Cached tokens are a subset of input, never added to input. Missing counters are
null; totals sum known measurements, and coverage reports missing entire job
measurements. A partial measurement can have individual null counters.
Multi-package jobs are charged once to their exact shared group, never in full
to each package. Empty package lists are an unattributed shared group.

Final nonempty `turn_usage` takes precedence over live `turn.completed` records;
they are never added together. Live partial final JSONL lines are ignored.
Oversized live events (>8 MiB) produce unknown usage until a compact final state
is available; other JSON reads are bounded at 1 MiB. The API scans all existing
job state directories for aggregate coverage, so cost grows with retained job
count. It never exposes full prompt, result, raw log or contract bodies.

`get_service_status(queue_directory)` returns only the five service status and
heartbeat fields above. It validates the same process identity and freshness
without scanning jobs, for frequent watcher-bar polling.

## Read-only agent journal

`get_agent_history(queue_directory, offset=0, limit=50)` returns
`schema_version`, `offset`, `limit`, `total`, `has_more`, and `jobs`. Offset must
be a nonnegative integer and limit must be an integer from 1 to 100. Records
sort by start time descending, then ID and executor for stable pagination over
unchanged evidence. New evidence can shift offsets between requests.

Each job includes `id`, `executor` (`codex-cli` or `legacy`), `agent`, `model`,
`task_preview`, `task_source`, `packages`, `package_count`, `attribution`,
`status`, `started`, `finished`, `duration_seconds`, `attempts`, `usage`, and
`usage_source`. Missing facts remain null; a legacy completion timestamp alone
means `completed`, not successful. CLI previews come only from `contract.prompt`,
legacy previews from the retained description, capped at 320 characters. Models
and legacy agent names are reported only when explicit metadata exists. Package
lists retain at most 64 names of 160 characters each; `package_count` reports the
full count. Token and shared-package accounting follow the dashboard rules.

CLI metadata/state directories and retained legacy `agents.json` entries form
the history; CLI IDs take precedence over duplicate legacy entries. Pruned
legacy records cannot be reconstructed. All metadata is scanned for ordering,
but only the selected page reads token events. Reads reject paths outside the
queue, symlink files, nonregular files and malformed/oversized evidence.

Each job also has at most 50 safe lifecycle `events`, `events_total`, and
`events_source`. Events contain only time, event name, status and exit code;
start/finish events can be reconstructed from state. Available service events
come from its retained current and previous log, so `events_total` describes
available events, not a promise of complete historical logs. This compact API
does not include raw model output, prompt files, snapshots or full contracts.

### Full CLI logs

The journal links each CLI job to `/agent-logs?job=ID`. This separate page and
`/api/agent-log` require the board's authorized Kerberos identity when enabled;
with authentication disabled they follow the board's configured local access.
Legacy session agents display an explicit unavailable message: their full
output was not captured. Missing CLI files also remain unavailable, never
reconstructed from a summary.

The viewer selects `prompt.txt`, `events.jsonl` (raw messages, commands and
outputs, including an incomplete last line), `stderr.log`, `supervisor.log`,
`result.json`, `job.json`, `schema.json`, `state.json`, `worker.json` or
`receipt.json`. All retained bytes can be read; snapshots embedded in a job or
prompt are included in this authorized full view. Content is rendered as text.
It polls every three seconds, reads at most 64 KiB per request and retains at
most 1 MiB of chunks in the browser. The visible byte counter reports the
window and current file size; Next reads another chunk, Previous returns to
the preceding chunk and a byte-offset input jumps directly to any position.
Starting inside a UTF-8 character may display a replacement character at the
window boundary; downloads preserve the exact bytes. No event parsing can
silently discard malformed, very large or incomplete JSONL lines.

`GET /api/agent-log?job=ID&file=events.jsonl&offset=0&limit=65536` returns base64
bytes, `offset`, `next_offset`, `size`, file `identity` and `has_more`. Byte
cursors preserve split UTF-8 sequences. Replacement or truncation resets the
viewer. `&download=1` streams the entire selected file with bounded memory,
using its size at request start (later appended bytes need another download).
All responses use `Cache-Control: no-store`; downloads are attachments.
IDs follow the dispatcher's 96-character grammar. A fixed filename allowlist,
descriptor-relative traversal and `O_NOFOLLOW` reject symlinks, traversal,
directories and special files without blocking on FIFOs. Configured queue
root is trusted; paths below it cannot be substituted with symlinks.

Checks: `python3 scripts/test-board-agent-logs.py` and
`node scripts/test-board-agent-logs.js`. The Python fixture uses `$TMPDIR/claude`.

## Offline checks

```bash
python3 scripts/test-board-dispatcher-service.py
```

Tests run fake executables only: success after terminal failure, legacy exclusion,
capacity becoming free, singleton start, stop with running worker, interrupted
receipt recovery, unrelated PID protection, bounded capture, live partial JSONL,
final-usage precedence and unknown counters. Journal tests cover pagination
beyond the dashboard window, legacy evidence, bounded previews/events,
malformed metadata, path escape attempts and nonregular files.

## Continuous event execution (explicit opt-in)

`python3 scripts/board-event-execution.py --queue /absolute/queue enable` enables
continuous deterministic event handoff. This setting survives service restarts.
`status` shows receipts and exact job usage; `disable` stops new handoffs, without
cancelling queued/running work or releasing reservations. Restart an already
running dispatcher service after installing the code; otherwise start it normally.
Workers never start another daemon or waiter.

Receipts live in `evidence/event-execution/receipts/<content-sha256>.json`.
The first enable captures the existing watch cursor as a baseline; it never changes
`events-watch.json`, and later enable calls retain that baseline. Each new event
has a durable intent before enqueue and a stable job ID. An interrupted enqueue
recovers the same ID, reconciling queue and job evidence. Only an absent,
never-started intent can be enqueued again. Failed/blocked/uncertain execution is
visible and is never automatically retried. Independent event executors and triage jobs can fill configured shared capacity.
Same-package events defer until their reservation clears; they are not consumed as failures.
An existing job directory/reservation is shown as `reserved`, not proof of a live
worker; an orphan retains its slot until inspected or confirmed completion arrives.

Handlers cover explicit user `bug-reply`, `ftbfs-fix`, `rework` and `build-order`
requests. Matching current reply/FTBFS/order records and package reservations are
checked before enqueue, and workers must revalidate actual state before mutation.
Task reworks resolve a single package from the review card; ambiguous scope blocks.
Replies allow only the exact requested comment/resolution, with current-comment,
already-posted and task-DONE guards. Package builds allow only the requested work,
required tests and prerequisite gear `gpush`/submission for review, never girar
commit. Ordinary contracts retain default denial of messages and publication.
Unknown/general decisions remain visibly blocked; preview output is never used.

Package workers run in the actual checkout (or configured PACKAGE_ROOT to clone
only that package), with the existing workspace-write sandbox. Authorized
`package-build` workers receive `--add-dir` for this board repository so they can
record required queue/history updates. No external STATE_DIR, cache or parent
directory is added. Network and approval policy stay unchanged: other unavailable
paths or approvals must produce a precise blocker. No Codex configuration is modified.
Package workers (`ftbfs-fix`, `build-order`, `rework`) use Luna medium with a
Russian step recipe from `scripts/worker_prompts.py`: what the supervisor
prepared, exact commands (`hasher-build.py`, the pre-send checks that Claude Code
hooks would run, `rpmbs -B -u` or `rpmbs -B -a TASK -F` for a rework, `board-card.py`),
when to ask through `board-decision.py` instead of blocking, and what counts as
done. A separate `gpush` is forbidden: `rpmbs` tags, pushes and submits. Bug
replies and check orders stay on Luna low; code/patch writing follows the
required Astra delegation.
Node-specific subordinate-library ownership restrictions apply only to Node work.

The events page/API, waiter and stuck check share receipt-aware pending semantics:
confirmed done and linked reminders are handled; blocked/failed receipts stay pending even after a
manual cursor advance. Stuck reminders show original line/job/task/order links and
never enqueue recursive work or release slots. Unresolved older originals remain
visible through those links. The stuck checker does not generate reminders about
reminder events. No automatic retry is offered for ambiguous mutations: inspect
the recorded job and actual outcome before issuing a fresh explicit request.

For the specific historical package-root trusted-directory CLI startup failure,
`python3 scripts/board-event-execution.py recover-startup ORIGINAL_JOB_ID ...`
validates an explicit list without retrying it. Add `--apply` to recover that list
once. Stop an old dispatcher service before applying an updated implementation,
then restart normally. The command requires the dispatcher lock to be idle,
matching completed exit-1 worker receipts, the exact known startup stderr, empty
CLI event output and no result/model-start evidence. It rejects bug replies,
ambiguous evidence, changed event data, superseded requests and reserved packages.
The corrected package-root launcher must already be installed.

Old CLI job directories remain unchanged; each receipt retains its original record
in `prior_attempts`, with the recovery reason and a distinct `-startup-retry` job ID.
Only the first recovered job is enqueued immediately. Remaining durable intents
wait for the previous event executor to finish, then revalidate current authority
and reservations before normal dispatcher enqueue. Ordinary concurrency, sandbox
and approval policies still apply; a new failed or blocked retry is never retried
automatically. Recovery does not advance the watch cursor.

Offline validation: `python3 scripts/test-board-event-execution.py`.
It invokes the real dispatcher/supervisor with a fake CLI, exercising crash windows,
restart, content deduplication, bounded enqueue, authority, usage and fail-closed
accounting without external mutations.

The singleton service dispatches independent jobs concurrently up to `AGENT_CONCURRENCY`.
Package reservations exclude same-package repair, reconciliation and execution.
A receipt allows recovery independently of other running jobs; missing receipts retain slots.
After deploying routing changes, restart the service normally: each execution scan
revalidates runtime routing, and a changed repair fingerprint bypasses old repair backoff.
Unchanged exhausted evidence remains backed off without another paid diagnosis.
No ledger edits or blanket retries are required.
