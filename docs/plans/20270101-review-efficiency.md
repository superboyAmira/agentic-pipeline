# Review efficiency and evidence

## Overview
Improve review delivery, context, coordination, repeat selection, boundary testing and retry accounting. Keep SQLite ownership, frozen routing, privacy, settlement and human judgment intact. Local session notes live under the ignored directory `docs/agentic/20270101-review-efficiency/`.

## Context and approach
Base 05c7b5a. Reuse dispatch, review_packet, receipts, workflow and verification with one authority per gate. Python 3.11+ stdlib only. No implicit host calls, routing changes, external services, publishing or global install. Keep existing tasks and single commands compatible. Add each new pipeline module to installer.MODULES in the same task. Work sequentially with regression tests, targeted unittest runs per task and full discovery before handoff. Use temporary homes and synthetic T3 records.

## Compatibility and rollback
Freeze a versioned retry policy on new packet tasks, preserving whether a max_retries override was supplied (including 2). Old tasks without it retain their aggregate limit. Keep legacy receipt parsing and validate new transport proof only on the selected version. Test reopening both task generations. Do not downgrade live tasks with new evidence or policies. Drain them first or resume with the matching release. Preserve the registry and roll back only to a compatible release.

### Task 1: Prove delivery and preserve the reviewer role
**Files** pipeline/review_packet.py, dispatch.py, receipts.py, t3.py, skill/roles.md, tests/test_receipts.py, tests/test_dispatch.py and focused helpers.
- [x] Prefer exact one-turn delivery when supported. Provide role-specific READY fallback instructions and verifiable dedicated clean setup, distinct run and identity, no reset or shared history. Account for setup separately. Bind exact launch packet and submitted activity to the native receipt. Provide reusable deterministic proof construction for the adapter.
- [x] Allow bounded, explicitly truncated own-message paging for eligible frozen Codex reviewers including Sol. Validate strict passive reasoning metadata, page hashes, positions, native metrics and settlement. Reject extra activity. Retain compatible direct and legacy paths.
- [x] Test direct and READY success, wrong history, identity, content, extra tools, malformed markers, truncation and paging. Run targeted tests.

### Task 2: Split retry budgets by verified cause
**Files** pipeline/budgets.py, workflow.py, dispatch.py, lifecycle.py, review_packet.py, guidance.py, tests/test_budgets.py and related tests.
- [x] Derive delivery, invalid reply and missing evidence from recorded outcomes. Limit retries to 3, 2 and 2 respectively per matching role/lens and input. Keep explicit lower aggregate limits, legacy and writer caps, backoff, agent, time and token bounds. Preserve independent 3 plan revisions, 3 verification repairs and 3 review rounds. Require changed strategy for repeat failures and expose actionable guidance.
- [x] Test mixed causes, exhaustion, replay, explicit limits, new inputs and unchanged gates. Run targeted tests.

### Task 3: Build safe role-specific packets
**Files** pipeline/checks.py, review_packet.py, dispatch.py, verification.py, optional context helper, tests/test_checks.py and packet tests.
- [x] Select deterministic bounded relevant tracked HEAD excerpts for plan entrypoints/contracts, callers, neighboring code, tests, CLI usage and docs as appropriate. Keep explicit context, exclusions, redaction and meaningful expansion. Supply goal, comparison and evidence for independent review. Never silently approve incomplete material.
- [x] Capture structured actual check results including exit, stream facts and supported coverage/format metrics. Use a closed allowlist bound to the verified artifact. No raw logs, commands or sensitive data.
- [x] Test role differences, missing/large/private/stale sources, runner output and forged evidence. Run targeted tests.

### Task 4: Add deterministic review operations
**Files** pipeline/cli.py, workflow_commands.py, review_commands.py or equivalent, dispatch.py, receipts.py, tests/test_review_commands.py.
- [x] Add review-prepare, review-batch, review-ingest, review-retry, review-summary and review-next. Prepare required packets and return independent launches bounded by capacity. Use authenticated coverage and active jobs, retain parent decisions, group duplicate findings without altering verdicts. Include cause and strategy in retry preparation.
- [x] Reuse fenced reservations and native receipt validation. Batch mutations must be atomic or explicitly staged as individually fenced idempotent operations with no hidden partial success. Keep previews on read-only snapshots. No T3 calls.
- [x] Test plan and implementation review, busy slots, replay, stale ownership, malformed input, rollback or explicit recovery, deduplication and read-only behavior. Run targeted tests.

### Task 5: Prove adaptive Step 5 reuse
**Files** pipeline/reviews.py, checks.py, workflow.py, workflow_commands.py, guidance.py, related helpers and tests/test_reviews.py.
- [x] Add opt-in adaptive policy. Require fresh documentation for doc edits, testing for test edits, quality and implementation for proven internal refactors, plus testing for logic changes. Require all for public, uncertain, dependency or critical impact. Never trust a label alone. Keep strict default, existing modes and benchmark/eval protections.
- [x] Verify single-hop immutable original role, scope, evidence, tracked dependencies, snapshot and current checks on carry and finish. Surface fresh roles in guidance. Keep later stages independent.
- [x] Test the matrix plus tampering, unsupported changes, mixed edits and stale/missing proof. Run targeted tests.

### Task 6: Exercise boundary cases and preserve regressions
**Files** pipeline/verification.py, review_packet.py, workflow_commands.py, boundary helper and focused tests.
- [x] Integrate deterministic conflict, duplicate, overlap, escaping/control, empty, invalid, large, output failure and repeatability cases into Step 4.5. Opt in via explicit project verification configuration. Use project-supplied expected results in a deterministic local runner invoked as a mandatory blocking check under the existing command, timeout and verification controls. Bind cases and oracle to the checked tree. Mismatch must fail full verification. Missing or stale evidence must prevent approval. Leave unconfigured projects unchanged. Preserve confirmed regressions as runnable cases when authorized, with safe paths and no implicit repository edits. Ask external reviewers for concrete counterexamples.
- [x] Test generation, real sample failures, replay, invalid inputs, redaction, stale and missing evidence, full verification blocking and unconfigured projects. Run targeted tests.

### Task 7: Verify acceptance
**Files** tests, installer.py, changed sources.
- [x] Run python3 -B -m unittest discover, git diff --check and git diff --cached --check. Exercise isolated CLI and packaging. Address failures.
  Final discovery passed all 944 tests on Python 3.12.16. The isolated CLI, installer module list, Python 3.11 grammar, tracked documentation paths and both whitespace checks passed. Four rounds of five review perspectives, a code-smell pass, independent external review and critical review led to additional fixes and regression tests. No global installation or live T3 review launch was performed.

  An offline compatibility check used anonymized event shapes from 23 prior two-turn reviews, including 50 page reads. All matched the delivery grammar at the time of that check. This did not validate the original payloads or measure live review acceptance.

### Task 8: Update documentation and hand off
**Files** README.md, skill/*.md, .llm/manifest.json, this plan.
- [x] Document real commands and limitations, delivery adapter, review policies, retries and regression workflow. Check manifest and links. Keep plan at the existing repository convention under docs/plans.

## Post-completion
Use a separate isolated benchmark to measure elapsed time, rejected reviews, uncached input plus output and defect escapes. Targets of 35 to 40 minutes and less than 5% rejected reviews remain hypotheses.
