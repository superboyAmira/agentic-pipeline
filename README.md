<p align="center">
  <img src="docs/assets/banner.svg" alt="Agentic Pipeline — Durable Multi-Agent Orchestration for T3 Code" width="100%" />
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-22c55e?style=flat-square" alt="License: MIT" /></a>
  <img src="https://img.shields.io/badge/Python-3.11%2B-3776ab?style=flat-square&logo=python&logoColor=white" alt="Python 3.11+" />
  <img src="https://img.shields.io/badge/Dependencies-Stdlib%20Only-6366f1?style=flat-square" alt="Stdlib Only" />
  <img src="https://img.shields.io/badge/Platform-macOS-111827?style=flat-square&logo=apple&logoColor=white" alt="macOS" />
  <img src="https://img.shields.io/badge/Host-T3%20Code-0ea5e9?style=flat-square" alt="T3 Code" />
  <img src="https://img.shields.io/badge/Storage-SQLite%20WAL-0284c7?style=flat-square&logo=sqlite&logoColor=white" alt="SQLite WAL" />
  <img src="https://img.shields.io/badge/Dashboard-127.0.0.1%3A8765-10b981?style=flat-square" alt="Local Dashboard" />
</p>

# Agentic Pipeline

Keep a T3 Code task across chats and process restarts. The parent uses a local
JSON CLI to record decisions, workspaces, attempts and verification. A fresh
chat can find the task, inspect the actual checkout and continue from the
first unfinished step. The CLI stores its state outside managed repositories.

## Architecture at a glance

```mermaid
flowchart LR
  User["Developer"] -->|"$agentic-pipeline full / resume"| T3["T3 Code Parent (Astra High)"]
  T3 -->|"JSON CLI (leases, gates, receipts)"| CLI["agentic-pipeline CLI"]
  CLI -->|"atomic transactions"| DB[("SQLite WAL Registry & Artifacts")]
  T3 -->|"delegate_task (auto / plan / worktree)"| Children["Child Agents (Writers, Readers, Reviewers)"]
  Router["model-router CLI"] -->|"scan + recommend"| Config["~/.config/agentic-pipeline/routing.json"]
  Router -->|"custom endpoints"| OC["~/.config/opencode/opencode.json"]
  Config -->|"freeze routes on new + compact limits on next"| CLI
  DB -->|"read-only WAL snapshot"| Dash["Local Analytics Dashboard (127.0.0.1:8765)"]
```

## Pipeline lifecycle

```mermaid
flowchart TD
  S0["Steps -1..0: Bootstrap & Research (read-only)"] --> S1["Steps 1..2: Brainstorm & Plan (Parent)"]
  S1 --> S3["Step 3: Plan Review (completeness + scope)"]
  S3 --> S4["Step 4: Parallel Execution (up to 3 Implementers: auto / shared / isolated / sequential)"]
  S4 --> S45["Step 4.5: Diff Audit & Mandatory Verification"]
  S45 --> S5["Step 5: Agent Review (5 JSON lenses)"]
  S5 --> S6["Step 6: Code Smells Review"]
  S6 --> S7["Step 7: Independent External Review"]
  S7 --> S8["Step 8: Fresh Critical Review (implementation + quality)"]
  S8 --> S9["Step 9: Docs Update"]
  S9 --> S10["Step 10: Local Handoff (manual PR)"]

  S45 -. "confirmed defect" .-> Fix["Scoped Fixer + Re-verify"]
  S5 -. "confirmed finding" .-> Fix
  S6 -. "confirmed finding" .-> Fix
  S7 -. "confirmed finding" .-> Fix
  S8 -. "confirmed finding" .-> Fix
  Fix -. "green evidence" .-> S5
```

## Quickstart

1. **Prerequisites (macOS):** T3 Code with Codex enabled (`gpt-6.3-astra` is
   required for the parent) and at least one second provider for independent
   reviews (for example Antigravity, Claude or OpenCode), plus Bash, Git,
   Python 3.11+ (stdlib only, SQLite with JSON and `unixepoch()`), and
   `~/.local/bin` in `PATH`.
2. **Install CLI, skill and local dashboard:**
   ```bash
   ./install.sh
   ./install.sh check
   ```
   This links `~/.local/bin/agentic-pipeline`, links the T3 Codex skill at
   `~/.codex/skills/agentic-pipeline`, and starts the local analytics
   dashboard on `http://127.0.0.1:8765/` via a macOS LaunchAgent.
3. **Configure global child routing & auto-compaction thresholds** from your
   enabled T3 providers (see [Global routing CLI](#global-routing-cli-and-custom-endpoints)):
   ```bash
   ./model-router-cli/model-router scan
   ./model-router-cli/model-router recommend --goal balanced --apply
   ./model-router-cli/model-router show
   ```
   *(Optional)* Enable local T3 token metering for your profile and OpenCode
   auto-compaction:
   ```bash
   agentic-pipeline --profile personal metering enable
   ./model-router-cli/model-router compact apply-opencode
   ```
4. **Run a task in T3 Code:** open your target repository in a new T3 Codex
   chat (`gpt-6.3-astra`, `high`) and run
   `$agentic-pipeline full <goal> in personal` (or `quick` / `review-only`).
   In a fresh chat, continue with `$agentic-pipeline resume AL-001`.
5. **Keep this checkout** for `./install.sh update`, `./install.sh rollback`
   and `./install.sh uninstall` (uninstall retains task history and worktrees).

## Install for T3 Code

Use a trusted checkout on macOS with Bash, Git and Python 3.11+ including
SQLite with JSON and `unixepoch()` support. No third-party Python packages
are required. Installation also starts a [local analytics dashboard](#local-analytics).

```bash
./install.sh
./install.sh check
```

The installer links the command at `~/.local/bin/agentic-pipeline` and the
Codex skill at `~/.codex/skills/agentic-pipeline` to one versioned release
under `~/.local/lib/agentic-pipeline`. It leaves shell and T3 settings alone.
Keep this checkout for `./install.sh update`, `./install.sh rollback` and
`./install.sh uninstall`. Uninstall retains task data and worktrees. Check
runs an isolated local smoke test. Confirm skill discovery and provider
access separately in a new T3 Codex chat.

The parent uses OpenAI Astra High on the default tier. By default, writers
and independent external review use Astra. Other review and support roles use OpenCode Free
DeepSeek V4.1 Flash high. Check [exact routes and access](skill/roles.md)
before sharing code. A quota failure or missing receipt leaves work
unverified. No automatic provider switch is made.

## Start and resume

Open the intended repository in T3. Give the parent a goal and a profile,
for example `$agentic-pipeline full Fix duplicate invoice retries in WORK`.
The [skill](skill/SKILL.md) drives native T3 operations. The CLI alone
does not start agents, switch chats or create worktrees.

| Mode | Scope |
| --- | --- |
| `quick` | One small fix with verification |
| `full` | Baseline, plan, execution, reviews, docs and local handoff |
| `from-plan` | Execute an approved plan through handoff |
| `review-only` | Review a verified, nonempty change range |
| `pr-only` | Prepare a local draft with review evidence or an authorized waiver |
| `eval` | Run the plan in a disposable checkout |

In a new chat use `$agentic-pipeline resume AL-007` with the same profile,
or describe the project and goal. For direct inspection from any directory,
use the actual ID returned by the search.

```bash
ap() { "$HOME/.local/bin/agentic-pipeline" --profile WORK "$@"; }
ap tasks
ap resume --search invoice
ap recover
ap status AL-007
ap requirements AL-007
ap recovery AL-007
ap agents AL-007
ap history AL-007
```

Discovery leaves ownership intact. Verify the requirements, decisions,
checkout identity, branch, HEAD and local diff. A new owner must reconcile
the previous run, all outstanding T3 requests and interrupted checks. An
expired lease alone cannot establish that a writer stopped. A successful
takeover increments the generation and blocks stale registry writes. Run
fresh checks before accepting results.

A request ID is stored before delegation. If a chat closes before the T3
task ID is saved, look up the original attempt and inspect its work. When
host evidence is unavailable or ambiguous, stop and reconcile manually.
Never reissue accepted work. See [recovery](skill/recovery.md) for proof
formats, heartbeat, pause, handoff and pre-compaction checkpoints.

## Global routing CLI and custom endpoints

```mermaid
flowchart LR
  Providers["Enabled T3 Providers (Codex, Antigravity, OpenCode, Custom API)"] --> Scan["model-router scan / recommend"]
  KB["Research Catalog (models-2026-12-31.md)"] --> Scan
  Scan -->|"--apply (chmod 600)"| Routing["~/.config/agentic-pipeline/routing.json"]
  Routing -->|"auto-frozen into routing_v1"| New["agentic-pipeline new"]
  Routing -->|"target / hard token limits"| Next["agentic-pipeline next"]
```

The standalone [model-router](model-router-cli/model-router) CLI manages
per-profile default routes in `~/.config/agentic-pipeline/routing.json`
(`chmod 600`) without mixing model-selection logic into the core pipeline CLI.
Recommendations come from the verified research catalog in
[models-2026-12-31.md](model-router-cli/models-2026-12-31.md), matched against
the providers currently enabled in T3 Code (using the live T3 bridge inside an
agent session, or local `~/.t3/userdata/settings.json` + `model-manifest.json`
+ `opencode models` from a regular terminal).

```bash
# Scan enabled T3 providers (works from a regular terminal or inside T3)
./model-router-cli/model-router scan

# Recommend a role map (goals: quality | balanced | budget; add --private for direct/TEE only)
./model-router-cli/model-router recommend --goal balanced
./model-router-cli/model-router recommend --goal balanced --apply

# Inspect, tweak individual roles or groups, export, or reset to built-in defaults
# (default output is colorized & grouped by agent role; use --no-color or --json)
./model-router-cli/model-router show
./model-router-cli/model-router set research antigravity:gemini-4-neon@high
./model-router-cli/model-router set critical antigravity:gemini-4-neon@high --fallback opencode:openrouter/anthropic/claude-sonnet-5.6@high
./model-router-cli/model-router export > routes.json
./model-router-cli/model-router reset

# Inspect, tune, or apply OpenCode auto-compaction settings
./model-router-cli/model-router compact show
./model-router-cli/model-router compact set parent --target 120000 --hard 180000
./model-router-cli/model-router compact apply-opencode
```

**Auto-compaction behavior:** `recommend --apply` also saves research-backed
per-model `target` / `hard` token thresholds (keeping sessions below Context
Rot and API price cliffs such as 272K on GPT-6 or 70K standard tokens on
Haiku 5.5). T3 Code itself currently exposes only a global `idleCompaction`
setting rather than per-model limits; `agentic-pipeline next` reads the saved
`parent` thresholds from `~/.config/agentic-pipeline/routing.json` and emits
`prepare_checkpoint` / `checkpoint_before_compaction` before those token
limits are crossed. For OpenCode child models, `compact apply-opencode`
enables OpenCode's native `compaction: {auto: true, prune: true}`.

Register a custom OpenAI-compatible or Anthropic-compatible API endpoint
through OpenCode without storing secrets (export the key variable where T3
starts, for example in `~/.zshenv`, and restart T3):

```bash
./model-router-cli/model-router endpoint add corp \
  --base-url https://llm.example.com/v1 \
  --model coder-pro --key-env CORP_API_KEY \
  --like claude-sonnet-5.6
./model-router-cli/model-router endpoint check corp
./model-router-cli/model-router endpoint list
./model-router-cli/model-router endpoint remove corp
```

Restart OpenCode in T3 so the new `opencode:<endpoint>/<model>` targets
appear in T3's catalog, then run `./model-router-cli/model-router recommend`.

New `agentic-pipeline new` tasks automatically freeze the active global routing
for their profile (`source: global:<profile>:<digest>`). Later edits only affect
future tasks. Pass `new --default-routes` to bypass the global config for a
task, or `--routes-file` / `--routes` to override it. Eval and `--benchmark`
tasks always lock built-in defaults.

### Agent roles and pipeline stages

| Stage | Role | Access / T3 mode | Purpose |
| --- | --- | --- | --- |
| All | `parent` *(fixed Astra High)* | coordinator | Plans, gates steps, builds review packets, adjudicates findings, integrates work |
| `-1`, `0` | `bootstrap` | `read-only` (`plan`) | Discovers checks, manifests, entry points and missing metadata |
| `0`–`2` | `research` | `read-only` (`plan`) | Traces architecture, callers, contracts and constraints before planning |
| `3` | `plan-review` | `read-only` (`plan`) | Audits plan `completeness` and `scope` / parallel safety |
| `4` | `implementer` | `scoped-write` (`default`) | Implements one reserved plan item and runs scoped tests (up to 3 parallel) |
| `4`, `4.5`, `5`–`9` | `fixer` | `scoped-write` (`default`) | Fixes confirmed defects and adds regression tests |
| `5` | `testing`, `implementation`, `quality`, `documentation`, `simplification` | `read-only` (`plan`) | Five independent JSON review lenses over the verified diff packet (`implementation` audits the code written by `implementer`) |
| `6` | `smells` | `read-only` (`plan`) | Probes hidden coupling, broad catches, stale state and fragile assumptions |
| `7` | `external-review` | `read-only` (`plan`) | Independent deep review challenging the full change and earlier verdicts |
| `8` | `implementation`, `quality` | `read-only` (`plan`) | Fresh critical re-review of integration and remaining risk |
| `9` | `docs` | `scoped-write` (`default`) | Updates approved documentation and checks examples against actual behavior |
| `10` | `parent` | coordinator | Final status check and local handoff (PR creation stays manual) |

## Choose child models from JSON

Use [routes.device.json](examples/routes.device.json) as a starting point.
This example keeps Astra High for the parent, code changes, fixes and
external review. Neon High handles plan and internal reviews. Luna Medium
handles bootstrap, research and docs. Change a named preset once to switch
all roles using it. Omitted roles use the built-in defaults.

From the distribution checkout, save the absolute path in `routes`. Use the
current T3 capabilities JSON as `caps`, then inspect the resolved role map
and availability of the targets you will use.

```bash
routes="$PWD/examples/routes.device.json"
printf '%s' "$caps" | ap providers --capabilities - --routes-file "$routes"
```

Supply the file when creating a task. Set `approval_ref` to the nonsecret
reference for this task's authorization, `repo` to the target checkout,
and `goal` and `owner` to the requested goal and unique owner.

```bash
ap new "$repo" --goal "$goal" --owner "$owner" --mode full \
  --routes-file "$routes" --route-source "$approval_ref"
```

The CLI pins resolved targets at creation. Editing the file affects future
tasks only. Omit both flags to restore defaults for a new task. The file
never grants access. See [route consent](skill/roles.md#route-consent)
for the JSON format, fixed modes and fallback rules.

## Workspaces and checks

A new independent task can reuse a clean, free checkout. For a dirty or
occupied checkout the skill requests a T3 worktree and verifies it before
binding. Dependent work needs an explicit base and integration choice.
Uncommitted changes stay in place. Stop on a missing checkout. Reserve
shared resources such as ports and databases separately.

For planned Step 4 work choose `new --strategy auto|shared|isolated|sequential`.
Automatic selection shares a checkout only with trustworthy host attribution
or explicit `--collective-acceptance`. Otherwise it uses proven native worktrees
or runs one writer at a time. Use `--require-isolation` to prevent shared
parallelism. A dependency or one ready item always runs sequentially.
Inspect `ap execution "$id"` and follow the [group commands](skill/workflow.md#step-4-groups)
for preview, fenced reservation, native launches, integration and acceptance.

Stop work before rollback. The installer checks the default product root
for active group tasks across profiles. Supply `./install.sh rollback
--registry-home "$product"` for a custom CLI `--home`, repeating the option
for each additional root. Leave protected tasks on the current release
through closure. Older readers can reject wrapped Codex activity and new
`gofmt` facts. Finish affected tasks before downgrading or resume them on
the matching CLI and skill release. Preserve registries, artifacts and
working copies. Never strip evidence to make an old release accept it.

Follow [the workflow](skill/workflow.md) for task creation, budgets, stage
gates and local delivery. Apply task constraints, repository rules and CI,
project settings, organization settings and global defaults in that order.
A repository can supply `.llm/verify.json` and `.llm/manifest.json`. For a
project without these files, the owner can save trusted checks externally.
For example, in a Python unittest project, set the three shell variables
from the active reservation before running this command.

```bash
ap config "$id" --owner "$owner" --generation "$generation" --scope project \
  --value '{"steps":[{"name":"test","cmd":"python3 -B -m unittest discover"}]}'
ap config "$id"
```

Overrides cannot weaken required checks. Inspect actual CI and invoked
scripts. Static analysis covers identifiable inputs and cannot sandbox
arbitrary project code. A missing baseline or changed pinned input blocks
acceptance. Review legitimate CI changes separately and establish a trusted
baseline before continuing. Partial checks cannot authorize handoff.
The workflow ends locally with evidence and a draft for human publication.

### Boundary regressions

Projects can add a mandatory blocking step to `.llm/verify.json` before
task creation. For example, `{"name":"edges","cmd":"python3 -B adapter.py","blocking":true,"boundary":"oracle.json"}`
uses a project adapter and pinned expected results. Preview the ordered
inputs with `ap boundary-cases`. When full verification reaches the step,
it sends the cases on stdin, including conflicts, duplicates, control
characters and a repeated case.
Mismatch blocks Step 4.5. With authorization, add `--save-regressions` to
a full `verify` to preserve the entire failing batch as a private task
artifact. See the [adapter and replay instructions](skill/workflow.md#boundary-checks)
and [tested example](tests/test_boundary.py).

## Run packet reviews

Use the [parent shell helpers](skill/SKILL.md) with a bound T3 thread.
Start Step 3 or a review step from 5 through 8, verify fully and build the
[required index](skill/workflow.md#implementation-and-review) for 5 through 8.
Inspect missing roles, retries and possible carries before reserving.
Use the actual T3 checkout path and authorized capability catalog. Confirm
the host exposes submitted arguments, native identities, settlement and
complete child activity. For routine reviews use compact output and auto
transport on `review-batch`, `review-prepare` and `review-retry`.

```bash
ap review-next "$id"
mutate review-batch --host-workspace "$host_workspace" --capabilities "$caps" \
  --compact --review-transport auto
```

The [review commands](skill/roles.md#review-commands) reserve up to available
capacity. Use `review-prepare` for one role or lens. Each batch member commits
separately. On exit 1 keep the returned `requests` and reconcile active IDs
with `review-next` and T3. Never resend uncertain work.

Defaults remain full output and direct delivery. With `auto`, add
`--exact-delegation` only when the adapter can demonstrably forward the
exact task to `delegate_task`. This selects direct delivery in one turn.
Otherwise auto selects READY, which requires a clean dedicated child,
an exact `t3_thread_send` and two agent allowances. The CLI never probes
T3. Stop before reservation if the selected path is unavailable.

Submit each returned `launch` or `review_setup` unchanged. Compact READY
defers the packet until successful [setup ingestion](skill/roles.md#verified-packet-delivery).
Inspect the [excerpts and check facts](skill/roles.md#review-packets) before
delivering the packet. Only eligible Codex reviewers may page their own
explicitly truncated input. Bind each submission and complete activity
with `review-ingest`. Triage with `ap review-summary "$id" --compact` and
read `ap review-summary "$id"` in full before adjudicating each finding.

After disposition on packet tasks with `review_retries_v1`, use
`review-retry` with the matching prior request ID from `review-next`.
For older packet tasks, reserve the same role and any plan lens with
`review-prepare` under the legacy aggregate cap. Those tasks have no
per-cause retry record. New packet tasks allow three retries for delivery
failures, two for invalid replies and two for missing evidence per matching
role, lens and material.
An explicit `max_retries` also caps the total. Follow the
[required strategy](skill/roles.md#review-retries) for repeated failures.
Review policy defaults to strict. For ordinary tasks,
`new --review-policy adaptive` lets the parent explicitly carry eligible
Step 5 roles once across a [narrow verified change](skill/workflow.md#step-5-review-policy).
Ordinary confirmed fixes must reference the current green verification.
Every edit, including prose, requires proof that tracked files cannot
expose the change publicly. Tests may call only verified local helpers.
Uncertain impact requires fresh reviews. Eval and benchmarks exclude adaptive.

## Operate the registry

The default profile is `personal`. Use `--profile WORK` consistently for
work data. Each profile has a private SQLite WAL database and checksummed
artifacts under `~/Library/Application Support/agentic-pipeline/<profile>/registry`.
Use a dedicated `--home` outside Git checkouts to relocate the product root.
Keep secrets and transcripts out of inputs. Pattern-based redaction has limits.

| Command using the helper above | Result |
| --- | --- |
| `ap worktrees`, `ap cleanup --dry-run` | Inspect reservations and cleanup candidates without deletion |
| `ap doctor`, `ap backup` | Check integrity or back up SQLite |
| `ap stats`, `ap stats AL-007`, `ap stage-report AL-007` | Inspect usage and coverage. Task operations include native writer and reviewer peak, overlap, permission waits and local phase durations. Missing measurements stay unknown |
| `ap dashboard` | Write a private offline HTML snapshot and return its path |
| `ap serve --port 8766` | Run an additional local dashboard for the selected profile in the foreground |
| `ap import "$repo"`, `ap imports list` | Quarantine bounded legacy evidence for manual reconciliation. Originals stay in place |
| `ap evals --help` | Record and compare offline cases in disposable clones |

Protect artifacts and source separately from database backups. An authorized
`snapshot --opt-in` captures Git-visible text patches and non-ignored untracked
UTF-8 files. Sensitive or unsupported content can cause rejection. Check for
ignored and hidden changes separately. Import grants no ownership. There is
no automatic restore or deletion of working files.

## Local analytics

Open [the dashboard](http://127.0.0.1:8765/) after installation. On a Mac with
an active GUI session, install and update start or restart the user's
`local.agentic-pipeline.dashboard` LaunchAgent. It runs again at login.
`./install.sh check` verifies the running service. Without a GUI session the
agent starts at the next login. Disposable HOME installs skip registration.
Uninstall removes the agent and retains data and dashboard settings.

The service listens only on IPv4 loopback. Local processes can read this
dashboard without signing in. It shows the `personal` profile by default.
The browser refreshes every five seconds from read-only registry snapshots.
The server never scans T3 history. Missing measurements remain unknown.
Expand a task for its stages, child runs and peak writer and reviewer counts.
The model table groups confirmed measurements and labels unattributed runs.

To include other product roots from the same profile or set estimated rates,
create `~/.config/agentic-pipeline/dashboard.json` with permissions `0600`.
Both fields are optional. Replace the example paths, model ID and illustrative
USD rates per million tokens with your own.

```json
{
  "homes": {"trial": "/absolute/path/to/product"},
  "rates": {"example-model": {"input": 2, "cached": 0.5, "output": 4}}
}
```

Use the same directory as `--home`, above the profile. The default root
remains included. Estimates apply only to runs without recorded cost.
Omit `cached` to price all input equally. Otherwise the cached count must
be known. After creating the file, run `./install.sh update` to restart
the agent. Changes to an existing file take effect at the next refresh.
For a separate instance use `ap serve --port 8766 --config /absolute/path/to/config.json`.

## Components and development

| Responsibility | Source |
| --- | --- |
| CLI and installation | [CLI](pipeline/cli.py), [installer](installer.py) |
| Transactions and private storage | [Registry](pipeline/registry.py), [artifacts](pipeline/artifacts.py), [privacy](pipeline/privacy.py) |
| Ownership and resumption | [Lifecycle](pipeline/lifecycle.py), [recovery](pipeline/recovery.py), [workspace](pipeline/workspace.py) |
| Workflow and T3 | [Stages](pipeline/workflow.py), [dispatch](pipeline/dispatch.py), [routing](pipeline/t3.py), [model-router CLI](model-router-cli/model-router), [batches](pipeline/batch.py) |
| Step 4 groups | [Execution policy](pipeline/execution.py), [isolated patches](pipeline/patches.py), [integration](pipeline/integration.py) |
| Review and measurement | [Commands](pipeline/review_commands.py), [packets](pipeline/review_packet.py), [delivery](pipeline/review_transport.py), [impact](pipeline/review_impact.py), [operations](pipeline/operations.py) |
| Verification | [Configuration](pipeline/config.py), [policy](pipeline/policy.py), [checks](pipeline/checks.py), [boundaries](pipeline/boundary.py), [evidence](pipeline/verification.py) |
| Reports and migration | [Analytics](pipeline/analytics.py), [offline dashboard](pipeline/dashboard.py), [local server](pipeline/server.py), [web UI](pipeline/web_ui.py), [evals](pipeline/evals.py), [import](pipeline/legacy.py) |

See the [review efficiency plan](docs/plans/20270101-review-efficiency.md),
[execution modes plan](docs/plans/20261230-execution-modes.md)
and [execution validation results](docs/execution-validation.md).

Run from the distribution checkout with Git metadata available.

```bash
git diff --check
git diff --cached --check
python3 -m unittest discover
```

Restart tests use separate CLI processes and simulated T3 receipts. Validate
an actual reboot and cross-chat host access in the intended T3 environment
before relying on unattended recovery.

[Implementation plan](docs/plans/20261229-pipeline.md) · [MIT license](LICENSE)
