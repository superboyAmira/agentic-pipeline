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
   reservation as in SKILL.md. For packet reviews follow
   [Review commands](#review-commands), including its receipt phases.
   The identity, scope, mode and settlement rules below still apply.
   Every planned Step 4 implementer with an
   execution policy uses [group commands](workflow.md#step-4-groups)
   through begin-submission before continuing at point 3, even for one
   item. Direct implementer dispatch is limited to quick mode and legacy
   tasks without an execution policy. Use direct dispatch for a scoped
   Step 4 fixer only after a completed implementation, including retries
   of its discarded repair. Choose **one** command per attempt.
   Use `--file` once per exact writer path.

```bash
mutate dispatch --host-workspace "$host_workspace" --role implementer \
  --item-id "$item" --file billing/retries.py --file tests/test_retries.py --capabilities "$caps"
```

3. Check `request_id`, `agent_id`, role and applicable lens on each receipt.
   For compact reviews inspect `review_packet_v1` and the returned `launch`
   or `review_setup`. Full receipts also include `attempt`, `files` and
   `access`. Check those fields when present and omit `--compact` at
   reservation if you need them. For direct delivery pass the returned `launch` fields
   **unchanged** to `delegate_task`. If the host cannot insert the exact
   review JSON, follow [Review packets](#review-packets) before point 4.
   Add the scoped brief below only for non-review roles without `launch.task`.
   Use the exact `clientRequestId`, target and options, returned mode, isolation,
   explicit `runtimeMode: auto` and returned role. Read-only roles use
   `interactionMode: plan`, including research. Reviewers have role `review`.
   Use the same modes on retries and fallback. Auto neither enforces
   read-only behavior nor guarantees the host will suppress prompts.
   Enforce the brief, monitor scope and inspect the before/after evidence.
4. Bind a live launch immediately. For verified direct and READY reviews,
   use [`review-ingest --phase running`](#verified-packet-delivery) with the
   submission proof. Only for legacy reviews and other roles use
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
Use [`review-ingest --phase terminal`](#verified-packet-delivery) for verified
reviews. For legacy reviews and other roles, submit the terminal receipt directly.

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
JSON keys, aliases and conflicting routes. Check the stored result first.
An identical receipt can generally be replayed for the same generation and
state. Never replay terminal review activity.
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

## Review commands

Use these commands on active packet steps 3 and 5 through 8 after the
[workflow gates](workflow.md#implementation-and-review). Use the shell
helpers in SKILL.md and actual host observations from points 1 and 2.
The CLI never calls T3. Inspect the read-only preview first. Before
reservation confirm the bound parent, actual submission arguments,
native task and run IDs, settlement and whole-child activity will be
available. Prefer `--compact --review-transport auto` for routine work.
With auto, append `--exact-delegation` only if the adapter has verified
exact task forwarding through `delegate_task`. That selects direct.
Otherwise auto reserves READY, which requires a separate exact
`t3_thread_send` on the same child. Stop if the host lacks that path.
The CLI never infers support from the catalog or probes the host.

```bash
ap review-next "$id"
review_args=(--host-workspace "$host_workspace" --capabilities "$caps" --compact)
mutate review-batch "${review_args[@]}" --review-transport auto
```

Follow `next_action` and reconcile `unresolved` before reserving. If a
prerequisite such as cancellation, disposition, `verify` or `review-index`
blocks adaptive Step 5 coverage, the preview leaves `waiting` empty and
omits carry eligibility. Resolve the blocker and preview again.
Check `retries` and decide any eligible carries
before reserving. `missing` includes active attempts. `waiting` excludes
them. Batch reserves independent packets up to capacity and can include
permitted retries without a mandatory strategy. For a single reservation
use `mutate review-prepare "${review_args[@]}" --review-transport auto --role plan-review --lens scope`
or choose another required role, omitting `--lens` outside Step 3.
Batch, prepare and retry default to full output and verified direct
delivery. Lower-level `dispatch` requires explicit `direct` or `ready`
for verified delivery. Keep existing reservations on their original protocol.

Compact requests retain IDs, role, lens, packet metadata and one complete
submission, either `launch` for direct or `review_setup` for READY.
For compact READY inspect the actual packet in `send.message` after
successful setup ingestion, before sending. Omit `--compact` at reservation
if the packet needs inspection before setup.

Read stdout even on failure. Each member commits separately. Exit 1 with
`failed`, `error` and `recovery` leaves earlier `requests` reserved.
After partial output or interruption run `ap review-next "$id"` and
[reconcile](recovery.md#fresh-chat) each active ID before proceeding.
Submit only new entries in `requests`, once each. Empty means no launches.
Never reconstruct a lost launch or repeat one with uncertain delivery.

After settlement use `ap review-summary "$id" --compact` for triage.
It previews at most 512 characters per redacted report. If redacting a
preview again would exceed the limit, it shows `[REDACTED]` instead.
Both shortened and replaced previews carry `truncated:true`.
Before adjudication read `ap review-summary "$id"` for credited reports,
finding groups and decisions. `possible_duplicates` groups registered
findings at the same path and line by case and whitespace normalized text.
Inspect each issue, link duplicates explicitly and record each verdict.
Neither preview changes findings, decides a disposition or advances steps.

## Review packets

For every plan, internal, external and fallback review, including Neon,
check the bounded `review_packet_v1` and inspect the authorized material.
A missing required packet blocks delegation. Deliver only the exact task
in the selected [transport](#review-commands). Never transcribe,
rewrite, reserialize, append text or substitute a file path. Reviewers
must never use native file reads, shell, commands, tests, web or writes.
No tools are permitted except [retrieving a truncated incoming packet](#verified-packet-delivery).
Keep inputs stable and start all eligible reviews before waiting for results.

Verified delivery automatically ranks unchanged tracked HEAD excerpts by
role and lens, favoring definitions for calls in added code and explicit
plan references, including Go methods.
Inspect actual coverage before sending. Optional neighbors may be omitted
to preserve comparison space. Missing required plan sources and unsatisfied
requests for context can block coverage. Check facts come from current,
digest-verified evidence. They include exit code, stdout/stderr presence,
inventory counts where available and recognized format or coverage results.
Match named CLI steps to `checks.criteria` by step. Stream presence cannot
establish exact output. The `gofmt -l` check recognizes only simple, unquoted
paths without spaces, such as `gofmt -l .`. Exit zero and observed empty
stdout and stderr prove clean. With exit zero and
empty stderr, stdout means dirty even if the step passed. Redirection,
extra flags, stderr or unknown streams leave cleanliness unknown.
These facts do not change verification gates.
Git diff whitespace, Black and Ruff format checks use exit status. Passing
nonverbose `go test -cover` may report the range of observed statement
coverage in basis points. Absent metrics are unknown. No raw logs or
commands are supplied as check facts. When an ordinary check writes to
both streams, local failure hints use predefined messages because
sensitive values can span streams. These hints stay out of review packets.

Override automatic selection with one `--review-context` JSON array on
`review-prepare` or `review-retry` for unchanged dependencies. Select only
material authorized for this task, plan and provider. Inspect the exact
ranges yourself. Never use a child-supplied path, command or JSON argument.
Choose the entry point, types, loader, test helpers or fixture lines needed
to evaluate this change. For example, after confirming the actual paths
and line numbers in the bound checkout, use

```sh
ranges='[{"path":"cmd/report/main.go","first":12,"last":37},{"path":"tests/helper.go","first":5,"last":16}]'
mutate review-prepare "${review_args[@]}" --review-transport auto \
  --role testing --review-context "$ranges"
```

Use 1 to 32 entries and at most 32 KiB of JSON. Each entry has exactly
`path` (checkout-relative, at most 512 UTF-8 bytes), `first` and `last`
(positive integers, inclusive and one-based). Disjoint ranges in one file
are allowed. Use exact Files path syntax. Exclude hidden components, secrets,
logs, links and binary or untracked data. Each source must be regular UTF-8
text at most 1 MiB, identical in HEAD, the index and the verified checkout.
Check the entire file for sensitive data before slicing.
The required `excerpts` section contains the requested entries in order
with their exact `text`. Its contents are bound to the packet digest.
No read or write permission is added.

Copy all 64 characters of this attempt's `reply.packet` into the verdict's
`packet` field exactly. Evaluate only the assigned lens on the plan or changes. Explain unrelated
unknowns separately in the summary. If missing evidence prevents a material
judgment, include `context` in `missing` and explain the gap. A missing
required section always prevents completion, including `excerpts`.

Direct delivery uses the exact returned `launch` object on a fresh child.
For the READY transport, delegate the exact returned `review_setup`
object, including `mode:"wait"`. It pins the authorized role, lens, route and options in
a clean, dedicated child. Wait for settlement and read its activity from
position zero. Record every correlated settlement with
[`review-ingest --phase setup`](#verified-packet-delivery), even if the
reply is wrong. Sending requires the role-specific prompt and exact terminal
`READY`, the same parent, explicit clean access, zero tools and requests,
and one run. The task must have time remaining. For each hard usage cap,
both the task and the review's own reservation must have capacity left
after setup. Unknown usage under a hard cap blocks the send.
Use the returned `send` for one `t3_thread_send` with
`threadId`, `mode:"auto"`, the original reserved `clientRequestId` and
`message: launch.task`. The child must be idle and available. Omit
`freshContext` so the clean role instruction remains in context. Require
`delivery:"started"` on that thread with a distinct task and run ID.
Bind the review identities in running and terminal receipts. Running
ingestion uses the setup evidence saved by the registry.

READY reserves two entries against `max_agents` and one parallel slot.
Size any usage estimate to cover both turns. Measure the setup and review
from their own native runs, including explicit start and end times with
time zones when available. Submit the review counters as terminal
`metrics` and the setup counters inside the setup proof. The registry
records setup usage before returning `send` and meters combined spend once.
Leave unknown counters absent. Refresh authorized thread metering to
resolve missing usage before applying hard caps.

Record the [running observation](#verified-packet-delivery) immediately.
If a review requests permission, preserve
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
request or unacknowledged gap prevents credit. Follow [Review retries](#review-retries)
on incomplete settlement. The CLI prepares the amendment from the journal,
expanding automatic context on request. Resupply all explicitly selected ranges
for each attempt. Initial packets default to 48 KiB. Amendments and explicit
context packets allow up to 96 KiB including the envelope. Explicit context
fails reservation on unresolved gaps or oversize. Only with authorization,
`--allow-redacted-gaps` on a single reservation acknowledges privacy-only
omissions. Inspect and disclose each gap. It cannot clear truncation.
Narrow the requested ranges if needed. Never omit changed material or count
a partial result. Preserve a remaining gap as a blocker.

## Verified packet delivery

Use `review-ingest` with each request's `request_id`. Serialize one JSON
object per phase to local stdin in memory. For example, after submitting
the exact direct `launch` via `delegate_task`, bind the live result.

```bash
printf '%s' "$running_json" | mutate review-ingest --request-id "$request" --phase running
```

| Transport and phase | Exact top-level fields | Parent action |
| --- | --- | --- |
| Direct running | `receipt`, `arguments` | Supply the actual launch arguments and native live identities. |
| READY setup with activity | `receipt`, `arguments`, `thread`, `items`, `truncated` | Use `--phase setup` to record the settled setup and request permission to send. Submit a returned `send` unchanged via `t3_thread_send` once. |
| READY setup without activity | `receipt`, `arguments` | If activity is unavailable, use `--phase setup` with the correlated settlement and actual setup arguments. It records identities and usage, reports rejection and permanently withholds the send. |
| READY running | `receipt`, `arguments`, `started` | Use the actual send arguments and native start evidence described below. Omit the saved setup. |
| Completed terminal | `receipt`, `thread`, `items`, `truncated` | Include the entire child history, including setup for READY. |
| Failed or cancelled terminal | `receipt` | Supply the settled native failure or cancellation. |

An exact pending replay of a clean setup rechecks the limits without
charging twice. If another request's usage was unknown, refresh metering
and replay the exact setup to obtain authorization. A rejected setup
with insufficient proof stays rejected and charged. Reconcile it before
retrying. Replay cannot establish whether T3 received the packet. Never
resend on that basis.

Use `--phase terminal` (default) only after native settlement. `receipt` is
the correlated native result or typed `{host, observed, metrics, summary}`
from points 4 and 5. Omit summary and metrics at launch. Require setup and
review settlement evidence as below. Use the actual submitted JSON object
for `arguments`. Never infer arguments from intent. `thread` and `items`
are independent whole-thread observations, with all item text reassembled
in memory. `truncated` is the observed boolean for the child's incoming
preview, false for setup. Never infer it from parent pagination. Supply
no precomputed hashes or proof fields. Keep this input out of logs,
artifacts and command arguments. Stop if submission or settlement is
uncertain. A confirmed completion with insufficient proof can be recorded
as partial through `mutate receipt --request-id "$request" --status partial --settle`
with the typed receipt alone. Inspect stored status and coverage before retry.

### Proof checks

The CLI projects proof from the parent's actual submission, the correlated
native task result and a complete activity read. An adapter can use
`pipeline.review_transport.submission`, `activity`, `verify_setup` and
`send_request` for deterministic construction. These functions make
no T3 calls. Keep proofs in memory until the corresponding receipt.
Stop on incomplete or contradictory native evidence. A settled
attempt with unproven delivery can be recorded as partial and discarded.

For setup and terminal activity, pass the frozen `launch.target` as
`target` and the receipt's observed route as `observed` to `activity`.
The CLI supplies both automatically. When present on the thread or a
read page's thread, `runtimeMode` must be `auto` and `interactionMode`
must be `plan`. Provider, driver and options must match the frozen route.
The thread's `model` may name the requested model or the confirmed native
execution ID. Its `executedModel` must agree with the receipt when present.

1. For the typed running receipt the CLI sets `host.reviewDeliveryV2.submission`
   to the SHA-256 digest of the actual tool arguments, using the same
   canonical JSON encoding as `settings.layers_digest`. Direct launch
   uses only that field. For READY the registry retrieves the authenticated
   setup and binds `started`. This contains the send acknowledgement's
   `delivery`, `taskId`, `threadId`, `runId` and `messageId`, plus the
   exact incoming item's `itemId` and integer `position` from the child.
   Check source, sender and IDs against the native activity result.

2. After settlement, collect the whole child's `view:"activity"` from
   `afterPosition:-1`, following `nextPosition`. Reassemble truncated
   activity text for each item from its own ID and `nextTextOffset`.
   Include every contiguous item starting at zero, up to 32. Compare each
   input with the actual submitted task or message and the final reply
   with the exact terminal `summary` string. Only the first Codex delegation
   (direct or READY setup) may have one native prefix
   `Act as the review sub-agent for this task.` followed by two LF characters.
   Wrapped input requires a nonempty `messageId`, `createdBy:"agent"`,
   `creationSource:"mcp"` and the bound parent as `senderThreadId`.
   Never add the prefix to submitted arguments or strip it from activity.
   The later READY send must be bare. The CLI builds `host.reviewActivityV2`
   with the thread's `threadId`, `parentThreadId`, `latestRunId`,
   `status`, `pendingRequestCount`, `itemCount`, `runCount`,
   `settled`, `relationshipToParent`, `readOnly` (null when absent),
   `items` and boolean `truncated`. This last flag records explicit
   truncation of the delivered packet preview itself. If you cannot
   establish whether a preview truncated the packet, record partial.

3. Each projected item includes `itemId`, `position`, `runId`, and `type`.
   The CLI uses SHA-256 of exact UTF-8 text for `sha256` and UTF-16LE without
   BOM for `sha256le`. The projection includes only the following
   additions. The stored proof excludes messages, reasoning and tool outputs.

   - A `user_message` adds the native `messageId`, `createdBy`,
     `creationSource`, `senderThreadId` and `sha256`.
   - An `assistant_message` adds `sha256` and `size`, the number of
     bytes in its UTF-8 text. A bounded preamble may precede a required
     page read. Credit requires exactly one final verdict. A proven delivery
     with no reply counts as `invalid_reply` under `review_retries_v1`.
   - A passive Codex `reasoning` item has only its type and identity
     fields. An optional final `checkpoint` adds the hash of its
     observed empty `[]` text.
   - A Codex review with an explicitly truncated delivery preview may
     read the confirmed incoming user message, including for Sol. Require
     the packet's `arrival` instructions and T3-supplied thread and item IDs.
     Only `t3-code.t3_thread_read` is allowed, with `threadId`, `itemId`,
     `maxCharsPerItem:20000` and, after page one, `textOffset` set to the
     preceding `nextTextOffset` in UTF-16 units. Require each page once
     in order, covering the complete native message including any direct
     prefix. Every `dynamic_tool` item must have the exact native JSON
     text containing `toolName`, `input` and single-item `output`. The
     CLI checks the page hashes and positions. The reply declares
     `tools:["t3_thread_read"]` for paging or `tools:[]` on complete
     delivery, which permits no tools.

4. Supply the review's native settled status, `runtimeMode:"auto"`,
   `interactionMode:"plan"`, `permissionWaits:[]` and `changedFiles:[]`.
   Require integer `tools` and `toolsWithoutEdits` equal to the count
   of observed calls, including explicit zero. Require zero repeats.
   The exact packet submission and activity digest are recorded with
   the settlement. No proof may be attached retroactively.

## Review retries

Inspect each unsuccessful terminal attempt and its effects. If unresolved,
use `mutate discard --request-id "$prior" --reason "$basis"` when warranted.
Check `ap review-next "$id"` again. Older packet tasks without
`review_retries_v1` have no per-cause retry record. Reserve the same role
with `mutate review-prepare "${review_args[@]}" --review-transport auto --role "$role"`, adding
`--lens "$lens"` for plan review. The aggregate retry cap still applies.
Repeated blockers require a `--retry-reason` and new verified inputs.

For tasks with `review_retries_v1`, use the matching prior `request_id`,
`allowed`, `remaining`, `aggregate` and `missing` in `retries`. For missing
source evidence, inspect and authorize new ranges before using
`mutate review-retry "${review_args[@]}" --review-transport auto --request-id "$prior" --review-context "$ranges" --retry-reason "$basis"`.
For repeated direct delivery failures with verified READY support, use

```bash
mutate review-retry "${review_args[@]}" --request-id "$prior" \
  --review-transport ready --retry-reason "$basis"
```

For tasks with `review_retries_v1`, the latest recorded failure for the
same role, lens, plan and material determines which quota applies.
Changing owners does not reset it. Follow `suggested_strategy` early.
When `strategy` appears, supply `--retry-reason` and make the required change.

| Cause | Retries | Required change on repeated failure |
| --- | ---: | --- |
| `delivery`, including missing proof | 3 | Switch verified transport or use an [authorized fallback](#exceptional-fallback) via `--fallback-for` on a qualifying provider failure. |
| `invalid_reply` | 2 | The CLI reinforces JSON instructions. Forward the exact new packet. |
| `missing_evidence` | 2 | Add new verified lines or resolve packet gaps. |

Explicit `max_retries` or `max_retries_per_task` also caps total retries
even when set to 2. Legacy tasks and writers retain aggregate limits.
Respect remaining agent, parallel, time and usage budgets. Stop on exhaustion.

## Truncated external review

Legacy Astra `external-review` packets with
`review_packet_v1.delivery_v1="t3_thread_read"` carry the leading `arrival`
instruction. Use the tool-free path for direct launches and all other roles
and routes, including Neon. For a legacy marked send the parent must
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
| `max_retries_per_task` | `max_retries` | Aggregate retries after the first attempt per work item or role. Default 2 for writers and legacy attempts. New packets use [per-cause limits](#review-retries) plus any explicit cap. Plan review counts each lens per version separately. |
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
