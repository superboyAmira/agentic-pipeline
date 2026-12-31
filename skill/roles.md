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
ap new "$PWD" --goal "$goal" --owner "$owner" --mode quick \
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
file is edited or removed. When a private global routing profile exists in
`~/.config/agentic-pipeline/routing.json` (managed via `model-router-cli/model-router`), `new`
freezes it automatically unless `--default-routes`, `--routes`,
`--routes-file`, `--benchmark` or `--mode eval` is supplied. Eval and
benchmark tasks reject overrides. The parent stays on Astra High.
Every child uses auto and the role's original interaction mode.

The distribution's `examples/routes.device.json` keeps Astra High for the
parent, implementers, fixers and external review. It uses Antigravity
`gemini-4-neon` with `thought_level=high` for plan and internal reviews
and Codex `gpt-6-luna` with `reasoningEffort=medium` and default tier for
bootstrap, research and docs. Verify the approved file via `providers`
and supply it via `--routes-file` with the task's `--route-source`.
Execution strategy never selects or changes a model.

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
   reservation as in SKILL.md. Every planned Step 4 implementer with an
   execution policy uses [group commands](workflow.md#step-4-groups)
   through begin-submission before continuing at point 3, even for one
   item. Direct implementer dispatch is limited to quick mode and legacy
   tasks without an execution policy. Use direct dispatch for a scoped
   Step 4 fixer only after a completed implementation, including retries
   of its discarded repair. Choose **one** command per attempt.
   Use `--file` once per exact writer path.

```bash
mutate dispatch --host-workspace "$host_workspace" --role plan-review \
  --lens completeness --capabilities "$caps"
mutate dispatch --host-workspace "$host_workspace" --role implementer \
  --item-id "$item" --file billing/retries.py --file tests/test_retries.py --capabilities "$caps"
mutate dispatch --host-workspace "$host_workspace" --role quality --capabilities "$caps"
```

3. Check the receipt, including `request_id`, `agent_id`, `attempt`, files,
   lens and access. For direct delivery pass the returned `launch` fields
   **unchanged** to `delegate_task`. If the host cannot insert the exact
   review JSON, follow [Review packets](#review-packets) before point 4.
   Add the scoped brief below only for non-review roles without `launch.task`.
   Use the exact `clientRequestId`, target and options, async mode, isolation,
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
   status and route evidence for a live launch, plus the
   [delivery binding](#truncated-external-review) when applicable. Omit summary and metrics.
   Supply the actual `taskId` on every record. Retain the exact launch
   `clientRequestId` after correlating the native acknowledgement and
   include it in every launch and terminal receipt. Preserve `childThreadId`,
   `environmentId` and native child run IDs. All non-null
   `runId`, `childRunId` and `latestTerminalRunId` values must agree with
   each other and the bound run. Preserve bound identities across records.
   Include sanitized host `status`, `workState`,
   `latestTerminalStatus`, pending and timeout flags when reported.
   Never invent missing fields or copy pending request bodies. Stop on
   contradictory IDs or reuse of a task, child thread or run ID across
   reservations. Never remove a conflicting field to get a receipt accepted.
   Check observed routing when
   available. Follow T3's `next`. Wait for completion notification without
   polling, sleeping or watchers. A pending approval, question, timeout or
   active descendant leaves the task outstanding. Never auto-approve a
   request, widen access or change host settings to bypass a prompt.
   Use `task_cancel` with the host task ID to stop an unneeded child.
   For `cancel_requested`, send the acknowledgement with the correlated
   identities in `host` via stdin to `mutate receipt --request-id "$request"`.
   This is nonterminal. Keep the slot occupied until native settlement.
5. On a T3 completion wake use `task_status` for the task you launched if
   needed. For a missing notification on continuation see
   [recovery](recovery.md#fresh-chat).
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
printf '%s' "$terminal_json" | mutate receipt --request-id "$request"
```

`terminal_json` has this shape. Example values illustrate types only.

```json
{"host":{"clientRequestId":"pipeline:example","taskId":"native-id","childThreadId":"thread:%252F+","childRunId":"native-run","status":"completed","workState":"result_available","hasPendingChildRuns":false},"observed":{"providerInstanceId":"codex","model":"gpt-6.3-astra","executedModel":"gpt-6.3-astra","options":{"reasoningEffort":"high","serviceTier":"default"}},"summary":"Inspected two files","metrics":{"inputTokens":120,"outputTokens":42}}
```

Preserve all reported native settlement flags, IDs, options, `runtimeMode`
and `interactionMode`. Never paste
a transcript, prompt, raw host output or pending request body. Reject duplicate
JSON keys, aliases and conflicting routes. An identical receipt can be
replayed for the same generation and state. Check the stored result first.
Legacy `mutate record --request-id "$request" --status completed --host "$host" --observed "$observed" --summary "$summary"`
remains available for default routes. Keep the same format for launch
replays. Explicitly configured roles require typed receipts for every
record. For both `completed` and `partial`, supply the exact observed
provider, model, options and `executedModel`, plus native task, child
thread and run IDs.

Use a sanitized summary on terminal records. For native settlement omit
`--status` so rejected evidence still settles the attempt and accounts for
usage. For incomplete delivery on a completed turn add `--status partial
--settle`. Preserve native status in `host` including `interrupted`.
Include the matching native run's zoned ISO `startedAt` and `completedAt`
in `host`. If observed, include `permissionWaits` as a list of objects
with `runId`, `requestedAt` and `resolvedAt` from that run. Use an empty
list only for observed absence. Omit missing measurements. Never transmit
approval contents.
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
route with `executedModel`. Supply a nonempty, sanitized `summary` in the
typed failure receipt. A typed receipt with a missing or blank summary
must never authorize fallback. If T3 cannot attest to the host fields, stop.
Never infer failure kind or no edits from a message, exit code or silence.
Check all descendants, workspace and index. An interruption, incomplete
receipt, mismatch or changed input cannot authorize a switch.

The example below applies only to quick mode or a legacy task without an
execution policy and with an approved fallback. Group dispatch has no
fallback option. For planned implementers this applies to every strategy,
including `auto` and `sequential` with one item. After disposition, retry
through a fresh group preview on the approved primary route or stop.

```bash
printf '%s' "$failure_json" | mutate receipt --request-id "$request"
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

## Review packets

For every plan, internal, external and fallback review, including Neon,
check the bounded `review_packet_v1` and inspect the authorized material.
A missing required packet blocks delegation. Prefer direct launch as in
point 3. Deliver only the exact `launch.task` string. Never transcribe,
rewrite, reserialize, append text or substitute a file path. Reviewers
must never use native file reads, shell, commands, tests, web or writes.
No tools are permitted except [retrieving a truncated incoming packet](#truncated-external-review).
Keep inputs stable and start all eligible reviews before waiting for results.

For a first or amended review the parent may supply unchanged dependencies
with one optional `--review-context` JSON array on `dispatch`. Select only
material authorized for this task, plan and provider. Inspect the exact
ranges yourself. Never use a child-supplied path, command or JSON argument.
Choose the entry point, types, loader, test helpers or fixture lines needed
to evaluate this change. For example, after confirming the actual paths
and line numbers in the bound checkout, use

```sh
ranges='[{"path":"cmd/report/main.go","first":12,"last":37},{"path":"tests/helper.go","first":5,"last":16}]'
mutate dispatch --host-workspace "$host_workspace" --role testing \
  --capabilities "$caps" --review-context "$ranges"
```

Use 1 to 32 entries and at most 32 KiB of JSON. Each entry has exactly
`path` (checkout-relative, at most 512 UTF-8 bytes), `first` and `last`
(positive integers, inclusive and one-based). Disjoint ranges in one file
are allowed. Use exact Files path syntax. Exclude hidden components, secrets,
logs, links and binary or untracked data. Each source must be regular UTF-8
text at most 1 MiB, identical in HEAD, the index and the verified checkout.
The parent checks the entire file for sensitive data before slicing.
The required `excerpts` section contains the requested entries in order
with their exact `text`. Its contents are bound to the packet digest.
No read or write permission is added. Recorded test inventory contributes
counts and cache and completeness flags without raw logs or test paths.

Evaluate only the assigned lens on the plan or changes. Explain unrelated
unknowns separately in the summary. If missing evidence prevents a material
judgment, include `context` in `missing` and explain the gap. A missing
required section always prevents completion, including `excerpts`.

When `delegate_task` accepts only literal strings and is unavailable inside
`functions.exec`, use this transport only if direct insertion of the exact
JSON is impossible. Choose it **before** attempting delivery.

1. Budget for both initialization and review. Count every initialization
   against `max_agents` in addition to reserved attempts. Track and report
   its attempts, usage, waits and permission requests separately and include
   them in overall limits. Initialization earns no review credit.
2. For each lens and attempt create a fresh dedicated child with
   `delegate_task`, a unique initialization `clientRequestId`, the exact
   authorized target and options, `role: review`, `mode: wait`,
   `interactionMode: plan`, `runtimeMode: auto` and `isolation: shared`.
   Supply only the following task string.

   `Transport initialization. No review yet. No tools, no delegation, no shell, no edits. Reply READY only.`

3. Require terminal `READY` alone. Correlate the native task, child thread
   and run with `t3_thread_read` metadata and verify the route, modes and
   absence of tools or permission requests. Follow T3 completion wakes on
   timeout. Stop if uncertain, if the thread is `readOnly` or if T3 cannot
   start a new task with fresh context. Never use a writer, another reviewer
   or a previously used review thread.
4. From `functions.exec` call `t3_thread_send` once on the completed,
   idle child with its `threadId`, `freshContext: true`, `mode: "auto"`,
   the original reserved `clientRequestId` and `message: launch.task`.
   Require `delivery: "started"` on that thread with a new `taskId` and
   new `runId`. Bind only this review's IDs in the running and terminal
   receipts (points 4 and 5). Map the verified `threadId` to `childThreadId`.
   For a marked external packet bind the send's message before settlement
   as described in [Truncated external review](#truncated-external-review).
   Never bind the initialization request, task or run. On ambiguity stop
   and reconcile. No duplicate delivery, reuse, route fallback or polling.

For this two-turn child, report the review run's native `startedAt` and
`completedAt` with explicit time zones when known. Keep required tool metrics.
Include review-only `inputTokens`, `outputTokens` and `cachedInputTokens`
in terminal `metrics` only for a clean `completed` review with full packet
coverage, matching task, thread and run IDs and no settlement problems.
Require exactly two complete, time-zoned native turns on the verified
execution model. Initialization must end before the review interval starts.
The second turn must fall entirely inside it and match all three measured
counters exactly, including measured zeros.

For partial, failed, interrupted, cancelled or uncertain reviews, or if
any evidence is missing, omit all three token counters. Use authorized
thread metering and leave unknowns unknown. Preserve initialization evidence
separately. Check refreshed totals before applying limits and never add
initialization tokens again when the total covers both turns.

Record the typed running receipt. If a review requests permission, preserve
the waiting host identities and pending flags, excluding request bodies,
and pipe its JSON to `mutate receipt --request-id "$request"` without
`--status`. Follow the returned `task_cancel` action immediately with the
exact `taskId`. Journal the actual acknowledgement as in point 4, then
confirm and record the terminal receipt as in point 5.
Do not approve, change access or replace a live child.

Put the reviewer's complete bounded JSON reply in the terminal envelope's
`summary` as a **string**. Keep `packet`, `covered`, `missing`, `tools`
and `summary` unchanged. For either transport verify exact delivery, actual
route and modes, complete coverage (`review_result_v1.complete`) and native
evidence of no unauthorized tools or permission requests before credit. An unproven read, other tool call, permission
request, omission or missing section prevents credit. If a terminal
attempt lacks a disposition and is incomplete, inspect it, discard it
with the reason and reserve the same role and lens again on unchanged
inputs within retry and spend limits. The parent prepares the amendment
from the journal, expanding context on request. Resupply all selected ranges
for each attempt. Initial packets default to 48 KiB. Amendments and explicit
context packets allow up to 96 KiB including the envelope. Explicit context
fails reservation if any section would be incomplete, redacted or oversized.
Narrow the requested ranges if needed. Never omit changed material or count
a partial result. Preserve a remaining gap as a blocker.

## Truncated external review

Only new Astra `external-review` packets with
`review_packet_v1.delivery_v1="t3_thread_read"` carry the leading `arrival`
instruction. Use the tool-free path for direct launches and all other roles
and routes, including Neon. For marked dedicated sends the parent must
bind delivery at launch and inspect terminal activity even if the reviewer
used zero tools. Require the original session's parent thread. No adoption,
retroactive binding or replay of a scoped terminal receipt.

1. Match the reserved `clientRequestId` to the started fresh send, its
   `taskId`, `threadId`, `runId` and `messageId`. In the child use
   `t3_thread_read` with `view:"activity"` to locate the unique
   `user_message` for that run and message from this parent. Include
   `host.reviewDelivery` with exactly its `messageId`, `itemId` and integer
   `position` in the typed running receipt. Never derive an ID from another.
2. Only an explicit preview with both IDs supplied by T3 permits the child
   to retrieve this one item. With complete input it uses no tool. With
   uncertain identity it stops partial without reading. Require exactly
   `tools:["t3_thread_read"]` for retrieval or `tools:[]` for zero reads.
   The child supplies no proof. It cannot request other context via tools.
3. At completion independently read the settled child's entire activity
   from the bound position to the end. Use `view:"activity"`, paginate
   positions with `afterPosition` and `nextPosition`, and reassemble every
   truncated item in memory by `itemId` and `textOffset=nextTextOffset`.
   Check thread, run, item, position and continuity at every page. Verify
   the full original message equals the exact `launch.task` and the final
   assistant message equals the exact JSON string submitted as `summary`.
   Preserve all native routing and settlement evidence. Require observed
   `runtimeMode:"auto"`, `interactionMode:"plan"`, `permissionWaits:[]`
   and `changedFiles:[]` in `host`. Include integer `metrics.tools` and
   `metrics.toolsWithoutEdits`, both equal to the actual call count.
   No repeats. Never infer zero from absent evidence.
4. Only the parent projects `host.reviewActivity` with exactly the reserved
   `clientRequestId`, terminal thread fields `threadId`, `parentThreadId`,
   `latestRunId`, `status`, `pendingRequestCount`, `itemCount` and `items`.
   Require completed status, zero pending requests and the bound run.
   Include every contiguous item starting with the bound message, up to
   32 items. Each has `position`, `itemId`, `runId`, `type` and only the
   additions below. Hash exact text without normalization. Use lowercase
   hex SHA-256 of UTF-8 for `sha256` and of UTF-16LE without BOM for
   `sha256le`. Never store or send raw activity, message text or tool output.

   - `user_message` adds `messageId`, `createdBy`, `creationSource`,
     `senderThreadId` and `sha256`. Require agent, mcp and this parent.
   - `assistant_message` adds `sha256`. An optional final `checkpoint` adds
     `sha256` of its observed empty `[]` text.
   - For each `dynamic_tool` parse the entire native JSON text with duplicate
     key rejection. Require only `toolName`, `input`, `output` and successful
     single-item output without other activity. Add the exact `toolName`
     (`t3-code.t3_thread_read`), the full unmodified `input` and a `page`
     object. Its fields are `threadId` from `output.thread`, then `runId`,
     `type`, `position`, `itemId`, `messageId`, `sha256le` of the returned
     text and `nextTextOffset` from the sole `output.items` entry. Use null
     for an absent final offset only after confirming no truncation.
     Require exactly `threadId`, `itemId`, `maxCharsPerItem:20000` in the
     first input. Subsequent inputs add only `textOffset` at successive
     20000 UTF-16 code unit boundaries. Require every page once in order.

Any gap, unexpected item, extra key, inconsistent measurement or uncertain
proof prevents credit. On confirmed termination with uncertain delivery,
record the actual measurements and partial result without a proof, inspect
and discard as above. Never resubmit a failed attempt with amended proof.

## Native worktree evidence

Bind the actual parent `--thread-id` and `--environment-id` at creation.
Check `caps.parentThreadId` against that session. Confirm a clean parent,
current HEAD and reproducible checks. Before isolated reservation run a
dedicated, approved no-op native implementation probe on that exact base
using `delegate_task`, `isolation=worktree`, `interactionMode=default`,
`runtimeMode=auto`, an authorized target and no tools, edits or delegation.
A plan-mode probe is ineligible. On completion match the settled task
status to the native child thread and run. A successful probe proves only
that the host supplies the required metadata and clean linked checkout.

Build the `--worktree` JSON object from trusted data only.

- `head` is the parent HEAD and `source` a short nonsecret evidence reference.
- `parent` contains `threadId`, `branch`, `worktreePath` and `projectId`
  from parent thread metadata. When the path is null supply the matching
  main `project` with `id` and `workspaceRoot`.
- `probe` contains the settled native `status` object, `thread` and
  `recentRuns` from the matching child thread read. Preserve `taskId`,
  `childThreadId`, `childRunId`, environment, settlement fields, actual
  branch and worktree path, parent, subagent relationship and latest run.
- `only` is a nonempty list of actual check step names from `ap config "$id"`
  suitable for every patch in isolation. The full parent gate still runs.

For each real launch require the child to inspect the assignment and
base before editing. Immediately use one `t3_thread_read` on the returned
child ID for binding. Include `host.checkout` containing `thread` and
`recentRuns` in the typed running receipt while the linked checkout is
still clean. Confirm `patch_start_v1`. If binding fails stop and reconcile
the launch. Do not poll, manufacture a baseline or move edits. On completion
supply updated matching `host.checkout` again with native times in `host`,
observed route and sanitized summary. Inspect `individual_patch_v1`.
Preserve all native checkouts and never create, clean or merge them by hand.

## Writer evidence

For serial and parallel work items the CLI replays recorded file changes
from the oldest unaccepted writer's starting tree, including later completed
writers and scoped fixes. It checks the index and working tree before
another item dispatch or acceptance. Unattributed changes, even inside
scope or after a green recheck, block progress. Stop and reconcile them.
For a single writer, `changedFiles` is optional only if the reservation
does not require host attribution. A sequential reservation can still
require it. Whenever supplied, it must match the observed delta.

For shared groups with collective acceptance the controller compares the
final aggregate delta with the union of scopes. It cannot identify a peer
writing inside another member's scope. Isolated writers use checked
individual patches. Legacy parallel work and individually attributed
shared groups require a trusted host that independently attributes changes
to each task, including descendants, index edits, deletions and new files. Only use
`canAttributeChangedFiles: true` in the capabilities object when the host
provides that guarantee for every writer. Reserve the disjoint items on
the same starting tree before any edits. If the tree has moved or a result
has arrived, finish the current batch before dispatching more writers.

For every host-attributed terminal record, including adoption, add the host's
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

## Brief for writers and support roles

State goal, checkout and confirmed base, role, stage, item or lens, exact
allowed files or read-only, relevant rules, contracts and caller paths, plan
section, acceptance criteria, prior objections and retry evidence. Include
only the minimum approved context, applicable limits and, for writers,
scoped test commands.

For bootstrap or research routed to OpenCode, including fallback,
the parent must precompute the changed-file
list against the confirmed comparison, including relevant staged, unstaged,
deleted and untracked paths. Put the approved relative paths and scoped,
sanitized evidence in the brief. Supply relevant diff excerpts with line
numbers, prior versions for deletions, plan sections and check results as
needed. Inspect for secrets and unrelated edits first. Flag omissions,
refresh stale evidence and keep private artifacts outside the checkout.
Do not ask the child to gather this evidence with commands.

Include this instruction in each OpenCode support brief. OpenCode reviewers
receive only the prepared packet and have no tools.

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
| `max_agents` | None | Total reserved attempts across the task, 64 |
| `max_parallel_agents` | `max_parallel` | Concurrent attempts, 3 |
| `max_retries_per_task` | `max_retries` | Retries after the first attempt per work item or role, 2. Plan review counts each lens per version separately. |
| `max_duration_minutes` | `max_seconds` | Elapsed minutes since task creation, seconds for the alias. Uncapped by default. |
| `max_tokens` | `max_total_tokens` | Measured input plus output |
| `max_input_tokens` | None | Input, including cached input |
| `max_output_tokens` | None | Output |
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
