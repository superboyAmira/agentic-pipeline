# Continuation and operator guide

Use the same external home and profile as the original task. The `ap` and
`mutate` helpers are defined in SKILL.md. Commands here use illustrative
identities. Always substitute actual verified values.

## Workspace reservation

A clean, free checkout on the selected base may be reused. Confirm its
branch and SHA. The CLI locks allocation for `new` and `bind`. Treat earlier
listings as advisory and recheck reservations after a conflict.
Dependent work requires `new --dependent --base REF --integration CHOICE`.
For shared resources use matching `--resource NAME` and authorized
`--allow-resource NAME`. Never grant a resource just to bypass a collision.

When `new` returns `awaiting_bind`, inspect `host_action` and the proposal in
`ap recovery "$id"`. Save a checkpoint with task, owner, generation, base
and next action. For a new verified request call native `t3_worktree_handoff`
with the returned args exactly, **last in the turn**. Keep setup disabled.
Do not create a worktree in the shell or copy dirty changes. On continuation
check the absolute checkout root from trusted T3 thread context, common Git
directory, clean state, branch, HEAD, base SHA and origin behavior against
the proposal. With the live owner run `mutate bind "$host_workspace"`.
Stop if already in another worktree, the host changed
the base, evidence is ambiguous or the recorded workspace is missing.
Inspect any previous handoff before acting. Never blindly repeat a host call.

## Checkpoints

Before long waits renew the lease. Save milestones with
`mutate checkpoint --note "$state" --next-action "$next"`. Record goal,
constraints, decisions, current step, accepted work, attempts, inspected
changes, last full verification, risks and exact next action. Never capture
unexplained edits as approved. For the first inspected parent edit use
`mutate checkpoint --edit --note "$state" --next-action "$next"` while idle,
before another transition captures the delta. For context guidance use
`ap next "$id" --window "$window" --context "$context"` only with explicit
permission. The ephemeral JSON fields are `source` (t3), `consent` (true),
`session` (current thread ID), `model` (gpt-6.3-astra), `window`, `used`
(integer counts) and `at` (Unix seconds within the last minute). Use actual
host values. Summarize at 60%, prepare at 75%, checkpoint at 85% and use
`--pre-compaction` by 90% or before compaction, whichever comes first.
Stop new dispatches and reconcile active work before compaction. Honor tighter
limits. If occupancy is unavailable checkpoint at each transition and before
a context-heavy operation. Context percentages are operational thresholds,
never billable usage. For an intentional stop use `mutate pause --reason "$why"`
or `mutate handoff --target "$next_owner" --reason "$why"`. Both retain
the reservation. Only the designated recipient can resume a handoff.

## Permanent abandonment

Only after an explicit user decision to end the task permanently, verify
all host operations have stopped. As the live owner confirm across all runs
that agents are idle, no results await disposition and no checks are running.
Resolve any uncertainty first. Then run
`mutate abandon --reason "$why" --confirm-stopped`. This terminal action
releases reservations, including while awaiting bind. It leaves findings,
source, worktrees and artifacts intact. Inspect abandoned tasks with
`ap status "$id"`. They cannot resume. Use `pause` for a temporary stop.

## Fresh chat

For "resume the invoice task in WORK", start read-only even after a crash.

```bash
ap() { "$HOME/.local/bin/agentic-pipeline" --profile WORK "$@"; }
ap tasks --search invoice
ap resume --search invoice
ap recover AL-007
ap status AL-007
ap requirements AL-007
ap history AL-007
ap recovery AL-007
ap stage-report AL-007
ap agents AL-007
ap artifact AL-007
```

`resume` without takeover options and `recover` are discovery commands.
Disambiguate by project, branch, goal and ID. Use `tasks --all` for completed
or abandoned work. Before edits or delegation, independently verify that
the current T3 thread's absolute checkout root matches the bound workspace.
If unknown or wrong, stop and continue in the correct existing checkout.
Changing shell directories or copying the registry path cannot establish
the host workspace. Check the full requirements and their integrity as in
SKILL.md before relying on a checkpoint, decisions, plans or named artifacts.
Inspect `findings` for open or confirmed issues and `pending_results` for
terminal attempts awaiting disposition. Both are bounded samples. Refresh
after resolving entries and honor `more`. Never use a truncated ID.
Follow both `jobs.next_offset` and `running_checks.next_offset` with
`ap recovery AL-007 --job-offset N` until both lists are exhausted. The
same offset pages both lists. Compare the actual source, staged changes and
untracked files with recorded state. Do not bind a substitute workspace,
reconstruct a missing plan silently or restart completed work.

This example assumes a paused generation 3, unchanged files, no unresolved
jobs and no running checks. Verify permission for the new session and claim
it once. For a handoff use the exact designated owner. Set `thread_id` and
`environment_id` to the actual T3 IDs of the **new parent session**. Missing
identity can leave parent usage unknown and block dispatch under hard token
budgets. Never copy the previous parent's or a child's IDs.

```bash
ap resume AL-007 --owner next-parent --generation 3 \
  --thread-id "$thread_id" --environment-id "$environment_id"
```

For an interrupted owner, first prove the **specific previous run** stopped
using host or independent operator evidence. TTL, silence and an idle chat
are insufficient. Confirm old verification processes and writers are stopped.
Check T3 notifications and authorized host records. `task_status` may be
limited to tasks the original caller launched. Use an available authoritative
lookup by clientRequestId or correlate the exact host receipt and run.
A fresh thread may lack access. A missing receipt after reservation can mean
the launch succeeded. Without conclusive evidence, leave the reservation
blocked and report which IDs and evidence are missing. Never redispatch,
invent a host identity or treat a missing lookup as proof of non-dispatch.

On active packet steps inspect `ap review-next "$id"` and compare `active`
and `unresolved` with the host and recovery records. A failed `review-batch`
can leave earlier reservations committed. Capture stdout even on exit 1.
Reconcile those IDs before preparing more work. For verified delivery use
the original [review-ingest phases](roles.md#verified-packet-delivery).
Use the reserved `review_packet_v1.transport_v2` even if adapter support
has changed. Compact READY returns only setup at reservation. A missing
`launch` there is expected. Preserve native prefixes and all page text in
memory for proof. Never edit a reply to correct a packet ID.
Record every correlated setup settlement, even a reply other than `READY`.
If activity is unavailable, submit only `receipt` and `arguments` with
`--phase setup`. The command records identities and usage but returns an
error. Rejected proof cannot later authorize a send. For a clean pending
setup, an exact replay rechecks time, task usage and the remaining review
reservation without charging twice. If metering elsewhere was incomplete,
refresh it and replay the setup before sending. Only a successful setup
returns `send`. Running ingestion uses the saved setup.
Correlate setup and send with T3 before acting. If the host confirms the
review was never sent, `not_dispatched` preserves setup usage. Missing
counters remain unknown. Never reuse another child, clear its role with
`freshContext`, invent submission proof or replay terminal activity.
On takeover obtain fresh reviews against new verification and indexes.

Follow T3 completion wakes without polling. `cancel_requested` acknowledges
only a request. Keep the job outstanding. On continuation, if a notification
is missing but T3 confirms the delegated work has settled, check for an
existing receipt first. Consume the outstanding terminal result once via
`task_status` if authorized. Match the reserved request, task, thread and
run, verify native settlement and reconcile the receipt and any effects
before disposition or replacement. For a [dedicated review child](roles.md#review-packets)
use the actual review task and run. A terminal `READY` proves only
initialization. Never resend a packet to resolve uncertain delivery.
For [legacy marked external reviews](roles.md#truncated-external-review) check
the original running delivery binding and the complete terminal activity
before settlement. Never add a missing binding after the fact, replay
scoped terminal evidence or adopt reads across generations. Settle
uncertain completed work as partial without proof and reconcile normally.

Example for a stopped run, one confirmed child completion, one independently
confirmed stopped check and inspected edits. Use only the flags that apply.

```bash
ap resume AL-007 --owner next-parent --generation 3 \
  --thread-id "$thread_id" --environment-id "$environment_id" \
  --stopped '{"owner":"old-parent","run_id":"old-run","status":"stopped","source":"operator confirmed termination"}' \
  --jobs '[{"request_id":"pipeline:abc","clientRequestId":"pipeline:abc","taskId":"native-id","childThreadId":"native-thread","childRunId":"native-run","status":"completed","workState":"result_available","hasPendingChildRuns":false,"source":"T3 terminal receipt"}]' \
  --checks '[{"verification_id":"ID","status":"stopped","source":"operator confirmed check process exited"}]' \
  --changes '{"fingerprint":"actual-current-fingerprint","source":"inspected diff and untracked files"}'
```

Build the `--jobs` array only from `jobs.entries` on every page of
`ap recovery "$id"`. Supply one proof with `source` and `status` per
unresolved, nonterminal `request_id`. Exclude `pending_results.entries`.
Those attempts are already terminal and need disposition after takeover
according to each entry's `action`.

Match all bound identities and include a known `environmentId`. A complete
native proof must itself include `clientRequestId` matching `request_id`,
`taskId`, `childThreadId` and a native run ID. Earlier receipts cannot fill
missing bindings. Non-null `runId`, `childRunId` and
`latestTerminalRunId` must agree with each other and the bound native run.

- Native receipts require `taskId`, explicit `status` (completed, failed or
  cancelled or interrupted), `workState=result_available` and `hasPendingChildRuns=false`.
  Apply the same settlement checks as terminal records in roles.md.
  An incomplete legacy proof may establish termination but cannot include
  `metrics`, native timing fields or the `observed` route. Interruption and
  settlement after a cancellation request always require complete proof.
- Keep independent operator proofs separate, without native settlement
  fields. Use `stopped` with the real `taskId` for proven termination, or
  `not_dispatched` only for positive proof that the pending launch was never
  sent. Omit task, child thread, environment and run IDs from that proof,
  including any IDs already recorded for READY setup. Neither proves completion.

For every entry in `running_checks` across all runs, supply exactly one
stopped proof in the same `--checks` array. Use only the three fields shown.
Owner and job proofs do not establish check termination. Takeover marks
these checks interrupted. Include the current fingerprint only when
changes differ from the checkpoint. If uncertain, stop. Use the new
generation and run returned by the CLI, never the old credentials.
Recheck per-task access and restore the helpers.

- Recheck `pending_results` after takeover. For `adopt_or_discard` inspect
  scope, actual execution and the settled host receipt as in roles.md, then use
  `printf '%s' "$terminal_json" | mutate receipt --adopt --request-id "$request"`.
  Inspect the result for problems. Explicitly discard unusable terminal
  attempts with reasons after checking their effects. Never replay accepted
  work. Host completion alone cannot approve an item.
- Only the live owner acknowledging a stopped check in its own run uses
  `mutate interrupt-check --verification-id "$check" --reason "$proof"`.
  Run fresh full verification after takeover. Inspect `stage-report` and,
  during step 4, `batch` before continuing the first unfinished obligation.
  A changed generation, stale proof or conflict requires renewed inspection.

## Interrupted groups

Inspect `ap execution "$id"`, `ap recovery "$id"` and `ap next "$id" --view diagnostic`.
Match the original group, mode, parent run, reason, attribution and submissions.
For each `unsent` request only the original live owner may begin submission.
An `ambiguous` request already has a send intent. Reconcile it before any
other launch. Never send it twice. For takeover, supply `--jobs` only for
the unresolved requests in `jobs.entries` across all groups and runs.
Include full native identities, settlement fields, source,
observed route, known metrics, timing and required changedFiles directly in
each job, without the receipt envelope or checkout. For isolated adoption
supply the matching checkout again in the typed receipt. A lost clean binding
cannot be reconstructed from the final patch. Inspect all failed and
invalidated attempts and resolve `unresolved_changes` before retrying.
Once you discard any original group member, discard the remaining stopped
members after inspection, even if the host reported success. Recheck
`pending_results` for previously adopted peers invalidated by the discard.
Resolve every disposition before previewing a new group. A discarded
scoped repair follows the same-item fixer retry procedure in workflow.md.
A pending cancellation remains live until positively settled.
`next.remaining.parallel` counts free slots. A confirmed interruption
releases the slot, but `unresolved_changes` still blocks dispatch until
you inspect the writer's changes and record a disposition.

After ownership and change reconciliation inspect isolated `integration.state`.
At `preflight` run `mutate integrate --group-id "$group"`. If preflight
failed and the patches are unusable, follow the [group rejection rules](workflow.md#isolated-group-recovery)
before any integration intent. After rejection check remaining retry
budget and preview a new group. Never resubmit the rejected requests.

At `base` or `applied` an intent already exists. Resume with
`mutate integrate --group-id "$group"` even if the parent still looks clean.
It validates the base or recognizes the exact applied tree and avoids
double application. Never reject a group after intent. At `intermediate`
stop and inspect the index, working copy, checks and preserved patches.
Never reset, overwrite or automatically reapply. For an already integrated
or settled shared group reverify after takeover and use `accept-group`
only with a fresh pass. A new preview is for subsequent work.

An isolated integration permission mode mismatch reports the recorded
child mode and the mode Git produced in scratch before any parent write.
Check whether a private output `umask` also affected the CLI. For example,
`0077` can produce `0600` where the child recorded `0644`. Matching private
modes are valid. Preserve the original checkout permissions. Never widen
the mask or change file permissions to force a match. If the parent is
still at the exact base, retry the same group from its original creation
environment with private output setup confined to a separate subshell.
If the modes still differ, stop and inspect both environments.

## Historical identity repair

Transfer the native IDs exactly as described in roles.md. For large job
lists use stdin and include the other required evidence.

```bash
printf '%s' "$jobs_json" | ap resume "$id" --owner "$next_owner" --generation "$old_generation" \
  --thread-id "$thread_id" --environment-id "$environment_id" --jobs -
```

Never decode IDs from a thread link.
For a suspected historical live binding error, only with authorized local
metering, inspect the original dispatch and both completed host nodes using
`ap reconcile "$id" --request-id "$request"`. Compare the proposed IDs with
the exact settled native receipt. The live owner can then run
`printf '%s' "$terminal_json" | mutate repair --request-id "$request" --reason "$basis"`.
Supply a separate completed receipt after repair. For an atomic takeover
include `repair_reason` on the corresponding completed job proof. Inspect
the audit event and reverify. Never repair a typed receipt, infer missing
evidence, substitute tasks or reuse a retired identity.

## Local operations

- `ap doctor` checks registry integrity. `ap stats AL-007`, `ap agents AL-007`
  and `ap worktrees` are observations. `ap dashboard` writes an offline
  report outside the project. Only supply authentic thread links via
  `--thread-links` as a JSON map. `ap cleanup --dry-run` inventories only.
- `ap backup` copies SQLite alone. Artifacts and source changes need
  separate protection. Only with explicit consent use
  `mutate snapshot --opt-in` for Git-visible staged and unstaged patches
  and non-ignored UTF-8 untracked files. Ignored files and edits to tracked
  files marked assume-unchanged or skip-worktree can be missing even on
  success. Check `git ls-files --others --ignored --exclude-standard` and
  lowercase or `S` tags in `git ls-files -v`. Compare paths and edits with the stored
  artifact's `staged`, `unstaged` and `untracked` contents before relying
  on it. Report gaps and protect omitted work separately with authorization.
  Detected sensitive paths, secrets, binary data, symlinks, submodules or
  unmerged changes reject the snapshot. No automatic restore, deletion,
  worktree cleanup or transfer.
- `ap import "$repo"` quarantines legacy evidence without deleting originals.
  Inspect `ap imports list` and `ap imports show "$import_id"`. Reconcile
  manually. Imported state grants no ownership, approvals or execution.
- Offline comparison is separate from workflow eval mode. For trusted
  commands use `ap evals record case1 "$repo" --base HEAD --acceptance 'python3 -B -m unittest discover'`,
  `ap evals list`, `ap evals run case1 --label before`, then
  `ap evals run case1 --label after --candidate "$committed_descendant"`.
  Inspect `ap evals report --label after` and `ap evals compare before after`.
  Each run pins statically resolved acceptance scripts from the recorded
  base and rechecks them on the candidate, after repository verification
  and after acceptance. Treat input drift as an evaluation error.
  Runs use disposable clones. Isolation is insufficient for hostile code.
  An evaluation supplies evidence only and cannot approve production work.

For manual recovery keep an offline consistent copy of the matching
registry directory including its artifact inventory and bytes. Verify
integrity and every checksum before use. Recover project source separately.
Keep private backups outside Git. Never restore SQLite alone over a profile.

## Repeatable regressions

Run only authorized registered cases. A suite records its ordered manifest,
candidate SHAs and fresh attempt IDs before executing any check. Each
repetition uses a separate disposable checkout. With no `--case` it selects
all cases by name. Use unique labels, one to 100 repetitions and at most
1000 attempts. Use `--order reverse` to reverse each pass.

```bash
ap evals suite --label baseline-1 --case case1 --repetitions 2 --order listed
ap evals suite --label candidate-1 --case case1 --repetitions 2 --candidate "$committed_descendant"
ap evals report --label candidate-1
ap evals compare baseline-1 candidate-1
ap evals unresolved
```

Check manifest failures, measured attempts, missing outcomes and per-case
deltas. Exit 1 means no complete pass. Interruptions invalidate the series.
Never reuse partial results or resume a crash row. For an unresolved suite,
use the manifest ID. For a standalone attempt use its run ID. Independently
prove the exact runner and every descendant stopped. Verify the PID when
available. Only then supply a JSON object with matching `id`, `status` of
`stopped`, a nonsecret `source` reference and `childrenStopped` set to true.

```bash
ap evals recover "$run_id" --stopped "$stopped_json"
ap evals unresolved
```

Recovery marks unfinished work incomplete. It never removes unknown paths.
Inspect any remaining copies separately and rerun under a fresh label.

## Reading operational measurements

`ap stats "$id"` returns `operations` for the selected profile. The private
dashboard summarizes the same snapshot. Window bounds are Unix seconds
from creation to terminal finish or observation, including waits. Durations
are seconds. Ratios are fractions. Missing evidence, ambiguous intervals
crossing ownership boundaries and zero denominators give unknown values.

- First edit measures elapsed time to the first explicit changed-file
  receipt or inspected parent edit checkpoint. First green uses the first
  completed full pass event. Neither uses the start of a check or dispatch.
- Stage durations use completed steps within one run. Review overhead divides
  the sum for steps 5 through 8 by elapsed time. Utilization divides the
  union of settled child reservation-to-result intervals by elapsed time,
  per task and role. This measures occupied time including host waits.
- `operations.writers` and `reviewers` separate native wall time from
  reservation utilization. Inspect `agents[].timing` for native endpoints.
  Peak counts overlapping runs and overlap counts wall seconds with two
  or more active runs once, including triple overlap. Touching endpoints
  do not overlap. Missing intervals leave totals unknown. Compare measured
  versus expected, known usage, open reservations and running receipts.
  A running receipt is the last recorded observation, never a live poll.
  Permission waits are a separate union within run intervals.
- `operations.groups` records each Step 4 decision and writer metrics.
  `operations.phases` pairs local journal times within a run for isolated
  preparation (send intent through clean checkout binding), integration
  (intent through applied confirmation) and parent verification. These
  include controller time at journal resolution, excluding preflight
  before intent. Missing or interrupted pairs cannot prove duration.
- Retries count attempt numbers above one. Rework divides fixer attempts
  by all attempts. Reviewed findings count distinct findings with verdicts.
- Parent and role shares divide measured input plus output by the complete
  parent-plus-child total. Check measured runs and requests, model coverage,
  timed attempts, consumed and reserved amounts and unknown budget entries
  independently. A missing model cannot identify an executed route.
