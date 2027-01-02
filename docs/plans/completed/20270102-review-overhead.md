# Reduce verified review overhead on T3

## Overview
The Appercept run required manual recovery of two READY turns, repeated large parent outputs and six reviews missing context or checks. Reduce avoidable work without changing evidence, routing or strict review defaults. Session notes live in docs/agentic/20270102-review-overhead/.

## Approach and constraints
Use existing stdlib CLI and registry. No host probing, new services, settings writes, raw log disclosure or implicit retries. Complete tasks sequentially with targeted tests after each. Keep the original task, proof, actual native bytes and verdict binding distinct. Preserve Python 3.11 support. A local replay can measure calls and bytes, not live time or subscription savings.

### Task 1: Verify native T3 review envelopes
Files: pipeline/review_transport.py, tests/test_review_commands.py or tests/test_receipts.py
- [x] Accept exactly one optional T3 prefix "Act as the review sub-agent for this task." followed by two LF on the first Codex review delegation only (READY setup or direct), retaining exact submitted arguments, origin, native activity hash and reply checks. Require nonempty message ID and agent/mcp/bound parent for wrapped direct too. Reject absent or server origin there, preserve unwrapped compatibility. A later READY send must stay unwrapped. Direct paging must prove the actual complete rendered text including the prefix.
- [x] Test through real proof paths including paged direct, two-turn READY, tampering, repeats, wrong origin, second turn and provider. Run relevant suites.

### Task 2: Reduce parent work and avoid unnecessary setup
Files: pipeline/review_commands.py, pipeline/workflow_commands.py, tests/test_review_commands.py
- [x] Add optional auto transport for review prepare, batch and retry. Use direct only on explicit exact-delegation support supplied by adapter, otherwise READY, resolve before capacity and reservation. Preserve direct and ready defaults and binding. No probing.
- [x] Add opt-in compact preparation and summary. Return actionable pending work and exact required launch or setup only once, omit duplicate payload and verbose internals. Preserve retry blockers, partial failure and recovery, carry and unresolved state. Keep full output compatible. Do not truncate actual submission data.
- [x] Test CLI, both paths, capacities, recovery, size reduction and unchanged registry evidence. Run relevant tests.

### Task 3: Improve first-pass evidence
Files: pipeline/review_context.py, pipeline/review_packet.py, pipeline/checks.py if necessary, related tests
- [x] Rank bounded tracked definition excerpts for identifiers used by calls in added code or explicit plan references, including Go receiver methods. Favor definitions over incidental mentions. Preserve mandatory paths, safe reads, limits, deterministic fallback and gaps. Avoid project-specific names.
- [x] Supply compact verified evidence for formatting and named CLI checks on first review. Use existing exit, stream and acceptance observations, add validated gofmt -l cleanliness for known trusted invocation, never raw commands or output. Only claim clean with exit zero and observed empty stdout and stderr. Test dirty exit zero, stderr, redirection, unsupported flags and unknown streams. Keep verification gates unchanged. Reinforce exact packet ID copying on the first attempt without weakening validation or retry-specific changes.
- [x] Test realistic late definitions, irrelevant hits, missing or unsafe data, freshness, successful and dirty formatting and wrong IDs. Run targeted suites.

### Task 4: Verify acceptance
Files: tests/test_review_commands.py or tests/test_reviews.py and session evidence
- [x] Add or exercise a deterministic strict versus adaptive follow-up fixture with changed docs/tests, proven unaffected coverage and conservative fallback. Report observed role counts. Do not broaden carry permissions.
- [x] Measure compact vs normal preparation byte counts on equal inputs. Run full hermetic discovery and diff checks, record results.

### Task 5: Document the operator workflow
Files: README.md, skill/roles.md, skill/workflow.md, skill/recovery.md as needed, .llm/manifest.json
- [x] Document actual host prerequisites, recommended compact commands, direct/READY choice, checks, missing evidence recovery, adaptive limitations and unchanged defaults. Describe rollback by draining affected tasks or resuming with the matching release, preserving evidence (old readers reject wrapped activity and new format facts). Register the tracked plan using repository conventions.
- [x] Check examples and links, run docs and installer tests. Keep the completed plan indexed at `docs/plans/completed/20270102-review-overhead.md`.
