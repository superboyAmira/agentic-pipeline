# Parent workflow

Use the `ap` and `mutate` helpers from SKILL.md. Select one mode at creation.
Resume retains the existing mode. Obtain any required plan, stage, review
waiver or handoff approval from the authorized person. Record what was
approved, its scope and evidence. An agent recommendation cannot grant it.

| Mode | Stages and entry conditions |
| --- | --- |
| quick | 4, 4.5 for one small local fix. The parent may implement directly if no agent is used. |
| full | Optional -1, then 0, 1, 2, 3, 4, 4.5, 5, 6, 7, 8, 9, 10. |
| from-plan | Supply approved Markdown with `new --plan "$plan"`, validate it and record plan approval after storage. Start at 4 and continue through 10. |
| review-only | Verify before 5. Do 5 through 8. Respect a no-edit mandate and report confirmed issues as blockers. |
| pr-only | Verify before 9. Record `decision --scope reviews --verdict confirmed` with evidence or `waived` only with explicit authorization. Do 9 and 10 locally. |
| eval | Supply a plan in an isolated disposable checkout, confirm isolation with `decision --scope disposable --verdict confirmed`, then do 4 through 10. Never publish or use a real working copy. |

All decisions require `--reason`. Review-only and pr-only need the actual
material under review. A fresh checkout cannot represent edits left behind.

## Review-only target

Before `new`, record the actual target branch and its commit SHA separately
from the intended comparison base SHA and range. Preserve both endpoints
through handoff and recovery. Use `--base "$target_sha"` to select the
checkout HEAD. Passing the comparison base here can check out the wrong
code. Verify the proposed branch, bound HEAD and source target before work.

For committed changes on a clean target, verify that `comparison_sha` is
the requested earlier ancestor of `target_sha` and the range is nonempty.
At the first review step use
`mutate review-index --comparison-base "$comparison_sha" --impact behavior`.
The `--comparison-base COMMIT` flag is exclusive to review-only. Without it
the first index compares against the initial SHA and needs local changes.
The first successful index pins both endpoints across steps and takeovers.
Rebuild each step's index using the pinned range. Before dispatch and finish,
confirm the endpoints, committed patch and local changes match the request.
Stop on an empty, ambiguous or incomplete comparison.

## Freeze quality requirements

Before creating the task identify real mandatory CI step names, test names
and required item positions. Include approved inventory and obligations in
the same `new` call. This example assumes a protected verbose unittest step.
Use real T3 parent thread and environment IDs. Omit and report missing
identifiers, never invent them. If a hard token limit must cover the whole
task, obtain the parent thread and authorized measurements before dispatch.
An unbound parent is absent from child-only totals.

```bash
ap new "$PWD" --goal "$goal" --owner "$owner" --review-policy strict \
  --thread-id "$thread_id" --environment-id "$environment_id" \
  --acceptance '{"inventory":[{"step":"test","tests":["test_suite.T.test_required"]}],"obligations":[{"id":"first","item":1,"step":"test","critical":true}]}'
```

Inspect `acceptance.criteria` after verification. Require current protected
checks and uniquely passing named tests. Only Go JSON supports mandatory
named subtests. Verbose unittest can prove individual test methods but
cannot establish a complete inventory of passing subtests. Require complete
inventory for all requested names. Inspect skips, truncation,
cache hits, empty runs and errors even on exit zero. A skip allowance never
turns a skipped required case into a pass. Unverified or rejected critical
criteria block item acceptance or final delivery. Report noncritical gaps.
Use `ap evals mutate --suite regression` only as a bundled sensitivity check.
It cannot prove coverage of the checkout or replace the parent gate.

For required CLI behavior use a named, protected check that fails on a
wrong result. If the step is `cli-help`, include
`{"id":"help","step":"cli-help"}` in the creation-time `obligations` array.
Reviewers see step status, exit, stream presence and criterion status.
Keep raw output private. See [format evidence](roles.md#review-packets)
for `gofmt -l`, which can exit zero with differences.

## Boundary checks

When the project opts in, inspect its trusted adapter and expected results
before starting. A mandatory step in the repository's `.llm/verify.json`
can look like this.

```json
{"steps":[{"name":"edges","cmd":"python3 -B adapter.py","blocking":true,"boundary":"oracle.json"}]}
```

Keep all other required checks. The oracle path is checkout-relative and
pinned automatically. Include it if specifying `protected_inputs`.
Inspect `ap boundary-cases` for the full ordered JSON batch sent to the
adapter on stdin. Exercise the real project operation for every case.
For example, with a project wrapper `render(rows, fail_output)` in scope,
the adapter can end with

```python
import json
import sys
results = [render(c["rows"], c["fail_output"]) for c in json.load(sys.stdin)]
print(json.dumps(results))
```

Return one JSON array in order, exit zero and keep stderr empty. Map
invalid input and simulated output failures to testable results. Compare
against an independently authored UTF-8 JSON object with exactly one
expected result per name. The cases are `repeat` (first and last),
`conflict`, `duplicate`, `overlap`, `escaping` (including control characters),
`empty`, `invalid`, `large` (1024 rows) and `output_failure`. Keep the oracle,
expanded expected array and response each within 16 KiB. Summarize large
results consistently. Normal command policy, timeout and input pins apply.

Full `mutate verify` runs the adapter when it reaches the configured step.
An earlier blocking failure skips it and produces no boundary results or
replay. Missing, stale or mismatched proof blocks approval. With authorization use
`mutate verify --save-regressions` on a full run to preserve a confirmed
mismatch on unchanged inputs. Only a recorded mismatch with a `regression`
artifact ID has a replay. Inspect the failed case names. Read the private
replay batch via
`ap artifact "$id" --name "regression-$verification_id.json"` using the
returned verification ID. Feed the decoded `content` string to the adapter
on stdin for authorized reproduction. Keep the full order to expose state
leaks. The CLI writes no regression file into the checkout. Reverify fully
after repair. Projects without this step retain their existing checks.

## Common gates

1. Read `ap stage-report "$id"`. Use `mutate start 4` for a new step (replace
   4 with the expected step). Continue an in-progress step without starting
   it again. Report blockers immediately.
2. Review effective instructions, plan, scope, changes and outstanding jobs.
   Apply task restrictions, repository rules and CI, local/project, organization,
   then global guidance. Inspect `ap config "$id"`, including the manifest,
   required checks, timeouts and instructions. Compare with actual CI.
   Only add trusted checks. `new --restrictions '{"required_steps":["test"]}'`
   can require an existing check. If configuration is missing, inspect
   `ap config "$id" --scope local` and merge an authorized complete layer with
   `mutate config --scope local --value "$json"`. This replaces the layer.
   Local is checkout-specific, project spans worktrees. Do not silently
   change shared defaults, exclude inputs or weaken required checks.
   Revalidate policy after edits or takeover and before approval or execution.
   Recheck effective commands, including local and optional checks, and the
   scripts they invoke. The clean checkout pins mandatory repository checks,
   instructions, CI and referenced verification inputs. Static checks pin
   local Python `-m` resolution (including absent local modules, package
   initializers and entry points), wrapped scripts (including `uv run`) and
   local Node preloads (`-r`, `--require`, `--import`, `--loader` and
   `--experimental-loader`, including equals forms). They recursively inspect
   and pin files loaded via `source ./file` or `. ./file`. Use explicit in-tree
   paths. Inspect dynamic loads and transitive imports separately.
   Use only audited Git queries. Reject unknown Git subcommands, writes such as
   `read-tree`, `checkout-index` and `sparse-checkout set`, `go env -w` or
   `go env -u` and pip mutations, including
   `config set`, `unset` and `edit` via versioned pip, Python or uv.
   Stop on a changed pin or unsafe command. A local override cannot repair
   a broken baseline.
3. Reconcile all outstanding children, including writers and fixers, before
   the parent runs `mutate verify` with no filters. For review steps, verify
   **before** dispatching any review packets. Keep that verification current
   through review and finish. Reconcile reviewers when they return without
   automatically verifying again. Every new verification invalidates existing
   packets even on an unchanged tree. If a recheck is needed, run the full
   gate, rebuild any required index and obtain fresh reviews before finish.
   Read every result and the stored check artifact. Require a
   fresh full pass with `green=true`, zero exit and all mandatory checks run.
   Run, HEAD, fingerprint and config must match before and after verification.
   All applicable settings layers, including shared ones, must stay current
   through acceptance, review and finish. On drift inspect config and rerun
   the full gate.
   Run checks in the foreground only. Stop on timeout or surviving background
   processes and confirm termination. Require nonzero test discovery even on
   exit zero. Recognized unittest runs need a positive reported count.
   Report skips and unavailable tools. Diagnostic checks (`--only NAME` or
   `--local`) supersede prior green evidence. Keep checks read-only and
   generator-free. Run authorized formatters or generators separately,
   inspect their diff, then rerun
   full verification. Reverify after writes, repairs, takeover, interrupted,
   partial or stale checks and whenever evidence is uncertain.
4. Resolve findings, finish only the active step with
   `mutate finish 4 --note 'Scope inspected and regression passed'` using the
   actual step and evidence. Every finish except -1 requires current green
   evidence. Read the returned report or `ap stage-report "$id" --step 4`.
   Report step, result, elapsed time, verification ID and failures, attempts,
   roles, `decisions`, changed paths, risks and next action. Report
   `child_usage` and `parent_usage` separately with `measured`, `expected`,
   `coverage` and `missing`. With explicit access, use
   `ap stage-report "$id" --step 4 --database "$db"` for missing parent usage.
   Count only unambiguous parent turns wholly within the step and one run.
   Preserve incomplete or unknown coverage and report null totals as
   unknown. A terminal finish releases reservations. Do not rerun a
   completed step.

## Discovery and planning

- **-1** If bootstrap is needed, dispatch a read-only `bootstrap` scout.
  Collect proposed project map and checks externally. Finish on its current
  evidence before changing configuration. Never scaffold service files.
- **0** Inspect callers, contracts, Git state and CI. Supply missing trusted
  checks via local config, for example a step with name `test` and command
  `python3 -B -m unittest discover` in a unittest project. Verify the baseline.
  Diagnose failures before proceeding. Do not hide a red baseline.
- **1** Clarify goals, tradeoffs, constraints, acceptance and open decisions.
  Save a concise rationale with `mutate artifact --name design.md --content "$design"`.
  Use `research` for optional read-only discovery in 0 through 2.
- **2** Write the agreed approach, risks, tests and rollback strategy followed
  by unique positive numbered sections. Put exact relative paths first,
  dependencies before checkboxes and all tests in scope. Example section

```markdown
### Task 1: Prevent duplicate retries
**Files:**
- Modify: `billing/retries.py`
- Test: `tests/test_retries.py`
Depends on: none
- [ ] Demonstrate duplicate delivery and guard retries.
- [ ] Run the regression and check existing callers.
```

Store the complete text using `mutate plan --plan "$plan"`. Use
`Depends on: 1, 2` where applicable. Let the CLI derive work items.

Each unfinished section starts with a `**Files:**`, `Files:` or `**Files**:`
block. Use contiguous `- Create:`, `- Modify:`, `- Delete:`, `- Test:` or
`- Create / Modify:` entries with individually backticked paths separated
by commas. Add `- Read:` for inputs and `- Resources:` for exclusive
resources such as `port:8080`, `db:test` or `build:out` using the same
backtick syntax. Keep all effects in the leading block. Declare shared
test files under a single writer. Use `Parallel group: none` after the
block for unknown effects. Do not repeat file entries later in the section.

Apply these rules to every Files path and writer `--file` argument.

- Use checkout-relative paths matching Python `[\w./+@-]+` in full.
  No spaces, globs, empty components, `.`, `..` or `.git` (any case).
  Use new paths under directories or existing regular files with one link.
  No symlinks or aliases. Within a scope or parallel batch reject duplicates
  and file/ancestor conflicts after case folding and NFC normalization.
- Every component must pass `sensitive_name`. It rejects names altered by
  redaction and these case-insensitive matches, including in directories
  and ordinary source files such as `tokenizer.py` or `tests/test_secrets.py`.
  - Substrings `secret`, `credential`, `password`, `token`, `transcript` and
    `chat` followed by `history` or `log` with an optional hyphen, underscore or space.
  - Exact names `.ssh`, `.aws`, `.gnupg`, `.npmrc`, `.netrc`, `.pypirc`, `.git`,
    plus `.env`, `messages` or `conversation` alone or followed by a dot and suffix.
  - Prefixes `id_rsa`, `id_ed25519`, `id_ecdsa` and extensions `.pem`, `.key`,
    `.p12`, `.pfx`, `.jks`, `.keystore`.

- **3** Validate the entire plan before finishing, including sections beyond
  the first batch. Require checkboxes in each section and some unfinished
  work. For each unfinished section check its leading Files block, safe
  paths and dependencies on earlier sections only. Existing work items must
  be untouched and match the unfinished section numbers in order.
  Run full verification on the initial plan. Then reserve two independent
  `plan-review` attempts with distinct host tasks, one `--lens completeness`,
  one `--lens scope`. Use [review-batch](roles.md#review-commands) for both
  or `review-prepare --review-context` per lens to override automatic
  excerpts with parent-approved source ranges. Hold inputs stable
  through both reports. Adjudicate findings against the current plan. When
  changes are needed and jobs are idle, use
  `mutate plan --revise --plan "$replacement"`. This consumes one revision
  and retains prior versions. Inspect the revised plan and run fresh full
  verification before dispatching **both** lenses again. For every version,
  including the first, wait for both fresh completed records on the same
  inputs, resolve findings and revalidate policy. Only then record
  `mutate decision --scope plan --verdict approved --reason "$basis"` for
  that version. An earlier approval cannot cover a later reviewer result.
  Stop if approval is missing or superseded. If `finish 3` rejects the plan,
  stay at 3, revise it, reverify and repeat both reviews and approval.

## Step 4 groups

For a new planned task use `--strategy auto` unless the user chose a
specific policy. Keep device routes and access separate from this choice.
For example, with an approved plan, device profile and collective acceptance
authorized for independent work, use the following in the bound parent.

```bash
ap new "$host_workspace" --mode from-plan --goal "$goal" --owner "$owner" \
  --thread-id "$thread_id" --environment-id "$environment_id" --plan "$plan" \
  --strategy shared --collective-acceptance --routes-file "$routes" --route-source "$approval_ref"
# Set id and generation and initialize mutate from SKILL.md. Check requirements first.
mutate decision --scope plan --verdict approved --reason "$basis"
mutate start 4
ap execution "$id"
```

Use the same creation call with `--strategy isolated` and no collective
flag for individually attributed patches. Use `--strategy sequential` to
run each item alone. Include task-specific budgets and acceptance checks
at creation. Never enable collective acceptance implicitly. It permits
an aggregate scope check and cannot prove individual authorship. Never
advertise `canAttributeChangedFiles` without independent host evidence.
Use `--require-isolation` with auto to exclude shared parallelism.

Inspect the plan, dependency barrier, disjoint writes, reads, exclusive
resources and available slots before each group. At most three independent
writers may start. One ready item runs sequentially in the parent checkout,
even after uncommitted integration. Use `preview-group` and `reserve-group`
for every planned implementer with an execution policy, including retries,
singletons and sequential execution selected by `auto`. Host attribution
does not permit direct dispatch. For two or more eligible items an
unavailable explicit strategy blocks launch. Auto records the chosen mode
and reason. Keep the selected mode fixed through recovery.

For native isolation first obtain the [clean probe](roles.md#native-worktree-evidence).
Keep the original checkout permissions and file creation policy for the
parent CLI and child worktrees. If private logs need a separate `umask`,
scope it to creating the output files outside the checkout in a subshell.
Run Pipeline commands from the original shell. Integration checks exact
file modes, including permissions that Git patches do not encode.
Set `worktree` to its evidence JSON. Leave it unset when no probe is needed.
Use the same host data, per-writer estimate and retry rationale on both calls.
Inspect the preview including members, files, deferrals, baseline, reason,
attribution, target and budget before reserving.

```bash
inputs=(--capabilities "$caps" --host-workspace "$host_workspace")
if [[ -n ${worktree:-} ]]; then inputs+=(--worktree "$worktree"); fi
if [[ -n ${estimate:-} ]]; then inputs+=(--estimate "$estimate"); fi
if [[ -n ${retry_reason:-} ]]; then inputs+=(--retry-reason "$retry_reason"); fi
preview=$(ap preview-group "$id" "${inputs[@]}") || exit 1
printf '%s\n' "$preview"
# After inspection, retain the exact JSON. Stale previews require a fresh decision.
printf '%s' "$preview" | mutate reserve-group "${inputs[@]}" --preview -
```

1. Take `group` from `group_id`. The closed `requests` list reserves
   every member. For each original `request_id` set `request` and call
   `mutate begin-submission --group-id "$group" --request-id "$request"`
   once immediately before the native call. Verify the returned scope
   and launch fields. Add the bounded writer task, launch asynchronously
   and record its typed running receipt immediately as in roles.md.
   For isolation bind the clean native child checkout before any edit.
   Send every group member before waiting. Never add another writer.
   Stop submitting on ambiguity or launch failure and use recovery.md.
2. Follow T3 completion notifications. Record each native terminal receipt
   in any order. Inspect problems, pending dispositions and residual edits
   with `ap recovery "$id"` and `ap execution "$id"`. Inspect the actual
   working trees, staged, unstaged, ignored and untracked paths. A failed
   group needs reconciliation before retry. Preserve every checkout.
3. After all writers complete successfully run **one** parent gate.
   For shared or sequential use `mutate verify`. For isolated use
   `mutate integrate --group-id "$group"`. The latter checks the saved
   patches, preflights the ordered combination, journals the intent,
   applies it to the parent and runs full verification. Do not manually
   apply patches. Inspect the combined diff, all required checks and
   applicable criteria for every group member. On a failed gate inspect
   and repair within scope, then run fresh full verification. For isolated
   failures follow [isolated group recovery](#isolated-group-recovery).
4. On a fresh pass and parent approval run
   `mutate accept-group --group-id "$group" --reason "$basis"`.
   Require `accepted=true` for the entire group. Inspect `ready` and
   recompute the next preview on the new baseline. Clear stale probe
   evidence. Never commit just to enable another parallel group.

### Isolated group recovery

Use `mutate reject-group --group-id "$group" --reason "$basis"` only as
the live owner after a failed preflight leaves the saved patches unusable.
Confirm the latest isolated group is still at `preflight`, all members
completed successfully, no jobs or checks are running and the parent is
at the exact clean baseline. Reconcile failed or unfinished attempts in
[recovery](recovery.md#interrupted-groups). Never reject after integration
intent, integration or an acceptance decision.

Rejection records `integration_rejected_v1`, marks all attempts in the
group failed with a disposition and returns their items to `retry`. It
preserves checkouts, receipts and patches. Verification becomes stale and
spent attempts still count. Count `task_retries` before retrying and obtain a
fresh preview and reservation within the remaining budgets. At exhaustion
checkpoint and report partial.

After integration, inspect the latest full verification on the current
parent tree. A failed full gate or a pass with an unmet critical criterion
for the task or a group member permits a scoped repair. Advisory criteria
and obligations for later items do not qualify. Count `verify_repairs`
before repair. Dispatch a `fixer` in the parent checkout for the affected
`--item-id` with `--file` limited to its planned paths.

If the fixer returns partial, inspect its edits and follow the
[discard procedure](roles.md#launch-and-typed-host-transfer). After
reconciliation retry the fixer for that same item within retry and spend
limits, even if the tree now passes. This retry does not reopen other
members. Require a successful fixer and a fresh full `mutate verify`
before `accept-group`. Never reapply the patches.

## Implementation and review

- **4** Follow Step 4 groups for planned tasks with an execution policy,
  including single-item groups. For legacy tasks or quick mode inspect
  `ap batch "$id"`, use the individual dispatch protocol in roles.md,
  verify and use `mutate accept --item-id "$item" --reason "$basis"`.
  At `finish 4` the current tree fingerprint must match the last parent-accepted
  verification. A later green check cannot authorize extra edits.
  Never rerun accepted items. A direct quick fix with no attempts is accepted
  by finish after verification.
- **4.5** Audit the integrated diff and edge cases against the goal. Inspect
  configured [boundary checks](#boundary-checks). Repair regressions within
  scope, run the full gate and summarize remaining risk.
- **5** Cover all five lenses in roles.md. **6** Run dedicated `smells`.
  **7** Run independent `external-review`. **8** Run fresh `implementation`
  and `quality` reviews focused on integration and unresolved risks.
  Start each on green evidence. While idle, before the first dispatch in
  each round, build the index using the review-only range rules above when
  applicable. Use `mutate review-index --impact behavior` for behavior changes
  (other impacts include logic, contract, refactor, docs and broad).
  Before indexing check for sensitive data and inspect `git ls-files -v`.
  Lowercase tags (assume-unchanged) or `S`
  (skip-worktree) block review. Preserve edits and stop for resolution.
  Inspect the private patch, omissions, paths, untracked files and delta via
  `ap artifact "$id"` and `ap artifact "$id" --name "$name"`.
  Check `ap review-next "$id"`, decide any [Step 5 carry](#step-5-review-policy),
  then [reserve and deliver](roles.md#review-commands) each missing packet
  with `--compact --review-transport auto` where supported.
  Require a fresh child per attempt. Inspect automatic `excerpts` and
  check facts. For missing dependencies use authorized source lines via
  [`--review-context`](roles.md#review-packets). For missing check evidence
  inspect the protected step and criterion. If verification must change,
  reconcile all attempts and repeat the full gate and index before fresh
  reviews. A reviewer can flag gaps
  but cannot authorize paths. At Step 7 inspect concrete counterexamples,
  predicted versus expected behavior and missing regression tests.
  Preserve retry limits, current checks and the full change under review.
  Reviewer dispatch and finish require the active step's index matching
  task, run, HEAD, fingerprint and configuration. After takeover or changed
  inputs, verify again, rebuild the index and rerun all required roles.
  `since_previous` compares indexes within the same step and run only.
  Suggested lenses help focus attention. Every required role needs current
  evidence even when the delta looks narrow.

### Step 5 review policy

Strict is the default. Strict and critical require fresh reviewers. A
creation policy of `standard` (documentation or simplification)
or `extended` (documentation) permits one-step carry at Step 5. Inspect
the previous authenticated reviewer and both complete ordinary indexes
in the same run. The prior scope and dependencies must be unchanged except
for a proven, unstaged leading Python comment change outside that scope.
Reverify, rebuild with `mutate review-index --impact comment`, then, if
eligible, use `mutate carry --role documentation --reason "$basis"`.

`new --review-policy adaptive` is opt-in and unavailable for eval or
`--benchmark`. The first round requires all roles. For a later narrow edit,
run full verification and rebuild the index while idle. Include accurate
`--impact` labels on both indexes, repeating for mixed edits. The union
of labels and verified changes determines which roles must be fresh.

| Supported delta | Minimum fresh review |
| --- | --- |
| `docs`, simple prose in README.md or Markdown under docs/ | documentation |
| `tests`, assertion-only Python test functions in `test_*.py` at root or under `tests/` with unchanged imports | testing |
| `refactor`, equivalent expression including extracting or inlining a returned local | quality, implementation |
| `logic` or `behavior`, changed supported expression | quality, implementation, testing |

Both comparisons must be against HEAD with at most 32 unstaged tracked
regular file modifications, each at most 16 KiB. Expression proof covers
one private arithmetic or comparison helper with a stable signature in a
`_name.py` file at root or directly under src/, lib/ or internal/. Test
imports must resolve to these tracked helpers. Calls require the matching
number of integer literals.

Even prose can supply public CLI output. For every impact, the pipeline
checks all tracked files except the unchanged, pinned `.llm/verify.json`.
Unchanged files also count toward the 32-file and 16 KiB limits. Alongside
supported helpers, tests and prose, some stable Python numeric helpers
and simple Go functions returning integer constants can remain in scope.
Unknown consumers, including shell wrappers, require fresh reviews.
Public, critical, ambiguous
or unsupported changes require all roles. A critical index blocks later
carry. Check the plan, configuration,
original receipt and check, dependency hashes and current green evidence.
Changed excerpt sources block reuse of the affected review.

Inspect `eligible_carries` and `fresh_required` with `ap review-next "$id"`.
For each justified eligible role explicitly run
`mutate carry --role "$role" --reason "$basis"` before reserving children.
Recheck `missing`. A subsequent verification invalidates carried credit.
Do not chain carry, transfer it across a takeover or apply it to critical,
uncertain or disputed impact. On refusal obtain a fresh review. Always keep
mandatory reviewers independent and inspect remaining roles with
`ap next "$id" --view diagnostic`.

In a local replay after five initial reviews, a supported docs and tests
edit required five fresh roles under strict and two under adaptive
(documentation and testing) after explicit carries. Changing a test
import required all five again. These counts measure that fixture only.

During reviews keep the plan, index, workspace, configuration and review
artifacts fixed. **Adding a review with `mutate reviews` changes the input
snapshot**, even after all children return, invalidating evidence needed at
finish. Capture each sanitized report in its typed terminal receipt summary
and, for longer text, `mutate artifact --name "$unique" --content "$report"`
(plain text). Link findings to the agent. Archive a typed copy with
`mutate reviews --name "$unique" --content "$report"` only after finishing
that step and before the next snapshot, while still owning the task. On a
terminal step retain plain reports before finish. Names are single-use.

## Findings and delivery

Record concrete issues on the active step, for example
`mutate finding --severity major --agent-id "$agent" --path billing/retries.py --line 27 --summary "$issue"`.
Use the registry agent ID. Reproduce and adjudicate each one with
`mutate verdict --finding-id "$finding" --verdict confirmed --reason "$basis"`
or `rejected` with counterevidence. Resolve confirmed findings through
a plan revision at 3 or an authorized scoped fixer at 4, 4.5 or 5 through 9.
Inspect the fix and reconcile all children. Start a new full verification
after the finding, its latest confirmation and all repairs, including repair
counter bumps, plan revisions and fixer results. Only then record `fixed`
with green evidence. Rebuild any required index. At adaptive Step 5,
ordinary confirmed findings marked `fixed` against this same verification
can qualify for the carry procedure above. Critical or blocker findings
require fresh reviews even after a fix. Rerun all roles without valid
credit on fresh packets. Open or confirmed findings block advancement.

Mark only genuine low-risk suggestions with
`mutate finding --suggestion --severity minor --summary "$issue"`.
Inspect the original evidence. A parent can record
`mutate verdict --finding-id "$finding" --verdict advisory --reason "$basis"`
on unchanged inputs. Reassess after drift. Group duplicates with
`--duplicate-of "$original"` for inspection and adjudicate each finding
individually. Do not dispatch cosmetic-only fixes.

Use `mutate bump --counter verify_repairs --reason "$cause"` before a repair
cycle. Count `task_retries` for writers and legacy retries (two per step).
New packet tasks use automatic [review retry accounting](roles.md#review-retries).
Count `review_rounds` before each round. Repair cycles and review rounds
each have a separate limit of three per step. Plan revisions count
automatically up to three. Respect tighter task limits. At exhaustion,
checkpoint and report partial.

Keep HEAD, configuration and implementation unchanged through `finish 10`.
Full, from-plan and eval bind them at `finish 8`. In pr-only, confirm the
reviews or authorized waiver cover the current implementation before
`start 9`, which binds both the reviews decision and implementation.
`finish 9` and `finish 10` recheck these bindings. A superseding reviews or
handoff decision blocks completion. The comparison covers the index, working
tree and non-ignored untracked files. Only plain documentation meeting both
conditions is exempt.

- Root `README.md`, `CHANGELOG.md`, `CONTRIBUTING.md` or files under `docs/`
  ending in `.md` or `.rst`, case-sensitive.
- Paths must pass `batch.valid_path` with no dot-prefixed components or
  symlinks. Existing files must be regular, single-link and non-executable.
  If indexed, require ordinary `H 100644` entries in `git ls-files --stage -v`.

Apply this limit to fixers as well. Run fresh full verification after
documentation changes. On source drift, stop and preserve the changes.
With authorization restore the reviewed state and verify again, or obtain
a new review of the changed implementation in a separate authorized task.
Fresh verification alone cannot replace the bound review evidence.

- **9** For full and from-plan, finish step 8 before obtaining handoff
  approval. Record it before starting 9 with
  `mutate decision --scope handoff --verdict approved --reason "$basis"`.
  Apply the mode-specific prerequisites before starting 9. Dispatch `docs`
  only for authorized exact paths. Check documentation against behavior,
  preserve decisions once, inspect the diff and run the full gate again.
- **10** After `mutate start 10`, start a new `mutate verify` and inspect
  the green result. A check started before step 10 cannot close it.
  Prepare a human-readable local draft with scope, relevant decisions,
  tests, limitations, rollback, risks and next action. Store it with
  `mutate draft --name "$unique" --content "$draft"` and check
  `ap draft "$id" --name "$unique"`. The latest draft must be nonempty
  and bound to this active step, task, run, HEAD, fingerprint, config
  and verification ID. After rechecking even an unchanged tree, write a
  fresh draft under a new name on the latest full pass. Report the task ID,
  workspace, branch and evidence. Leave integration and publication to a human.
