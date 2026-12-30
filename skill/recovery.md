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
unexplained edits as approved. At 70% of available context checkpoint and
reduce reads. At 85% or before compaction, whichever comes first, stop new
dispatches, reconcile active work and use `--pre-compaction`. Honor tighter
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
it once. For a handoff use the exact designated owner.

```bash
ap resume AL-007 --owner next-parent --generation 3
```

For an interrupted owner, first prove the **specific previous run** stopped
using host or independent operator evidence. TTL, silence and an idle chat
are insufficient. Confirm old verification processes and writers are stopped.
Check T3 notifications and authorized host records. `task_status` may be
limited to tasks the original caller launched. Use an available authoritative
lookup by clientRequestId or correlate the exact host receipt and run.
A fresh thread may lack access. A missing receipt after `dispatch` can mean
the launch succeeded. Without conclusive evidence, leave the reservation
blocked and report which IDs and evidence are missing. Never redispatch,
invent a host identity or treat a missing lookup as proof of non-dispatch.

Example for a stopped run, one confirmed child completion, one independently
confirmed stopped check and inspected edits. Use only the flags that apply.

```bash
ap resume AL-007 --owner next-parent --generation 3 \
  --stopped '{"owner":"old-parent","run_id":"old-run","status":"stopped","source":"operator confirmed termination"}' \
  --jobs '[{"request_id":"pipeline:abc","taskId":"native-id","childRunId":"native-run","status":"completed","workState":"result_available","hasPendingChildRuns":false,"source":"T3 terminal receipt"}]' \
  --checks '[{"verification_id":"ID","status":"stopped","source":"operator confirmed check process exited"}]' \
  --changes '{"fingerprint":"actual-current-fingerprint","source":"inspected diff and untracked files"}'
```

Supply exactly one `--jobs` proof per unresolved `request_id`, with `source`
and `status`. Match `clientRequestId` and all bound identities. Include known
`childThreadId` and `environmentId`. Non-null `runId`, `childRunId` and
`latestTerminalRunId` must agree with each other and the bound native run.

- Native receipts require `taskId`, explicit `status` (completed, failed or
  cancelled), `workState=result_available` and `hasPendingChildRuns=false`.
  Apply the same settlement checks as terminal records in roles.md.
- Keep independent operator proofs separate, without native settlement
  fields. Use `stopped` with the real `taskId` for proven termination, or
  `not_dispatched` only for positive proof of an unbound pending intent
  with no task, child thread, environment or run IDs. Neither proves completion.

For every entry in `running_checks` across all runs, supply exactly one
stopped proof in the same `--checks` array. Use only the three fields shown.
Owner and job proofs do not establish check termination. Takeover marks
these checks interrupted. Include the current fingerprint only when
changes differ from the checkpoint. If uncertain, stop. Use the new
generation and run returned by the CLI, never the old credentials.
Recheck per-task access and restore the helpers.

- Recheck `pending_results` after takeover. For `adopt_or_discard` inspect
  scope, actual execution and the settled host receipt as in roles.md, then use
  `mutate record --adopt --request-id "$request" --status completed --host "$host" --observed "$observed" --summary "$summary"`.
  Inspect the result for problems. Explicitly discard unusable terminal
  attempts with reasons after checking their effects. Never replay accepted
  work. Host completion alone cannot approve an item.
- Only the live owner acknowledging a stopped check in its own run uses
  `mutate interrupt-check --verification-id "$check" --reason "$proof"`.
  Run fresh full verification after takeover. Inspect `stage-report` and,
  during step 4, `batch` before continuing the first unfinished obligation.
  A changed generation, stale proof or conflict requires renewed inspection.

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
