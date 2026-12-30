# T3 delegation contract

Use native T3 tools only. Verify authorization for this task's providers,
files, private inputs and `auto` access, including any transfer to OpenCode
Free. Never infer permission from another run or profile. If the host cannot
honor the scope or route, stop before delegation. No fallback provider.

| Assignment | providerInstanceId | model | options |
| --- | --- | --- | --- |
| Parent, implementer, fixer, docs, external-review | codex | gpt-6.3-astra | `{"reasoningEffort":"high","serviceTier":"default"}` |
| Bootstrap, research, plan review and other review roles | opencode | opencode/deepseek-v4.1-flash-free | `{"variant":"high"}` |

1. Call `orchestrator_capabilities` before the first delegation in this
   thread. Use actual structured catalog data including inherited provider,
   model and options. Check both providers, child and cross-provider
   support, model options, runtime, constraints and environment. After a
   catalog error refresh once. Keep only needed provider and model records
   if the catalog is large. Never invent missing entries. Use the JSON
   object as `$caps`. The current parent must be Astra high, default tier.
2. Recheck the current T3 thread's absolute checkout root against the
   reservation as in SKILL.md. Reserve before calling the host. Choose
   **one** command per attempt. Use `--file` once per exact writer path.

```bash
mutate dispatch --host-workspace "$host_workspace" --role plan-review \
  --lens completeness --capabilities "$caps"
mutate dispatch --host-workspace "$host_workspace" --role implementer \
  --item-id "$item" --file billing/retries.py --file tests/test_retries.py --capabilities "$caps"
mutate dispatch --host-workspace "$host_workspace" --role quality --capabilities "$caps"
```

3. Check the receipt, including `request_id`, `agent_id`, `attempt`, files,
   lens and access. Pass the returned `launch` fields **unchanged** to
   `delegate_task`, adding a self-contained `task` brief below. Use the
   exact `clientRequestId`, target and options, async mode, shared checkout,
   explicit `runtimeMode: auto` and returned role. Read-only roles use
   `interactionMode: plan`, including research. Reviewers have role `review`.
   Auto is a host runtime setting. It does not enforce read-only behavior.
   Enforce the brief, monitor scope and inspect the before/after evidence.
4. For a live launch bind the receipt immediately using
   `mutate record --request-id "$request" --host "$host" --status running`.
   Supply the actual `taskId` on every record and any known `clientRequestId`,
   `childThreadId`, `environmentId` and native child run IDs. All non-null
   `runId`, `childRunId` and `latestTerminalRunId` values must agree with
   each other and the bound run. Preserve bound identities across records.
   Include sanitized host `status`, `workState`,
   `latestTerminalStatus`, pending and timeout flags when reported.
   Never invent missing fields or copy pending request bodies. Stop on
   contradictory IDs or reuse of a task, child thread or run ID. Never remove
   a conflicting field to get a receipt accepted. Check observed routing when
   available. Follow T3's `next`. Wait for completion notification without
   polling, sleeping or watchers. A pending approval, question, timeout or
   active descendant leaves the task outstanding. Handle host requests
   within explicit authority only. Use `task_cancel` with the host task ID
   to stop an unneeded child and confirm termination before replacing it.
5. On notification use `task_status` for the task you launched if needed.
   Every terminal `--host` receipt, including adoption, must explicitly report
   native `status`, `workState=result_available` and `hasPendingChildRuns=false`.
   Require a final result. If supplied, `latestTerminalStatus` must match.
   Stop on pending questions or approvals, timeouts, missing, contradictory
   or uncertain evidence.
   Use `t3_thread_read` only for relevant supporting evidence. The following
   example shows sanitized `--host` fields for a settled completion.

```json
{"taskId":"native-id","childRunId":"native-run","latestTerminalRunId":"native-run",
 "status":"completed","workState":"result_available",
 "hasPendingChildRuns":false,"hasPendingQuestion":false,"hasPendingApproval":false,
 "waitTimedOut":false,"timedOut":false}
```

Map observed providerInstanceId, model, options and any executedModel from
host data, never from requested settings. Standard Astra host metadata
`cyberAccessProgram=standard` is allowed. Missing executed model remains
unknown. Conflicts or missing route evidence block acceptance.

```bash
mutate record --request-id "$request" --host "$host" --status completed \
  --observed "$observed" --summary "$summary" --metrics "$metrics"
```

Use a brief sanitized summary on every terminal record. Report partial work
from a completed host turn as `partial`, confirmed cancellation as `cancelled`
and failures or interruptions as `failed`. Preserve native status in `--host`.
Only use terminal states with evidence. Check returned status and problems.
Inspect every unexpected change, including ignored files and staging.
Reconcile side effects before `mutate discard --request-id "$request" --reason "$basis"`
on an unsuccessful terminal attempt. For a partial step 4 fixer, inspect
the exact scoped changes first. Discard can reconcile only the recorded
paths and hashes (see `reconciled`) or an unchanged starting tree. Stop on
later or out-of-scope edits. Discard neither replays nor undoes edits and
does not accept work. The item needs a new successful attempt covering
remaining work and fresh verification before acceptance. Never discard
a live job. Use recovery.md for an uncertain launch.

## Writer evidence

For serial and parallel work items the CLI replays recorded file changes
from the oldest unaccepted writer's starting tree, including later completed
writers and scoped fixes. It checks the index and working tree before
another item dispatch or acceptance. Unattributed changes, even inside
scope or after a green recheck, block progress. Stop and reconcile them.
For a single writer, `changedFiles` is optional but must match the observed
delta if supplied.

Run writers sequentially by default. Parallel implementation requires a
trusted host that independently attributes changes to each task, including
its descendants, index edits, deletions and new files. Only use
`canAttributeChangedFiles: true` in the capabilities object when the host
provides that guarantee for every writer. Reserve the disjoint items on
the same starting tree before any edits. If the tree has moved or a result
has arrived, finish the current batch before dispatching more writers.

For every parallel terminal record, including adoption, add the host's
exact relative paths to `--host`, for example
`"changedFiles":["billing/retries.py"]`. Use `[]`
only for a confirmed empty change set. Never substitute a child's report,
planned scope or a shared Git diff. Missing, duplicate, ambiguous or
out-of-scope evidence blocks the batch. Each list must match the observed
changes in its writer's scope. The CLI rechecks completed peers' file
hashes as results arrive and the settled tree before acceptance or a new
dispatch. A completion remains provisional until all
writers are reconciled. Discarding a failed or stopped member invalidates
provisional completions. Inspect the returned `invalidated` agent IDs and
reconcile each affected attempt before retrying.

## Brief to include in each task

State goal, checkout and confirmed base, role, stage, item or lens, exact
allowed files or read-only, relevant rules, contracts and caller paths, plan
section, acceptance criteria, prior objections and retry evidence. Include
only the minimum approved context, applicable limits and scoped test commands.
Tell the child the following explicitly.

- Work directly. No delegation, second workflow, user questions, settings,
  registry mutations, staging, commits, pushes, PRs or publishing. Stop
  partial on ambiguity, missing scope or a blocker.
- At three identical results or repeats of a short cycle change approach.
  Stop partial at five. At 30 tools without edits check for new evidence,
  at 100 reassess, at 200 stop partial. Respect tighter time, context and
  token budgets. Report measured counts or unknown.
- Writers implement only assigned changes and regressions. Preserve peers'
  edits. Run only scoped checks, no full parent gate or contending operations.
  Return done/partial, paths, test results, decisions and risks.
- Readers must never write files, including reports, caches and generated
  outputs. No mutating commands or fixes. Inspect only approved evidence.
  Return findings with severity, path, line, reproducible evidence, impact
  and minimal remedy, or explain coverage and remaining gaps. Parent decides.

| CLI role | Specific assignment |
| --- | --- |
| bootstrap / research | Map existing checks and missing metadata, or trace constraints and callers. Report sources and uncertainty. |
| plan-review, completeness | Trace each requirement to a task, acceptance check, failure path and rollback. Flag omissions and invalid ordering. |
| plan-review, scope | Independently challenge unnecessary work, trust boundaries, file lists, dependencies, collisions and parallel safety. |
| implementer | Complete only unchecked criteria for the reserved item, test the behavior and report any unmet criterion. |
| fixer | Repair only confirmed defects and their regression tests. Include the item ID at 4 only. Report the cause and proof. |
| testing | Check discovery, meaningful assertions, failure paths, race coverage and reproducibility. |
| implementation | Trace the actual contracts and state changes against requirements and callers. |
| quality | Inspect safety, error handling, concurrency, data preservation and maintainability. |
| documentation | Check entry points, examples, limitations and stale operational instructions. |
| simplification | Identify unnecessary abstractions, duplication and removable complexity with evidence. |
| smells | Probe hidden coupling, broad exceptions, stale state, dead paths and fragile assumptions. |
| external-review | Independently challenge the complete change and earlier verdicts. Reproduce high-risk failure scenarios by reasoning from the supplied evidence. |
| docs | Change only approved documentation files and check examples against actual CLI behavior. |

## Budgets and observations

Set nonnegative integers with `new --budgets`. Aliases supplied together
must agree after unit conversion. The CLI checks limits before reserving
each new attempt, including retries.

| Public key | Alias | Unit and default |
| --- | --- | --- |
| `max_agents` | — | Total reserved attempts across the task, 64 |
| `max_parallel_agents` | `max_parallel` | Concurrent attempts, 3 |
| `max_retries_per_task` | `max_retries` | Retries after the first attempt per work item or role, 2. Plan review counts each lens per version separately. |
| `max_duration_minutes` | `max_seconds` | Elapsed minutes since task creation, seconds for the alias. Uncapped by default. |
| `max_tokens` | — | Child input plus output tokens recorded at terminal `record`, uncapped by default. |

Exhaustion blocks new dispatches. Running children are not automatically
cancelled. Only terminal metrics stored for the task count toward
`max_tokens`, including authorized database measurements at record time.
Later statistics are advisory and do not update the dispatch budget. Track
parent, outstanding and unreported costs separately. Stop before a hard
limit if compliance cannot be established.

Use `--metrics` only for measured nonnegative integers `inputTokens`,
`outputTokens`, `cachedInputTokens`, `tools` and `repeats`. Omit unknown
fields. With explicit access, `--database "$db"` on record, agents, stats,
stage-report or dashboard reads T3's SQLite projection read-only. Do not modify T3,
collect transcripts, add cached input twice or equate context occupancy with
usage. Missing data, ambiguous attribution or incomplete coverage remain
unknown. Keep parent and child observations distinct.
