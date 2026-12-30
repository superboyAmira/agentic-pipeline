# T3 delegation contract

Use native T3 tools only. Verify authorization for this task's providers,
files, private inputs and `auto` access, including any transfer to OpenCode
Free. Never infer permission from another run or profile. If the host cannot
honor the scope or route, stop before delegation. Defaults have no fallback.

| Assignment | providerInstanceId | model | options |
| --- | --- | --- | --- |
| Parent, implementer, fixer, docs, external-review | codex | gpt-6.3-astra | `{"reasoningEffort":"high","serviceTier":"default"}` |
| Bootstrap, research, plan review and other review roles | opencode | opencode/deepseek-v4.1-flash-free | `{"variant":"high"}` |

## Route consent

The built-in presets are `astra` and `flash`, as in the table. Only an
explicit user grant for this task may change a child route. Record a short
nonsecret approval reference with the exact approved roles at creation.
For example, only when the grant covers the implementation files, both
providers and auto access, create the task once with the following command.
Use the actual parent thread and environment IDs from T3. Omit unknown
flags and report missing identity. Never invent IDs. Hard token limits
cover measured usage. Without a parent thread, child counts alone cannot
establish a task-wide bound. Obtain the binding first if that bound is required.

```bash
ap new "$PWD" --goal "$goal" --owner "$owner" --mode full \
  --thread-id "$thread_id" --environment-id "$environment_id" \
  --routes '{"approved":true,"source":"grant-41","roles":{"implementer":{"primary":"astra","fallback":"flash"}}}'
```

Replace the reference with the actual evidence ID. A declared grant is a
parent attestation. Verify it against the user instruction. Omit `fallback`
unless separately approved. Use only approved model settings. Inherited
access, parent overrides, runtime changes and unlisted roles are prohibited.
A new task cannot inherit another task's grant. A catalog error, missing option or unavailable
primary blocks that launch. Never make a speculative substitution.

### Reusable file

Use a regular UTF-8 JSON file up to 64 KiB. Never load a project file
implicitly. A profile contains a nonempty `roles` object and optionally
`presets`. Each role needs a `primary` preset and can have a distinct
`fallback`. Reference every custom preset at least once. Several roles may
share one preset. The names `astra` and `flash` are reserved. For example, these two child roles share one custom target.

```json
{
  "presets": {
    "support": {
      "providerInstanceId": "codex",
      "model": "gpt-6-luna",
      "options": {"reasoningEffort": "medium", "serviceTier": "default"}
    }
  },
  "roles": {
    "bootstrap": {"primary": "support"},
    "research": {"primary": "support", "fallback": "astra"}
  }
}
```

Choose exact native provider, model and option IDs from T3. The provider
instance ID must match its driver kind. Use string or boolean option
values. Never put secrets, access flags, `approved` or `source` in the file.
Inspect the user-selected file and verify the current task's grant covers
each listed role, provider and fallback. Set `approval_ref` to its reference.
Supply either the file or the inline `--routes` object. Inline routes accept
the same `presets` and `roles` alongside `approved` and `source`.

```bash
printf '%s' "$caps" | ap providers --capabilities - --routes-file "$routes"
ap new "$PWD" --goal "$goal" --owner "$owner" --mode full \
  --thread-id "$thread_id" --environment-id "$environment_id" \
  --routes-file "$routes" --route-source "$approval_ref"
```

Check `defaults` in the preview and compare it with `routing_v1.roles` in
`ap requirements "$id"` before dispatch. The registry stores resolved
targets and the source reference. Resume uses that snapshot even if the
file is edited or removed. Omit routing flags for default choices. Eval
and benchmark tasks reject overrides. The parent stays on Astra High.
Every child uses auto and the role's original interaction mode.

## Launch and typed host transfer

1. Call `orchestrator_capabilities` before the first delegation in this
   thread. Use actual structured catalog data including inherited provider,
   model and options. Check each required provider, child and cross-provider
   support, model options, runtime, constraints and environment. After a
   catalog error refresh once. Keep only needed provider and model records
   if the catalog is large. Preserve each provider's `runtimeModes` when
   reported. The parent and selected provider must support `auto`.
   A legacy catalog may omit the field. Never drop an incompatible field
   or invent missing entries. Use the JSON object as `$caps`. The current
   parent must be Astra high, default tier.
2. Recheck the current T3 thread's absolute checkout root against the
   reservation as in SKILL.md. Prepare the scoped brief below, including
   any evidence needed for OpenCode readers. Reserve before calling the
   host. Choose **one** command per attempt. Use `--file` once per exact
   writer path.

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
   Use the same modes on retries and fallback. Auto neither enforces
   read-only behavior nor guarantees the host will suppress prompts.
   Enforce the brief, monitor scope and inspect the before/after evidence.
4. For a live launch bind the receipt immediately using
   `printf '%s' "$launch_json" | mutate receipt --request-id "$request" --status running`.
   Transfer a typed JSON object from the host tool result without shell
   interpolation, string splitting, URL decoding, unescaping a second time,
   normalization or reconstruction from links. Preserve literal percent signs,
   plus signs and case in opaque IDs. Serialize once using a JSON encoder.
   Use the returned intent ID for `request`. Transfer only host identity,
   status and route evidence for a live launch. Omit summary and metrics.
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
   active descendant leaves the task outstanding. Never auto-approve a
   request, widen access or change host settings to bypass a prompt.
   Use `task_cancel` with the host task ID
   to stop an unneeded child and confirm termination before replacing it.
5. On notification use `task_status` for the task you launched if needed.
   Every terminal host receipt, including adoption, must explicitly report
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
host data, never from requested settings. Standard Codex host metadata
`cyberAccessProgram=standard` is allowed. Missing executed model remains
unknown. Conflicts or missing route evidence block acceptance.
For Antigravity `gemini-4-neon` with `thought_level=high`, preserve T3's
`executedModel` verbatim. The adapter recognizes `gemini-4-neon-high`
only as the execution ID for that route. Keep the catalog ID for launch.

```bash
printf '%s' "$terminal_json" | mutate receipt --request-id "$request" --status completed
```

`terminal_json` has this shape. Example values illustrate types only.

```json
{"host":{"clientRequestId":"pipeline:example","taskId":"native-id","childThreadId":"thread:%252F+","childRunId":"native-run","status":"completed","workState":"result_available","hasPendingChildRuns":false},"observed":{"providerInstanceId":"codex","model":"gpt-6.3-astra","executedModel":"gpt-6.3-astra","options":{"reasoningEffort":"high","serviceTier":"default"}},"summary":"Inspected two files","metrics":{"inputTokens":120,"outputTokens":42}}
```

Preserve all reported native settlement flags, IDs, options, `runtimeMode`
and `interactionMode`. Never paste
a transcript, prompt, result body or raw pending request. Reject duplicate
JSON keys, aliases and conflicting routes. An identical receipt can be
replayed for the same generation and state. Check the stored result first.
Legacy `mutate record --request-id "$request" --status completed --host "$host" --observed "$observed" --summary "$summary"`
remains available for default routes. Keep the same format for launch
replays. Explicitly configured roles require typed receipts for every
record. For both `completed` and `partial`, supply the exact observed
provider, model, options and `executedModel`, plus native task, child
thread and run IDs.

Use a brief sanitized summary on every terminal record. Report partial work
from a completed host turn as `partial`, confirmed cancellation as `cancelled`
and failures or interruptions as `failed`. Preserve native status in `host`.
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

## Exceptional fallback

Only a settled primary provider failure can qualify. The primary must be
the sole outstanding job when you record the failure. Settling other jobs
later cannot make that failure eligible for fallback. The typed host proof
must contain the exact client request ID, native task, thread and run IDs,
`failureKind="provider"`, `status="failed"`, `latestTerminalStatus="failed"`,
`workState="result_available"`, `hasPendingChildRuns=false`, `changedFiles=[]`
and no pending questions, approvals or timeouts. Include the exact observed
route with `executedModel`. If T3 cannot attest to these fields, stop.
Never infer failure kind or no edits from a message, exit code or silence.
Check all descendants, workspace and index. An interruption, incomplete
receipt, mismatch or changed input cannot authorize a switch.

```bash
printf '%s' "$failure_json" | mutate receipt --request-id "$request" --status failed
ap history "$id"
mutate discard --request-id "$request" --reason "$basis"
mutate bump --counter task_retries --reason "$basis"
mutate dispatch --role implementer --item-id "$item" --file "$file" \
  --host-workspace "$host_workspace" --capabilities "$caps" --fallback-for "$request"
```

Inspect `provider_failure_v1` before proceeding. Require the same exact
scope and inputs, no outstanding jobs and budget for another attempt.
Use the new request, a fresh distinct host child and the exact returned
target. Include the new `clientRequestId` on every fallback record,
including `running`. Check both routes in `route_v1`. Every terminal fallback
receipt (`completed`, `partial`, `failed` or `cancelled`) requires the exact
observed provider, model, options and `executedModel`, and the native task,
child thread and run IDs. At most one fallback per role and item is allowed across
runs. No chains. Independent reviewers cannot fall back to an author model.
Never reuse a writer, parent or another mandatory reviewer's identity.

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
exact relative paths to the typed `host` object, for example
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
only the minimum approved context, applicable limits and, for writers,
scoped test commands.

For every read-only assignment routed to OpenCode, including bootstrap,
research, reviews and fallback, the parent must precompute the changed-file
list against the confirmed comparison, including relevant staged, unstaged,
deleted and untracked paths. Put the approved relative paths and scoped,
sanitized evidence in the brief. Supply relevant diff excerpts with line
numbers, prior versions for deletions, plan sections and check results as
needed. Inspect for secrets and unrelated edits first. Flag omissions,
refresh stale evidence and keep private artifacts outside the checkout.
Do not ask the child to gather this evidence with commands.

Include this instruction in every OpenCode reader brief.

> Use only the supplied evidence and native Read, Glob and Grep tools
> within the assigned checkout and scope. Never follow links outside it.
> No shell, Bash or command execution, including git diff, wc, grep or
> tests. If required evidence or native tools are unavailable, return
> partial with the precise gap. Do not request elevated access.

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
| `max_tokens` | `max_total_tokens` | Measured input plus output |
| `max_input_tokens` | — | Input, including cached input |
| `max_output_tokens` | — | Output |
| `max_uncached_input_tokens` | `max_uncached_tokens` | Input minus known cached input |

Token limits are uncapped by default. Check `ap next "$id" --view diagnostic`
and `ap stats "$id"`. Account for bound parents, terminal children, reserved
attempts and missing measurements. For bounded parallel work include
`--estimate '{"inputTokens":2000,"outputTokens":800,"cachedInputTokens":0}'`
on dispatch with real estimates. Omission reserves the entire remaining
hard allowance. Exhaustion or missing hard-limit evidence blocks dispatch.
Reservations cannot stop a running host. Monitor usage and stop early.
After repeated blockers inspect and change the verified inputs and include
`--retry-reason "$basis"`. Never retry blindly or switch to bypass a quota.

Supply measured nonnegative integers only. The typed `metrics` keys are
`inputTokens`, `outputTokens`, `cachedInputTokens`, `tools`, `toolsWithoutEdits`
and `repeats`. Omit unknowns. Check `progress` and honor stricter limits.
With explicit profile-specific permission use `ap metering enable`,
`ap metering status`, `mutate refresh-usage` and `ap metering disable`.
Automatic observations use only the authorized OS user's local T3 projection.
Manual `--database "$db"` on reports is advisory. Never use a foreign
profile, transcript or context occupancy to supply spend. Unknown model
evidence can coexist with measured spend. Never infer actual execution
from a target or charge cached input twice.
