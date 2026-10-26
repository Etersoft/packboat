# Single queue and CLI dispatcher

`scripts/board-dispatcher.py` runs one explicitly specified specialist job in a
fresh `codex exec` session. There is one queue, `agent-queue.json`, consumed by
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

## Automatic blocked-event diagnosis

Budget (`board_event_triage.py`): one model diagnostic per event without a human
answer (`MAX_DIAGNOSTICS`), counted by the `event-diagnose-<event>-*` job
directories, and at most one continuation started without a human answer
(`MAX_AUTOMATIC_RESUMES`; a known prelaunch repair is bounded by
`bootstrap_repairs` instead). When the budget is spent the event gets one
«Проверка исчерпана» question instead of another run. Each human answer, and each
explicit `recheck`, buys exactly one more diagnostic. Before the budget an FTBFS
event once went through 126 diagnostics.

Explicit `upstream-pr` requests have a dedicated handler. It binds authority to
the exact task/index, package, title, project and bug list on a `pr-requested`
card entry without an existing PR. The contract permits only the requested
upstream publication, not package releases or unrelated messages. Previously
unhandled requests can acquire this handler only if no worker ever started.
Publication still requires current upstream duplicate checks and normal approvals.

Live blocker diagnostics carry a validated `diagnostic_source` and use the
configured package runtime (`PACKAGE_WORKER_SANDBOX`), with inherited approvals.
They may write the shared cache required by read-only queries; they receive no
package-build or external-mutation authorization. General research and immutable
read-only snapshot jobs retain their original sandbox. Unresolved internal stops
follow the configured repair executor; the current coordinator mode leaves them
for the main session. Only a concrete
user decision becomes an operator question.
Dependent branch jobs leave the queue while their source task has an unanswered
question and return only after it is answered.

Branch transfers use `branch-send` contracts with a positive `prerequisite_task`.
They stay in the single queue until that Sisyphus task is TESTED/DONE, without
reserving an executor or preventing independent jobs from running. Security
events require an exact source card with CVE/GHSA evidence. Ordinary branch bug
transfers require the exact causally linked operator scope choice. Matching bug
and security notifications share one transfer; local task cards/history are part
of completion, while external messaging and girar commit remain forbidden.
The homepage excludes requests awaiting an operator decision from its task queue.

Recognized current UID/NSS, read-only filesystem, SSH resolution and hasher
configuration ownership failures
first enter deterministic package-runtime preflight, before model diagnosis or
repair. `board_runtime_preflight.py` revalidates the original completed attempt
and current request. Only the explicitly configured `danger-full-access` package
executor with inherited approval policy is supported; restrictive policies fail
closed without probing from a more privileged host context. The exact existing
checkout is validated before disposable Git metadata writes. Checks cover NSS,
mount flags, write/cleanup, configured SSH hostname resolution and read-only
remote HEAD access and hasher-priv identities. The configured base chroot is not
the selected build slot: its ownership cannot block unrelated jobs at prelaunch.
`rpmbsh` selects and locks a directory; `hsh` then validates that directory's
ownership and locks its user pair, waiting by default when the pair is busy.
No fetch, checkout bootstrap, chroot initialization or package build is performed.

Mixed shell output with standalone runtime errors and simple `gita acl show` or
`gita find` queries can also select preflight, even when the shell exits zero.
These are ambiguous candidates, not confirmed environment failures. Quoted
commands, here-document bodies, explicit historical trace reads and literal
error text do not supply this signal. The same authority and completion gates
apply; passing preflight still requires separate original-side-effect proof.

A blocked worker result naming `Read-only file system` and the exact
`effective_cwd/.git/FETCH_HEAD` recorded by its supervisor can also select the
same preflight when command evidence is missing. These bounded result/worker
reads identify an unverified claim only. Original completion, current request
and runtime authority gates still apply; even a passing probe must go through
separate side-effect reconciliation for this claim before any continuation.

The original receipt stores `triage.runtime_preflight` intent, job ID, attempt,
result and retry time. The existing queue supervises a script (no model), with
a 90-second process-group deadline and bounded individual commands. Missing
completion receipts never permit retries; finished failures back off to six
hours. A changed preflight script permits one fresh supervised attempt without
waiting for the old failure's backoff; its SHA-256 is saved with that attempt.
Unchanged scripts retain backoff, and missing completion receipts still prevent retry.
The internal contract marker `runtime_preflight` contains `source_job`,
`source_event` and `contract_sha256`; it grants no new authority. A passing probe
permits the existing guarded continuation only when the complete original trace
proves a small allowlist of read-only commands and current request validation
passes. Ambiguous attempts receive a scoped reconciliation owner through the
existing internal repair queue. That worker consumes passed probe evidence and
the exact original job, checks prior side effects and returns strict safety
evidence without repeating environment diagnostics or the original action.
Unavailable authority also receives an internal repair owner, with an explicit
prohibition on widening sandbox or approval configuration. Finished repair alone
is insufficient: strict evidence, current request validation and the existing
continuation guards remain mandatory. Existing user decisions remain intact.
Offline regression: `python3 scripts/test-board-runtime-preflight.py`.

The main session can reconcile an ambiguous completed attempt without another
diagnostic agent using `board-runtime-reconcile.py JOB --audit FILE` (preview),
then `--apply`. The audit supplies `source_job`, `source_event`, `probe_job`,
`safe_to_resume: true`, a concrete `reason`, a nonempty string list `evidence`,
and SHA-256 `trace_sha256`/`receipt_sha256` for the original attempt. Review the
actual commands and current package state before attesting. Validation binds
the audit to a successful scoped supervised probe and the current request.
Applying records evidence only; the dispatcher retains all continuation guards.

For a mistaken policy blocker after a concrete operator answer, the same command
accepts `kind: policy-correction`, the exact stored `answer`, and
`preflight_sha256` instead of `probe_job`. The main session reviews all original
commands and attests that continuation will not duplicate side effects. Validation
requires the completed attempt's successful launch preflight, unchanged trace
and receipt, an unchanged answer linked to this event and attempt, and a current
authorized request. Observed runtime failures reject this path. The dispatcher
consumes this reviewed correction once; an arbitrary answer alone cannot resume work.

Enabled event execution also inspects terminal blocked/failed package and bug
reply requests. `board_event_triage.py` stores its durable intent in the original
receipt and uses the existing dispatcher queue for one read-only diagnostic job
at a time. It creates no second queue or daemon. Exact completed rework answers
and superseded requests are reconciled first. Existing questions are reused only
with a causal event fingerprint or job reference, never just a package match.

The diagnostic role returns current checks, a concrete intervention and an
explicit safe-to-resume result. Missing evidence never permits retry. A verified
removed blocker permits at most one automatic continuation per original receipt;
subsequent attempts require a user answer. The known legacy spec-filename
bootstrap error permits one additional repair attempt only with a finished
supervisor receipt (exit 127, exact error, no child PID); its repair marker is
persisted, and EBU get_gear_spec now replaces the failing filename check.
Every continuation revalidates the
original request and retains immutable worker logs and `prior_attempts`.

Workers resolve routine obstacles within the authorized scope. A missing user
decision must become a board question before the worker returns `needs-input`,
with its question ID in `next_action` and exact `--source-event`/`--source-job`
links. A prose blocker alone is not a user handoff. The dispatcher adopts these
questions even during internal repair, preserving the previous diagnostic history.
Answers remain context for revalidation, never automatic retry permission.

Only concrete user decisions use «Требуется решение», with event and job
references. Diagnostics must name `intervention_owner: user` and `user_decision`
(`authorization`, `scope-choice`, or `private-input`). Unknown or malformed
results, missing evidence, current-request checks and worker environment failures
remain `internal-repair-pending` in the original receipt, with a durable repair
owner and next action. `board_internal_repair.py` assigns an Astra automation
repair through the existing CLI queue. Runtime failures share a repair ID by
category and relevant code/policy fingerprint. Failed repairs get one targeted
follow-up carrying the precise failed result; unchanged evidence thereafter is
checked without model calls, with backoff from five minutes to six hours.
Changed code, runtime policy or request/history evidence permits a new repair.
One-line history entries beginning `- Internal repair`, optionally followed by
`follow-up` or `expert`, and naming this event's recorded repair job are excluded
from that fingerprint: a repair's own progress report must not schedule itself
again. Other history changes still invalidate backoff; successful repairs still
enter fresh diagnosis through their result.
Finished repair means a fresh diagnostic, never proof permitting replay.
Receipt projection exposes owner, job, reason and next check for `/events`.
Recognized system branch events lacking handlers receive a shared handler repair;
this authorizes no branch sends. Repair stays within existing permissions.
«Указанное действие выполнено / сведения добавлены — продолжить
после проверки» authorizes a fresh diagnostic and, only after its successful
current-state checks, execution in the original scope. «Отложить это событие»
stops automatic processing of this receipt. Generic answers are diagnostic
context, never inferred retry authorization. Each attempt/answer has one durable
diagnostic ID; a finished diagnostic is never polled into another automatic run.
`board-decision.py add --if-absent --source-event SHA` makes crash recovery
idempotent without replacing an answered question. `/events` links the diagnosis
and the existing decision. This does not authorize girar commit, signing commands,
scope expansion, ACL bypass, or ambiguous external mutation retries.

Offline validation: `python3 scripts/test-board-event-triage.py` and
`python3 scripts/test-board-event-execution.py`.

Operator correction of stale blocker diagnostics uses the same receipt ledger:
`python3 scripts/board-event-execution.py recheck-blocker JOB_ID` inspects eligibility;
`--apply` removes only an unanswered managed question and schedules one fresh
read-only diagnostic. The previous diagnostic is retained in `diagnostic_history`.
This command never supplies a user answer or bypasses continuation checks. An
answered question is preserved, including an answer arriving during removal.
The same command can recheck an internal repair after a concrete fix; it still
performs fresh diagnosis and does not grant retry authority.

When the operator explicitly requests continuation after inspecting a completed
package attempt, add `--continue-after-check`. This validates current scope and
the completion receipt, then queues fresh runtime checks. It also accepts a
completed failure that has not yet received diagnostic triage. Checks enter the
same queue even if an executor is busy; dispatcher slot limits remain in force.
The event is shown as queued only while its concrete check job exists in that
queue. The original failed attempt remains unchanged in the audit trail.

`python3 scripts/board-event-execution.py internalize-blocker DECISION_ID...`
previews reclassification of explicitly selected unanswered causally linked questions;
`--note TEXT` attaches the concrete next internal repair step;
`--apply` closes only those questions and records `internal-repair-pending` on
their original receipts. It validates event/job links and preserves the complete
question in `triage.closed_decision` before removal under the board lock. Answered
questions are refused; unrelated questions are untouched. The operation is
idempotent after interruption and never schedules the original execution.
The enabled dispatcher subsequently assigns internal repair. Original evidence,
source event and diagnostics remain available in the execution ledger.

With `INTERNAL_REPAIR_EXECUTOR: agent`, internal stops automatically acquire a
repair worker with bounded retry/backoff. Diagnostics and repairs enter the queue
even when execution slots are busy; dispatcher capacity limits their launch. An
existing package reservation delays competing repair until that work finishes.
The event view tracks actual queued/running repair work without declaring the
original request complete. No new user acknowledgement is needed for this handoff.

With the selected `INTERNAL_REPAIR_EXECUTOR: coordinator`, the main agent first checks facts,
fixes the code or workflow, and resumes the authorized work. If a stopped request
requires a concrete user decision, it becomes a visible board question. Internal
checks and repairs remain assigned to the coordinator, without asking the user
to perform or confirm them. A question suspends related queued work until
answered. This grants no new permissions or authority to replay ambiguous actions.

A coordinator can reconcile a never-started ordinary branch notification with
existing submissions using `board-event-execution.py link-branch JOB TARGET_TASK...`
(preview), then `--apply`. It verifies TESTED/DONE Sisyphus, exact matching Git tag
IDs (or complete EVRs), target branches, owner and existing task cards for every
requested target. The notification becomes linked; failed target tasks remain
failed on their cards. This performs no submission, retry or girar commit.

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
Use `.claude/agents/board-routing.md` as `role_file` for new routing contracts,
or keep the previous role when measuring the same job with snapshots.

The aggregate limit is **32 KiB (32768 original UTF-8 bytes)** across all inputs,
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
python3 scripts/board-dispatcher.py enqueue /absolute/job.json
python3 scripts/board-dispatcher.py run --id inspect-example-1
python3 scripts/board-dispatcher.py status inspect-example-1
python3 scripts/board-dispatcher.py recover inspect-example-1
```

The default queue is settings' latest `updates-*` queue under `STATE_DIR`;
production temporary storage uses `$TMPDIR/claude`. Put `--queue /absolute/queue` before the subcommand to isolate a
pilot. `run` without `--id` takes the first eligible CLI job and then exits.
`--codex /absolute/executable` on `run`
support offline test fixtures.

### Bounded queue pass

```bash
python3 scripts/board-dispatcher.py batch --max-jobs 3
python3 scripts/board-dispatcher.py --queue /absolute/test-queue batch \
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
The bounded snapshot (32 KiB maximum, never silently truncated) is appended to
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
receipt. The dispatcher releases the board slot only after confirmed completion.
Read-only `event-diagnose-*` workers have a 300-second deadline; expiry terminates
their process group and records exit 124. Other workers have no new time limit.
If the dispatcher is interrupted or killed, the worker keeps the inherited lock
and reservation. `recover ID` refuses while that lock is held, then uses the
receipt to finalize the job. PID fields are diagnostic evidence, never the
criterion for freeing a slot. Without a receipt the slot remains reserved for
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
python3 scripts/test-board-dispatcher.py
python3 scripts/test-board-dispatcher.py \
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
`scripts/codex-agents-sync.sh` remains a manual compatibility command: it
validates that the general source is readable and nonempty, then atomically
replaces the selected destination with a symlink. An already correct link is
left untouched. Old generated global files migrate on the next manual run.

Preview and offline validation (no home installation):

```bash
scripts/codex-agents-sync.sh --stdout
python3 scripts/test-codex-agents-sync.py
```

The tests use `$TMPDIR/claude` from the inherited environment. `--stdout` prints only the general source. `--output PATH`
installs/checks a symlink at an alternate destination, not a generated preview.
Install with ordinary filesystem authorization:

```bash
scripts/codex-agents-sync.sh
scripts/codex-agents-sync.sh --check
```

`--install-router` is a deprecated alias for the same global symlink operation;
it never embeds the repository router. `--check` is read-only and returns 1 for
a missing or incorrect link, 2 for an invalid source. Existing conversations
retain already loaded instructions; use a fresh session to discard old global
packaging rules. No model configuration, CODEX_HOME or sandbox policy changes.

Runtime recovery: `recheck-blocker ORIGINAL_JOB... --repair-job PROBE_JOB --apply`
accepts only a completed successful scoped `runtime-permissions-probe-*` contract
and process receipt. It schedules fresh diagnosis, never original execution.
After initial repair, targeted follow-up and a high-effort Astra attempt fail,
unchanged evidence backs off without additional paid diagnosis. Cheap changed-evidence
checks continue and changed code/request evidence invalidates the old backoff;
original actions are never blind-retried. Runtime request validation ignores scheduling
reservations, while actual enqueue/claim retains them. A root-to-checkout cwd change
requires matching recorded worker and completion-receipt cwd and argv. Passing
access checks alone never proves an ambiguous original mutation safe to repeat.
