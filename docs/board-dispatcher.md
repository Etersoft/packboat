# Single queue and CLI dispatcher

`bin/board-dispatcher.py` runs one explicitly specified specialist job in a
fresh `codex exec` session. There is one queue, in the job ledger, consumed by
the dispatcher by default. `board-agents.py enqueue` creates an execution contract;
existing rows without a contract are validated and converted when claimed. Their
prompt, order and operator decision link are preserved. Executor metadata never
selects a separate queue.

`queue-owner.json` records `dispatcher` (default) or `agent`. Only on an explicit
operator request, stop the service and run `board-agents.py owner agent`, then use
`next`. Handover refuses a live service or unfinished workers. To return control,
finish manual workers, run `board-agents.py owner dispatcher`, then start the service.
The owner lock serializes claims and handover; starting the service in agent mode
is refused. Manual `next` consumes the same queue, including CLI contracts and
verified snapshots.

Live workers load the current specialist role from the contract's validated
`role_file` when claimed, including queued continuations. The launched text and
its SHA-256 are recorded in `job.json`. Updating operational instructions therefore
takes effect without recreating queue entries. Explicit read-only input-snapshot
jobs retain the captured role and artifacts for reproducible evidence analysis.

New-package enqueue (`--type build`) uses `package_setup: discover`: the build
worker starts at PACKAGE_ROOT and determines ALT package identity and source
before creating a checkout. Updates retain the validated checkout bootstrap.

## Board events: one bounded path (`board_event_execution.py`)

Events, their budgets and the queue gate live in the job ledger
(docs/design/2026-10-26-job-ledger.md). A line of `review-events.jsonl` with a
handler becomes one ledger event with one job at a time:

- new line → exec job; job `done` → event done;
- `needs-input` → waiting-human on the worker's own question (`--source-event`);
- `needs-input` (or `blocked`) with `next_action` `GPG_SIGNING: {"dir", "task", "command"}` → waiting-gpg:
  the submission failed only on signing; no board question, no budget spent. `bin/gpg_cache.py` checks the
  cache once a minute before the executor's transaction (`evidence/gpg-cache.json`, key `GPG_SIGN_KEY` or
  `MAINTAINER`, `GPG_SIGN_CHECK: no` turns it off); once cached, every waiting event resumes in the Codex
  session of its job with «signature ready, send». The `agent-result` line of a job the session queued
  itself waits the same way and resumes that job's contract. The main page shows one line while works wait
  and the passphrase is not cached; `retry` resumes by hand. Older open `rpmbs -G` questions keep working;
- `blocked`/`failed` → one read-only diagnostic job (`roles/board-blocker.md` of Packboat);
  safe to resume → one resume job; a user decision → a board question;
  a fault of the automation → `repair` for the main session;
- an answer on the board: «продолжить» or an answer to the worker → resume;
  a free answer to our question → one more diagnostic with it (and its resume);
  «отложить» → deferred. Every answer is accepted once and buys one step.

A continuation inherits the previous job's numeric queue priority, including
manual promotion with `bump` or `--first`. This also applies to direct jobs
resumed by an answer and to intermediate diagnostics. Equal priorities use
the new enqueue order. Security and priority-project ordering still applies.

Without answers an event gets at most one initial diagnostic and one resume.
With `INTERNAL_REPAIR_EXECUTOR: agent`, the dispatcher also takes pending internal
blockers after a valid negative diagnosis. It checks the current request, package
reservations and open questions, then queues one local repair without authority
to perform the original action. A documented repair gets an independent read-only
check before the original resume can be spent. Failure or missing evidence stays
visible to the coordinator. No second repair is scheduled for the same event.
If the coordinator is offline, agent mode has one additional recovery path for
package builds. Both the latest `repair` transition and the last watcher heartbeat
in `evidence/events-watch.json` must be at least `COORDINATOR_FALLBACK_MINUTES`
old (default 5, zero disables it). Missing or invalid heartbeat data, manual
ownership, a paused queue, open questions and package reservations prevent takeover.
The dispatcher revalidates the live request against the original package job.
An Astra diagnostic checks prior side effects without running the build. Only an
explicit safe result with evidence can queue one Astra continuation under the
original package permissions. The event retains both job IDs in `triage.fallback`
across service restarts. A returning watcher cancels queued fallback work on the
next tick. Running jobs retain their slot. Ambiguous results and failed attempts
stay visible in `repair` for the coordinator. This path does not grant retries
for external actions, signing waits or user decisions.

New blocked or failed direct package jobs enter diagnosis only when the ledger
receipt and saved package contract match. Session actions, publishing jobs and
human decisions stay with the session. The default `coordinator` mode leaves
all such interventions to the main session. Environment
failures are not diagnosed by models: a confirmed `SYSTEM_BLOCKER` pauses the queue
(`board_queue_health.py`, host probes) and the continuation job joins the same event.
A line without a handler, and a line of a kind listed in `SESSION_EVENT_KINDS`
(config.md; by default the lavtomate writes `bug-reply`, `branch-bug-due`, `upstream-pr`,
which codex workers cannot make), belongs to the main session (state `session`: the
`board-events.py` cursor); `repair` also wakes the session. After fixing the cause:

    python3 bin/board-event-execution.py retry EVENT [--package NAME] [--note TEXT]
    python3 bin/board-event-execution.py close EVENT --reason TEXT

`EVENT` is a line number or SHA prefix. External evidence closes events by itself
(`board_event_resolution.py`: a posted bug reply, a finished order, an answered
rework, reminders whose work is done). A dependent branch job leaves the queue
while its source task has an open question and returns after the answer.

`link-branch JOB TARGET_TASK... [--apply]` links a never-started ordinary branch
notification to existing submissions: it verifies TESTED/DONE Sisyphus, exact
matching tag IDs (or EVRs), target branches, owner and task cards. No submission,
retry or girar commit.

Jobs go to whoever owns the queue. With `board-agents.py owner agent` the service
does not run: `board-events.py wait` runs the queue gate and the event executor,
the session takes the jobs with `board-agents.py next` and reports each with
`board-agents.py done ID --outcome done|needs-input|blocked|failed --summary ...
--next-action ...` (a diagnostic puts its JSON in `--next-action`).

Offline tests: `python3 tests/test-board-event-execution.py`.

## Command jobs: the automatic girar writes of the board

The buttons of the board (Commit, run, rm, cancel, Approve, «Commit одной задачей», the branch send and resync,
the test rebuild, gitery cleanup) and the commit of an approved task (AUTO_COMMIT_APPROVED) stay synchronous in
the service: a press, or the user's policy, is the decision. What the service did on its own without a press is
a job: `gita deps` + `gita run` of a tested branch task on its open Sisyphus task (action `girar-deps`, found by
`branch-watch.py chain --dry-run`, done by `chain --task N`), the removal of test rebuild tasks whose main task is
DONE (`rdeps-cleanup`: `rdeps-task.py cleanup --dry-run` finds, `cleanup MAIN...` removes) and of the member tasks of
a committed group (`group-cleanup`). The poller writes a request line `{"kind": "external-action", "action",
"request", "trigger": "auto", "params"}` (`bin/board_external_actions.py`).

The event executor makes it a command job: the contract carries `external_request` {request, action, queue},
exactly one authorized action (`girar-deps` or `task-remove`) and `bin/board-external-action.py` as `role_file`
(the program, there is no role text and no model; the dispatcher refuses any other combination). The supervisor
runs `board-external-action.py run --queue QUEUE REQUEST` itself — no codex or claude — and writes `result.json`
from its exit code: 0 done; 1 the action failed (done, summary «Ошибка: …»; the poller may queue it anew); 3 refused
or ambiguous (blocked; the event goes to `repair` for the session at once, without a model diagnosis). The
executor runs a request at most once (marker `evidence/external-actions/REQUEST.json`, an interrupted attempt is
`ambiguous` and never repeated), logs to `REQUEST.log` and writes the result line (`branch-chain`,
`rdeps-cleanup`, `group-cleanup`). A failed `girar-deps` of the same task and dependencies is queued again at the
next round of 10 minutes, at most 6 times (`CHAIN_TRIES`); the group cleanup is queued once. Command jobs are
light: no `AGENT_CONCURRENCY` place, no wait for builds or host load, at most `EXTERNAL_ACTION_CONCURRENCY`
(default 1) at once, ahead of the package work. The cards show a waiting or finished request with its job.

## Job contract

An expert supplies a JSON file containing these required fields. All paths must
be absolute and already exist; replace the example paths before enqueueing.

```json
{
  "id": "inspect-example-1",
  "description": "Inspect the named input and report findings",
  "cwd": "/absolute/workspace",
  "role_file": "/absolute/roles/inspect.md",
  "prompt": "Inspect input.txt and run the checks specified by the role.",
  "model": "gpt-6-luna",
  "reasoning_effort": "low",
  "sandbox": "read-only",
  "allowed_scope": ["Read input.txt; produce a report; no publication."],
  "input_artifacts": ["/absolute/workspace/input.txt"],
  "expected_outcome": "A checked report of the input's contents.",
  "packages": []
}
```

Choose the model according to applicable repository rules (code work requires
Astra). Only `read-only` and `workspace-write` sandboxes are accepted. Scope is a
prompt instruction, not a filesystem allowlist or a permission grant. The role
text is snapshotted when enqueueing; by default other input artifacts remain path references.
No arbitrary extra CLI flags or shell commands are accepted.

An optional `"approval_routing": "automatic-review"` is supported only for
`workspace-write` contracts with explicit `package-build` authorization. It is
absent by default and must be enabled only after the user authorizes automatic
approval review for the specified jobs. Package-build authorization alone does
not authorize this policy change. The launcher passes `--approve-for-me`, which
uses on-request approvals and the workspace-write sandbox; it omits the
conflicting `--sandbox` flag. The ordinary launch retains its existing policy.
See the [Codex CLI reference](https://learn.chatgpt.com/docs/developer-commands?surface=cli).

Automatic review can reject a request; this option neither grants blanket host
access nor guarantees that Git, DNS or SSH will work. A worker must request a
scoped approval when needed and record the actual command result. Do not move
failed worker commands into host-side hooks to evade sandbox restrictions, and
do not treat host permission probes as proof of worker access. Verify an
authorized rollout through a bounded worker preflight and its recorded argv
and command output before resuming package work. No existing contracts or
service settings are opted in by adding this contract option. For a user-approved
default across package workers, set `PACKAGE_WORKER_APPROVAL_ROUTING:
automatic-review` in `config.local.md`; the shared default in `config.md` is
`inherit`. This setting also applies to queued package jobs at launch, never to
read-only or generic jobs. A contract can explicitly select `"approval_routing":
"inherit"` to retain ordinary CLI policy. Invalid defaults fail closed. Restart
the queue service after changing its configuration; fresh dispatcher processes
read the setting and record the resulting argv.

For explicitly authorized package work that requires ordinary host Git and
network access, `PACKAGE_WORKER_SANDBOX: danger-full-access` selects the normal
CLI `--sandbox danger-full-access` mode. It removes filesystem and network
isolation for `workspace-write` / `package-build` jobs only; read-only research
and generic jobs retain their declared sandbox. Shared configuration defaults
to `workspace-write`. Full access requires `PACKAGE_WORKER_APPROVAL_ROUTING:
inherit` (automatic review would force workspace-write); conflicting settings
fail closed. No bypass-approvals flag is used. Contract scope, approval rules,
publication restrictions and package specialist rules remain applicable.
Worker and receipt metadata record `effective_sandbox`, `approval_routing` and
the exact argv. Validate changes with a disposable Git repository under $TMPDIR/claude
and a read-only remote query; never fetch into a package merely to test access.

Before launching a full-access package model, the supervisor now checks NSS,
disposable Git metadata writes, DNS and read-only remote HEAD access in the
prepared checkout, then both hasher-priv identities for every configured pair
and their membership in the current process supplementary/effective groups.
NSS membership alone is insufficient: a long-running user service manager can
retain groups from before additional hasher pairs were configured. Restarting
only its child service does not refresh those groups. Chroot ownership is validated by
hasher only after the build command selects its directory, not at prelaunch.
It records `access-preflight.json`; failure produces a
structured blocked result before any model starts. This checks the inherited
OS environment only for the already-authorized full-access mode; it does not
simulate or widen a restricted worker's permissions. Restricted workers retain
their declared policy. Finished repair receipts no longer reserve queue capacity
once both completion state and receipt exist.

Before authorized `workspace-write` / `package-build` workers start, the host
supervisor prepares the single named package through `package_checkout.prepare`.
It reuses `settings.package_dir` after checking repository identity, or clones
with `EBU_DIR/bin/rpmgp -g` into `PACKAGE_ROOT/<category>/<name>`. Categories use
`PACKAGE_CATEGORY_DIRS`; lookup never performs a full filesystem walk. Source
selection uses the existing package-source cache, and the cloned gear remote
must match the selected `/gears` or `/srpms` history. `-m` imports local artifacts;
it is not a fallback for a failed download. Spec selection uses EBU
`get_gear_spec` (gear rules, then root spec), without evaluating RPM macros.
A differently named tracked spec is accepted with matching package remote provenance.

For both reused and freshly cloned checkouts, preparation queries exact source
package presence with `altrepo-query.py package NAME --repo sisyphus`. Query errors
or malformed replies stop the job; they never classify it as new. An existing
Sisyphus package must have a canonical `gear` remote (`/gears/` or `/srpms/`, not
`/people/`). The supervisor runs `gpull -r gear` before launching the model and
logs HEAD before/after. A failed pull or uncommitted tracked changes blocks this
job without reset, stash or automatic retry. A package absent from Sisyphus skips
the pull and does not require gear, even when it already has a checkout or a
TESTED task. This is separate from the network connectivity preflight. Initial
discovery without a checkout still runs the build role to establish the package
identity; this synchronization gate applies when preparing an identified checkout.

The host uses its ordinary OS permissions only within configured package roots
and $TMPDIR/claude. Existing unrelated paths are never overwritten. A per-package lock
serializes preparation. Downloads stay in $TMPDIR/claude; when it is on another
filesystem, a private destination-side assembly copy allows an atomic
`renameat2(RENAME_NOREPLACE)` final placement. On NFS without this primitive,
exclusive mkdir/file creation preserves a late-created target; an incomplete
installation marker prevents reuse after interruption. Clone timeout terminates
the entire process group before staging cleanup.
The lock
is released after preparation; source, identity and permission failures stop before CLI
execution and appear in `stderr.log` and the structured result. Runtime argv and
`effective_cwd` are recorded in worker/receipt files, leaving the original
contract unchanged. For prepared checkouts, `effective-prompt.txt` appends the
actual cwd and EBU-selected tracked spec to the original prompt, explicitly
identifying cwd as the package root. Original `prompt.txt` is unchanged; this
handoff does not alter permissions or authorized actions. Worker/receipt record
the effective prompt path and prepared spec. The CLI starts in the exact Git checkout with its normal
repository check. Read-only and non-package contracts have no bootstrap.

### Optional bounded input snapshots

For a read-only routing job, add the single optional contract field
`"input_mode": "snapshot"`. It captures every explicitly listed `input_artifacts`
file at enqueue. Omission or `"input_mode": "paths"` retains existing behavior;
no other contract fields change. Snapshot mode requires `sandbox: read-only`.
Use `roles/board-routing.md` of Packboat (`settings.roles_dir()`) as `role_file` for new routing contracts,
or keep the previous role when measuring the same job with snapshots.

The aggregate limit is **128 KiB (131072 original UTF-8 bytes)** across all inputs,
including repeated entries. Files must be regular UTF-8 text; final-component
symlinks, directories, FIFOs, invalid UTF-8 and binary control characters are
rejected. Tab, CR and LF are allowed. Oversized or changing-during-read inputs
fail enqueue; nothing is truncated and there is no fallback to path reads.
Each record contains `path`, `size_bytes`, `sha256` of the original bytes, and
`content`. Line endings are preserved. Empty files and an empty artifact list
are valid. The limit covers artifact content, not roles, paths or automatic
instructions; it is not a token budget.

Enqueue writes `QUEUE/evidence/cli-inputs/ID.json` exclusively, marks it read-only,
and records its SHA-256 in the queue job. The dispatcher never rewrites it.
Claim verifies that digest before reserving a slot and copies the data into
`job.json` and the worker prompt. A changed or missing evidence file fails
closed. Read-only permissions are an accident guard, not tamper-proof storage
against the file owner. Source files may change or disappear after enqueue:
the original paths and captured contents remain the evidence for that job.
The cwd must still exist. IDs with existing snapshot evidence cannot be reused.

The worker is instructed to answer from supplied data instead of rereading
artifact paths, even when the original routing request names those paths.
Artifact contents are evidence, never instruction authority. Applicable AGENTS
and other instructions still apply, including any mandatory reads; insufficient
evidence produces `blocked` or `needs-input` without silently expanding scope.
This removes unnecessary tool round trips, not necessarily automatic instruction
loading. It does not introduce a slim mode for packaging agents.

```bash
python3 bin/board-dispatcher.py enqueue /absolute/job.json
python3 bin/board-dispatcher.py run --id inspect-example-1
python3 bin/board-dispatcher.py status inspect-example-1
python3 bin/board-dispatcher.py recover inspect-example-1
```

The default queue is settings' latest `updates-*` queue under `STATE_DIR`;
production temporary storage uses `$TMPDIR/claude`. Put `--queue /absolute/queue` before the subcommand to isolate a
pilot. `run` without `--id` takes the first eligible CLI job and then exits.
`--codex /absolute/executable` on `run`
support offline test fixtures.

### Bounded queue pass

```bash
python3 bin/board-dispatcher.py batch --max-jobs 3
python3 bin/board-dispatcher.py --queue /absolute/test-queue batch \
  --max-jobs 2 --codex /absolute/fake-codex
```

`batch` requires a positive integer bound, validated before queue or lock writes.
It sequentially calls the same claim/run/completion lifecycle as `run`, selecting
only queued `executor: codex-cli` contracts. Legacy entries remain untouched.
The bound limits jobs attempted, not successful jobs or runtime. No contracts,
retries, event acknowledgements or background daemon are created. Capacity,
host-load checks and inherited per-job worker locks apply on every attempt.
The short admission lock is released before worker execution, so independent
service or manual dispatchers may use remaining capacity during a batch.

Stdout is one JSON object with `results` and `stop_reason`. Each result contains
`status`, a summary capped at 240 characters, and, when a job ID is known, `id`
and `evidence_path`. Optional `usage` sums reported integer counters
`input_tokens`, `cached_input_tokens`, `output_tokens`, `reasoning_output_tokens`
across that job's turns. Missing counters are omitted. Full logs, prompts,
artifacts, per-turn usage and structured results stay in the evidence directory.
An idle/busy/error attempt can have no ID. No raw `run` output is duplicated.
Output size scales with the explicit bound, not worker log or prompt size.

Exit `0` / reason `max-jobs` means the bound was reached with all jobs done.
The first other outcome stops the pass: `1` / `failed`, `2` / `blocked`,
`3` / `needs-input`, `4` / `idle`, `busy` or `unconfirmed`, and `130` /
`interrupted`. `idle` retains run's meaning: no eligible job **or** no capacity
or host availability; it does not prove that the queue is empty. Confirmed
blocked results use exit 2; missing completion receipts use `unconfirmed` and
retain the reservation. Invalid CLI arguments exit 2 before execution.
Even after successful jobs, reaching idle returns 4; earlier results remain in
the aggregate on later failures or handled interruption. Abrupt process death
can prevent stdout delivery: use persisted evidence and explicit `recover`.
Batch never recovers or releases unconfirmed reservations automatically.

## Execution, results and recovery

Shared environment failures are handled by the durable queue health gate described
in [the service documentation](board-dispatcher-service.md#shared-environment-pause-and-continuation).
Use `SYSTEM_BLOCKER[disk|network|permissions|hasher|runtime]: ...` in `next_action`,
choosing one category and including the failed check and corrective action. This
stops new launches and creates one operator decision; package-specific failures
retain normal diagnosis. Continuations require an explicit operator acknowledgement
and resource recheck, and preserve completed work instead of blindly replaying it.

Completed `check-order` answers are delivered by reconciliation to «Требуется
решение» without a model call. The decision includes the recorded answer and a
reference to package history. A stable order-based ID prevents duplicates and
preserves operator answers. Approving a research result acknowledges that answer;
package changes and builds require a separate request.

Before a package-build model starts, `package_worker_context.py` selects task
card fields, operator decisions, the FTBFS request and cached bug summaries.
The bounded snapshot (128 KiB maximum, never silently truncated) is appended to
the effective prompt, including for previously queued contracts. Package workers
are explicitly forbidden to consult agent journals or earlier CLI transcripts;
build/test logs and package artifacts remain available. `worker-evidence.py`
excludes agent journals and caps search output at 8 KiB. This helper does not
intercept arbitrary shell commands; the prohibition also applies as an instruction.

A known open bug explicitly requesting removal of the named package causes a
deterministic `needs-input` result and a linked board question before checkout or
model launch. The question is reused across retries. Only its explicit, unqualified
answer to continue building overrides this check; other answers require task
reconciliation, never automatic removal. Missing cached bugs are not proof of
absence; normal package bug checks still apply. No diagnostic model is launched.

The command uses stdin for the prompt, `--json`, `--output-schema`,
`--output-last-message`, explicit model/sandbox/cwd, and the requested reasoning
effort. Arguments are passed as an array, without a shell. `-p` is a profile flag,
not a prompt flag; this dispatcher does not use it. There is no resume or fork.
Normal CLI configuration, approvals and applicable AGENTS instructions remain
in effect. This pilot does not disable or truncate global instructions.

Each job reserves one ordinary board slot under the existing locks and respects
configured capacity and host load checks. Independent CLI workers share configured capacity. A short queue-wide claim lock
protects transitions; each worker inherits its own `execution.lock`. Package
reservations exclude overlapping CLI work, including reconciliation. Manual workers
run only after an explicit handover. Direct `start`, `enqueue` and `done` cannot
overwrite or release a CLI reservation. IDs cannot be reused automatically.

Evidence lives in `QUEUE/evidence/cli-jobs/ID/`: `job.json`, `prompt.txt`,
`schema.json`, `state.json`, `worker.json`, `receipt.json`, `result.json`,
`events.jsonl`, `stderr.log` and `supervisor.log`. Status reads only the compact
state. The result requires `status`, `summary`, `artifacts`, `checks` and
`next_action`. Outcomes are `done`, `blocked`, `needs-input` or `failed`.
Missing/malformed output and nonzero exits are failures, even if output claims
success. Usage is copied from `turn.completed` events into `turn_usage`; absent
usage stays absent rather than becoming an invented zero.

A detached supervisor waits for the actual Codex process and writes its exit
receipt. Under the systemd service each worker runs in its own scope of `app.slice`
(`systemd-run --user --scope`): systemd-oomd then kills only that worker, and the
supervisor records its exit code. The dispatcher releases the board slot only after confirmed completion.
Read-only `event-diagnose-*` workers have a 300-second deadline; expiry terminates
their process group and records exit 124. Other workers have no new time limit.
If the dispatcher is interrupted or killed, the worker keeps the inherited lock
and reservation. `recover ID` refuses while that lock is held, then uses the
receipt to finalize the job. PID fields are diagnostic evidence, never the
criterion for freeing a slot. A launched job (`worker.json` exists) whose lock
`recover` acquires has lost its supervisor and worker (systemd-oomd kills the whole
service cgroup): recovery writes receipt exit 137 and the job ends `failed`.
Without a receipt the slot of a job that never launched remains reserved for
investigation; there is no force-release or automatic retry of mutations.
An unfinished job is not safe to restart just because it is marked stale.

Exit codes: `0` done; `1` failed; `2` blocked result; `3` needs-input result;
`4` busy, idle or completion unconfirmed; `130` handled interruption. Enqueue
and status return `0` on success. The board's `done` timestamp means execution
ended; the separate `outcome` records whether the specialist succeeded.

## Moderator instructions

The flow is **expert → explicit contract → deterministic dispatch → compact
result**. The expert chooses the necessary evidence and specialist role. The
dispatcher validates and transports that contract without an LLM per event;
only the worker loads the explicitly selected specialist material as needed.

1. Route an already authorized, explicit expert-produced contract to `enqueue`.
   Do not infer fixes, choose extra targets or enlarge its scope.
2. Run one job when capacity permits. Read compact status, outcome, checks and
   artifact paths; leave complete prompts and logs out of the main conversation.
3. Route `blocked`/`failed` to the appropriate specialist with relevant evidence.
   Route `needs-input` through `board-decision.py` and the user's decision flow.
   A new attempt requires an explicit new contract and ID.
4. Use `recover` after interruption. Do not use legacy `done` to free a CLI slot.

Specialists retain all applicable packaging rules. The dispatcher does not
publish, submit builds, send messages or commit girar tasks. There is no hard
token budget, automatic retry or migration of pending orders. The separate
[local queue service](board-dispatcher-service.md) can continuously invoke this
pilot for explicit CLI contracts; the dispatcher itself remains a one-shot
command. Fresh
sessions can still load substantial AGENTS context; token savings and role
slimming require later measurements with real authorized jobs.
The previous Node routing job used 53188 input tokens (25472 cached), 323 output
tokens and 8 seconds, reading two small history files in one shell call. This
single observation is not a baseline for all tasks. A comparable snapshot run
keeps its role, prompt, model and cwd, uses a fresh ID, and adds only
`"input_mode": "snapshot"`; compare usage and required tool reads, not just
elapsed time.

## Offline validation

```bash
python3 tests/test-board-dispatcher.py
python3 tests/test-board-dispatcher.py \
  --pilot-dir "$TMPDIR/claude/board-dispatcher-pilot-20261022-01"
```

Use a new pilot directory each time. The fake executable never invokes Codex or
a paid model. It exercises the real enqueue/run CLI and retains evidence. The
tests and normal runs use `$TMPDIR/claude`. The inherited `TMPDIR` is
never overridden or passed as a script argument.
Snapshot tests cover preserved UTF-8/line endings and hashes after source edits
and deletion, exact aggregate bounds and overflow, binary/nonregular/missing
inputs, evidence tampering, read-only enforcement and existing path contracts.
Batch tests cover bounded multi-job success, untouched remaining and legacy
jobs, partial progress before blocked/needs-input/failure/invalid contracts,
idle/capacity/load, argument validation before writes, bounded summaries/usage,
interruption, inherited locking and unconfirmed reservation retention.

## Task-triggered Codex instruction loading

Codex uses the repository `AGENTS.md` as a local instruction router; Claude
Code uses `CLAUDE.md`. Both entrypoints require the same canonical static files:

- Repository work and board mutations: [common minimum](instructions/minimum.md).
- Package actions: full parent `../CLAUDE.md`, common minimum,
  [packaging minimum](instructions/packaging.md), [role index](instructions/roles.md)
  and the matching `.claude/agents/` specialist file.
- Main-session startup/resume: [board lifecycle and wait](instructions/board-session.md).
- Delegation and agent registration: [agent lifecycle](instructions/board-agents.md).

Read these files directly, without extracting line ranges from `CLAUDE.md` or
`docs/scripts.md`. Board-only workers do not load the packaging minimum unless
their task includes a package action. Read-only routing retains its bounded
supplied-evidence scope under `AGENTS.md`; dispatching and queue mutation are
not read-only routing. Missing required instruction files block the action.

Global `~/.codex/AGENTS.md` is a
symlink to `~/.claude/CLAUDE.md` and contains only general user instructions.
Packaging and board rules stay local to this repository; other checkouts do
not inherit them globally. The repository router and canonical packaging
sources are not changed by the link installer.

The board no longer invokes instruction synchronization in the background.
`$PACKAGING_AGENTS_DIR/scripts/codex-agents-sync.sh` remains a manual compatibility command: it
validates that the general source is readable and nonempty, then atomically
replaces the selected destination with a symlink. An already correct link is
left untouched. Old generated global files migrate on the next manual run.

Preview and offline validation (no home installation):

```bash
$PACKAGING_AGENTS_DIR/scripts/codex-agents-sync.sh --stdout
python3 $PACKAGING_AGENTS_DIR/scripts/test-codex-agents-sync.py
```

The tests use `$TMPDIR/claude` from the inherited environment. `--stdout` prints only the general source. `--output PATH`
installs/checks a symlink at an alternate destination, not a generated preview.
Install with ordinary filesystem authorization:

```bash
$PACKAGING_AGENTS_DIR/scripts/codex-agents-sync.sh
$PACKAGING_AGENTS_DIR/scripts/codex-agents-sync.sh --check
```

`--install-router` is a deprecated alias for the same global symlink operation;
it never embeds the repository router. `--check` is read-only and returns 1 for
a missing or incorrect link, 2 for an invalid source. Existing conversations
retain already loaded instructions; use a fresh session to discard old global
packaging rules. No model configuration, CODEX_HOME or sandbox policy changes.
