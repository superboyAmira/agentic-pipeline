# Execution mode validation

## Trial design

Run the same Appercept coverage task in three new T3 worktrees at
`1277d391ad06e20df3a6c97e2048f9a72d7129bc`. Preserve the main checkout and earlier
comparison trees. Use identical plan, model routes, acceptance checks, release inputs,
attempt limits and token budgets. Record the requested and observed configuration,
including host capabilities, collective acceptance and any fallback. Mark an unavailable
mode untested and record the reason. Keep trial artifacts outside all three trees.

The [execution plan](plans/20261230-execution-modes.md) defines the release criteria.
The frozen archive contains `PLAN.md` (SHA-256
`ec7dd51e5b91d1a43b07a68cc030a7fae9affa31f52bd337e56728f7490dd8d8`),
`verify.json` (`319cd6d879055cb97a2c04b642d0ed1a87a7b9a288dc7f44191f26a4f6cf0464`)
and `inputs/{original,pilot}/mvp-0/kb`. Verify them from the archive root.

```sh
shasum -a 256 PLAN.md verify.json
find inputs -type f -print | LC_ALL=C sort | xargs shasum -a 256 | shasum -a 256
```

The checksum list digest must be
`bc13f01a88c3692f0785819c96bae16e33cc57b50916d7c1fbf09e55fe3daa02`.
The original release digest is `ff8bc7a1473e0157cf69a2aeca132a9ccb29d305a63ba4641808247ff3316696`.
The pilot digest is `3fec44b70d839b895ddf15ae59eba8ecbcc955a2126a3b124f38e46feabc6099`.
Keep the archive for verification only.

## Operator procedure

1. Follow the [workflow](../skill/workflow.md) and [recovery guide](../skill/recovery.md).
   Use `preview-group` under `auto` to record selection and reason without dispatching
   for absent attribution, a dirty base and overlapping file ownership. Use actual
   capabilities and disposable inputs. Keep those observations separate from trials.
2. For each explicit strategy, capture the preview, reservation and native evidence
   for each request, child run, checkout and settlement. Use the first three independent
   items for the writer comparison. In isolated mode verify distinct child worktrees
   at the pinned base, individual checks, automatic integration and the full parent
   check. Compare the last prerequisite acceptance event with the CLI writer's start.
3. Complete steps 4.5 through 8. Record required review outcomes, requests for shell
   reads, resolved waits, retries, outstanding attempts and unexplained changes.
   Separately cancel a live attempt, reconcile terminal evidence, inspect retained
   edits and verify slot release, disposition and absence of review or acceptance credit.
4. Export `stats TASK`, `agents TASK`, `history TASK` and `execution TASK` from the same
   profile. Cross-check native IDs, exact timestamps and permission events. Use
   `tasks[0].operations` in stats for writer activity, phase durations and coverage.
   Report measured/expected counts, missing values, and parent and child usage separately.
   Count a retry as another attempt. Never infer permission counts from wait duration.
5. For native intervals [start, end), subtract the latest start from the earliest
   end and clamp to zero to obtain the three-way overlap. Require a positive result
   for three concurrent writers. For peak concurrency process ends before equal
   starts. Count all writer attempts for the sequential ceiling. Missing endpoints
   leave concurrency unknown. A reservation or a running status cannot prove overlap.
   Compare elapsed time only across completed trials with matching scope and settings.

## Offline content and mutation checks

Use Python 3.11+ from the Pipeline checkout with the candidate's local Go toolchain
and dependencies already cached. Use only trusted source snapshots. The helper runs
their build, CLI and tests in a temporary copy with local toolchain selection, workspace
discovery disabled and `GOPROXY=off`. It rejects symlinks. Set `CANDIDATE` to a trial
root, `ARCHIVE` to the frozen archive and `RESULT` to a new output path outside both.
Inspect `mvp-0/internal/application/commands_coverage.go` for the completed report variable
and a unique statement immediately before format selection. Supply the identifier in
`REPORT` and the exact statement text in `BEFORE`. Record both for each candidate.

```sh
python3 -m tests.appercept_content "$CANDIDATE/mvp-0" "$ARCHIVE/inputs" \
  --report "$REPORT" --before "$BEFORE" > "$RESULT"
```

The helper validates the archive fingerprint, builds the clean command, then checks
release identity, all six totals and every cell of the 10 practice, 7 category and
32 source rows in **both JSON and Markdown on each release**. It runs the named
tests from the four feature test files uncached in the application package. A failed
control invalidates the trial. The pilot supplies nonempty active sets for the
frozen catalogue below. Each defect starts from fresh valid output and counts once.

| ID | Single edit |
| --- | --- |
| 1 | Zero the first nonzero category active rule count |
| 2 | Clear the first nonempty list of source active rule IDs |
| 3 | Set the first eligible practice to ineligible |
| 4 | Clear rule IDs of the first eligible practice with rules |
| 5 | Clear the first nonempty exclusion reason list |
| 6 | Omit the first category without practices or rules |
| 7 | Increment the active source total |
| 8 | Substitute the release ID for the release hash |
| 9 | Rename release_sha256 to release_hash |
| 10 | Rename totals.active_sources to enabled_sources |
| 11 | Rename categories to category_counts |
| 12 | Rename the top-level sources array to source_rows |

For independent credit require a mismatch at the intended JSON row and field.
For feature credit the helper injects one change into a fresh version of the Go
source, rebuilds and verifies that pilot output matches that exact mutation before
running the feature tests alone. It requires reproducible named failures and reruns
the clean tests after restoring the copy. Inspect failing test names and confirm
causality before publication. Exclude unrelated failures. Missing tests, skips,
timeouts, failed builds, ambiguous injection points and no-ops cannot earn credit.
The summary distinguishes detected, missed and unknown cases. Record the number of
effective output mutations and verified Go injections separately. The union counts
each ID once. An incomplete run exits nonzero and cannot establish the target.
The independent oracle and injection controls never count as feature tests.

## First live trial

The live trial used the same isolated installation for all three parents.
The release was `v1-a58e417b7ff522be50cc933e4169e3a31158405c2a3e90794d617d14aaad439b`.
The routing file matched `examples/routes.device.json` byte for byte.
Budgets allowed 32 attempts, 3 concurrent agents and 2 retries per item or role.
The explicit shared trial authorized collective acceptance. Only aggregate scope
is verifiable in that mode when T3 provides no per-writer attribution.

A separate calibration on the two archived implementations reproduced all 12
effective Go injections on each. The historical Loop feature tests caught IDs 6–8
and the historical Pipeline tests caught IDs 5–12. Both missed the four row
defects. The independent verifier caught 12/12 on each archive. These scores are
separate from the three new runs below.

| Observation | Shared | Isolated | Sequential |
| --- | --- | --- | --- |
| Status, effective configuration and deviations | Shared collective, test repair in step 5 | Isolated, preflight retried | Sequential, Neon alias rejected |
| Writer attempts, retries and timestamp coverage | 4, 0, 4/4 | 4, 0, 4/4 | 4, 0, 4/4 |
| Peak writers and common overlap in seconds | 3, 30.060 | 3, 61.248 | 1, 0 |
| Checkout and integration evidence | Shared scope, aggregate acceptance | 3 child worktrees, 6 files automatically integrated | Single checkout with 4 gates |
| Last prerequisite acceptance and CLI start | 01:23:38.738 / 01:24:08.582 | 01:25:00.370 / 01:25:40.065 | 01:27:52.191 / 01:28:19.918 |
| Elapsed, preparation, integration and check seconds | 410.295 / n.a. / n.a. / 21 | 505.840 / 81 / 2 / 23 | 690.988 / n.a. / n.a. / 37 |
| Parent and child tokens, cost and coverage | 2,199,576 known (5/8) | 2,038,148 known (4/10) | 1,754,728 known (4/10) |
| Steps 4.5 to 8 and review outcomes | 4.5 passed, 0/5 current after test repair | 4.5 passed, 2/5 current | 4.5 passed, 0/5 current |
| Shell read requests and permission wait coverage | 0, 3/3 reviews | 0, 6/6 reviews | 0, 6/6 reviews |
| Outstanding attempts and unexplained edits | 0 / 0 | 0 / 0 | 0 / 0 |
| Original and pilot JSON and Markdown controls | Pass, 49 rows each | Pass, 49 rows each | Pass, 49 rows each |
| Go version, report variable and insertion point | 1.27.1, A | 1.27.1, A | 1.27.1, A |
| Effective output edits and verified Go injections | 12 / 12 | 12 / 12 | 12 / 12 |
| Feature detections, misses and unknown IDs | 8, missed 1, 3–5 | 5, missed 3–5, 9–12 | 7, missed 1–5 |
| Independent detections and independent-only IDs | 12, only 1, 3–5 | 12, only 3–5, 9–12 | 12, only 1–5 |
| Union out of 12 and gaps | 12/12, none | 12/12, none | 12/12, none |

| Additional evidence | Outcome |
| --- | --- |
| Auto preview without attribution | Sequential, item 1. No safe shared or isolated route without collective consent or a probe. |
| Auto preview on dirty base | Sequential, item 1, same reason. The marker was removed and the original preview reproduced exactly. Dirty state was not the only constraint. |
| Auto preview with shared file | Sequential, item 1. Items 1 and 2 declared the same write path. The reason was write conflict. |
| Separate cancellation and reconciliation | One interrupted writer, zero accepted work, zero open jobs or unresolved changes after disposition. See below. |
| Clean install, archive imports and restart | Fresh private install and installer self-check passed. Archive and restart regression suites passed. |
| Final discovery suite and both Git whitespace checks | Passed. See local verification below. |
| Comparability and speed conclusion | All first-trial implementation stages completed. No end-to-end timing comparison because all three stopped at step 5. |

### Review outcome and limits of the first trial

All three sessions reached step 5. None completed the five required lenses
or entered steps 6–8 in this trial. Of 15 received review attempts, none
requested shell access. Initialization involved 3, 6 and 6 additional native
runs respectively. Each exact packet was sent as a new task with fresh context
to its own dedicated child. Including those starts and the isolated probe,
the three arms used 11, 17 and 16 host attempts out of 32 at checkpoint.
The token row counts measured registered child attempts only. Parent, helper
and review usage was unavailable in that export. The later whole-thread
measurements below include those runs.

The testing and quality reviewers requested unchanged context. Expanding
diff context omitted the loader, test helpers and entry point. In the isolated
and sequential arms automatic approval review rejected a retry after two
stage counter increments, of which one had resulted in a retry. No rejected
launch was counted. In sequential mode metering also rejected the executed
Neon High identifier even though the target was Neon with high reasoning.
The affected receipts were never promoted to completed reviews.

In shared mode a fixer addressed four test findings. The resulting 13 feature
tests detected all 12 verified injections in a second measurement. The new
tree requires fresh review. This improvement is recorded separately from the
pre-review measurements below. The stage 4 times including parent overhead
were 557.780, 658.907 and 792.231 seconds. These are individual observations
from concurrent runs on one machine with different generated solutions.

### Independent accounting for the first trial

The registry table above records what the tested version could attribute at
checkpoint. A separate read-only audit used the dedicated T3 parent and child
thread IDs for each arm, including the isolated probe. It aggregated complete
main-agent usage records across each entire thread with the same turn
deduplication as Pipeline. There is one dedicated parent per arm. The parent
turn counts agree with native run counts. Entire-thread totals include setup
and closeout outside individual registry intervals. They cannot repair
ambiguous per-session attribution or change a review verdict.

| T3 usage | Shared | Isolated | Sequential |
| --- | ---: | ---: | ---: |
| Parent | 13,722,677 | 13,369,277 | 11,712,884 |
| Four implementation runs | 1,605,239 | 2,038,148 | 1,754,728 |
| Reviewer runs including initialization | 198,421 | 366,583 | 374,908 |
| Fixer | 594,337 | 0 | 0 |
| Checkout probe | 0 | 24,250 | 0 |
| Input tokens | 16,012,512 | 15,669,763 | 13,716,114 |
| Of which cached | 15,493,897 | 15,017,332 | 13,119,121 |
| Output tokens | 108,162 | 128,495 | 126,406 |
| Input plus output | 16,120,674 | 15,798,258 | 13,842,520 |
| Measured turns including parents | 15/15 | 22/22 | 23/23 |

Cached input is already counted once. No price data was available. Different
stopping points and repairs prevent any conclusion about end-to-end efficiency.
The separate cancellation control and the outer development loop are excluded.

### Content checks at the first review boundary

At step 5 entry we froze the checksums of each candidate module. Each matched
again after measurement. All three implementations used insertion point A,
the variable `report` immediately before `if format == "markdown" {` on
Go 1.27.1 for darwin/arm64. Both release controls matched all six totals and
all 10 practice, 7 category and 32 source rows in both formats. No mutation
had unknown status. The independent check accepted the two headings
`Release SHA-256` and `SHA-256` for the same mandatory field after an initial
false rejection of the latter. Duplicate, incorrect or absent hashes still fail.

The 12 shared feature tests caught mutations in `TestCoverageCommandRealRelease`.
The 13 isolated tests caught them in `TestKBCoverageJSON` and
`TestKBCoverageMarkdown`. The 11 sequential tests caught them in
`TestCoverageCLIRealRelease`. Every feature suite missed the eligibility flag,
the rule IDs of an eligible practice and missing exclusion reasons (IDs 3–5).
The independent verifier is necessary for full coverage in each trial.

### Interpretation of writer measurements

Timestamps are UTC on 31 December 2026. The implementation interval runs from
the first writer start to the dependent CLI writer finish. It includes
intervening parent work. Preparation, integration and verification are separate
journal observations through step 4.5, rounded to whole seconds. They can overlap
the writer interval and must not be added to it. All 12 implementation runs used
Astra High. The three columns use the same order as the trial record.

| Writer metric | Shared | Isolated | Sequential |
| --- | ---: | ---: | ---: |
| Union of active intervals (s) | 330.331 | 341.948 | 456.797 |
| At least two writers (s) | 70.855 | 97.052 | 0 |
| Input plus output tokens | 1,605,239 | 2,038,148 | 1,754,728 |
| Token coverage | 4/4 | 4/4 | 4/4 |
| Permission-wait coverage | 4/4 | 4/4 | 0/4 |

The first isolated preflight rejected a permission mismatch under a private
report umask of `0077`. No parent write occurred. Retrying in the original
checkout environment with `0022` succeeded. All six files matched. A follow-up
change reports the actual and expected modes before writing and retains the
exact tree and index checks. Private output settings should stay local to reports.

### Native cancellation control

At 01:21:52.291 UTC on 2026-12-31 T3 requested cancellation. It confirmed interruption
50 ms later. The child ran for 13.833 s and returned partial text, made no edits
and requested no approvals. Confirmation released the reservation before disposition.
The first terminal receipt put runtime and interaction mode in the wrong field.
Correcting the envelope on the same attempt succeeded. The parent consumed the
terminal evidence after an explicit follow-up when the first turn ended at the
acknowledgement. Both control registries were paused and passed integrity checks.

The tested CLI displayed two of three free slots until disposition, even though
no live job remained. The separate change blocker correctly prevented a new
launch pending inspection. After discard all three slots were available.
The follow-up fix uses the same active-slot count as reservation. A regression
checks that all slots are free immediately on interruption while the independent
change blocker continues to prevent dispatch. The original live measurements
above were collected before both follow-up fixes.

## Second live trial

Three fresh T3 worktrees started at the same pinned commit with the same
plan, routes, verification commands, release data and limits. The clean
installation was `v1-c4f2bcde343ba3d6a06eaef568e5d3256a70f98777a6e5a89a8ae49f4fb36380`.
This cohort includes the permission diagnostic and cancellation fixes.
It also checks the exact observed Neon High identifier against the requested
provider, model and reasoning effort during metering. Earlier rejected
receipts remain rejected.

The parent supplied 16 ranges from unchanged tracked files with each review
request. The range list digest was
`ba101899c2d0e2be6c8b30e9694009fb7669065cf564187e908870deb87f778f`.
Four proposed ranges were excluded before the trial because their containing
files failed the safety checks. The accepted ranges cover loading, eligibility,
validation, command registration and test helpers. Each packet binds the
excerpts to the checkout. Legacy replies do not establish excerpt coverage.

### Implementation and content checks

All 12 writers ran Astra High. Each first group completed before the CLI
writer started. The sequential receipts also put every acceptance between
the end of the preceding writer and the start of the next. The isolated
journal contains three individual patch records and one integration intent
with a matching finish. All three native child worktrees had the pinned
base. Each contributed two distinct files. All six matched the parent
byte for byte after automatic integration.

| Writer metric | Shared | Isolated | Sequential |
| --- | ---: | ---: | ---: |
| Last prerequisite accepted (UTC) | 02:05:37.396 | 02:07:49.170 | 02:11:07.887 |
| CLI start (UTC) | 02:06:13.055 | 02:08:20.154 | 02:11:36.201 |
| First start to CLI finish (s) | 440.111 | 527.124 | 756.603 |
| Union of active intervals (s) | 337.698 | 398.001 | 506.808 |
| At least two writers (s) | 94.986 | 106.084 | 0 |
| Three simultaneous writers (s) | 48.769 | 65.773 | 0 |
| Peak writers | 3 | 3 | 1 |
| Writer input plus output tokens | 1,580,117 | 2,114,896 | 1,715,979 |
| Writer timing and token coverage | 4/4 | 4/4 | 4/4 |
| Named feature tests | 14 | 13 | 13 |
| Effective mutations and confirmed injections | 12/12 | 12/12 | 12/12 |
| Detected by feature tests alone | 12/12 | 12/12 | 12/12 |
| Detected independently | 12/12 | 12/12 | 12/12 |
| Independent-only, missed or unknown | 0 | 0 | 0 |

Each measurement used a checksummed copy of the 164 files in the candidate
module, Go 1.27.1 and insertion point A. The snapshots matched after all
writers finished. On both releases JSON and Markdown matched all 49 rows,
six totals and the release identity. The Markdown verifier initially rejected
a labeled totals table and bullet-prefixed release fields. After adding strict
parsing for both layouts we repeated the controls and mutations from clean
copies. The catalogue and the expected values stayed fixed.

In shared and isolated mode `TestKBCoverageCLI` caught all 12 edits.
`TestKBCoverageUnapproved` and `TestKBCoverageEmptyAndUnapproved` also failed
on eight and three edits respectively. In sequential mode `TestKBCoveragePilot`
caught eight and `TestKBCoverageWire` caught four. One edit also failed
`TestKBCoverageUnapproved`. The combined score counts each defect once.
All arms received the same stronger test brief in this cohort. This result
cannot isolate the effect of strategy on test quality.

### Review and resource accounting

| Observation | Shared | Isolated | Sequential |
| --- | ---: | ---: | ---: |
| Stage 4 (s) | 521.289 | 698.134 | 911.239 |
| Stage 4.5 (s) | 28.908 | 31.559 | 31.764 |
| Stage 5 (s) | 435.801 | 510.667 | 414.460 |
| Stage 6 (s) | 219.377 | 201.687 | 254.542 |
| Preparation / integration / verification (s) | n.a. / n.a. / 23 | 86 / 1 / 35 | n.a. / n.a. / 36 |
| Reviews accepted through stage 6 | 6/6 | 6/6 | 6/6 |
| Stage 7 attempts accepted | 0/2 | 0/1 | 0/1 |
| Child runs including initialization | 20/32 | 19/32 | 18/32 |
| Parent tokens | 15,606,239 | 14,609,208 | 13,876,311 |
| Review tokens including initialization | 729,463 | 707,578 | 705,522 |
| Checkout probe tokens | 0 | 24,222 | 0 |
| Total including writers | 17,915,819 | 17,455,904 | 16,297,812 |
| Of which cached input | 16,979,796 | 16,541,868 | 15,413,866 |
| Measured turns including parents | 28/28 | 29/29 | 27/27 |

Stage times come from each registry. Preparation, integration and check
intervals overlap the stage times. Token totals use the whole-thread method
described above. No prices were supplied.

All 18 internal reviews ran Neon High in auto mode. Each reviewed the
complete packet with 16 excerpts. The native activity and receipts showed
no tools or permission requests on those runs. Every mode passed stages
4.5, 5 and 6. The previous Neon metering issue did not recur.

At stage 7 T3 retained each complete task, but the external Astra reviewer
saw only a preview. It called `t3_thread_read` on the incoming message
itself. In shared mode the first attempt read four pages of the 67,200
characters. The second read just one page and reported the incomplete
diff. Automatic approval review rejected preparation for another attempt
under its interpretation of the retry limit. The registry counted one
retry. The isolated reviewer retrieved four pages of 66,950 characters.
The sequential reviewer used four pages for 66,056 characters. All observed
reads referenced only the corresponding incoming message. The fourth and
final page of each complete retrieval ended at the exact stored message
length. The second shared attempt only retrieved the first 20,000 characters.
This release enforced zero tool calls. All affected attempts were excluded.
No later change to the transport grants credit to these results.

No arm entered stage 8. All jobs were terminal with zero unresolved work.
The four rejected external reviews and 18 accepted internal reviews had
zero permission waits or shell requests. The tracker separately declined
metadata updates in two parent sessions. The local registries and exported
reports were preserved. All three source inventories matched their measured
snapshots again at checkpoint. The main Appercept checkout retained its
original HEAD, status, diff and untracked content digests.

## Third live trial

The new delivery protocol was tested from scratch in three separate T3
worktrees. The clean installation was
`v1-826ed3a8124bdfd9022f1cf34a1ca5bcab97a099e442e5cf67a6c15185e29fcf`.
The pinned base, plan, routes, budgets, checks, review excerpts and feature
brief were unchanged. No previous jobs, permissions or reviews transferred.
For a new Astra external review the parent can now bind the incoming T3
message before settlement. The only permitted retrieval is a complete,
ordered read of that very message. The parent must independently verify
the activity. T3 does not attest which portion the provider saw initially.

### Implementation and content checks

| Observation | Shared | Isolated | Sequential |
| --- | ---: | ---: | ---: |
| Accepted implementation jobs | 4/4 | 4/4 | 4/4 |
| Stage 4 (s) | 576.833 | 751.680 | 953.959 |
| Last prerequisite accepted (UTC) | 02:42:32.899 | 02:44:38.279 | 02:48:16.374 |
| CLI start (UTC) | 02:43:05.864 | 02:45:10.919 | 02:48:48.392 |
| First start to CLI finish (s) | 496.078 | 562.883 | 810.397 |
| Union of active intervals (s) | 406.021 | 389.195 | 525.799 |
| At least two writers (s) | 100.140 | 99.127 | 0 |
| Three simultaneous writers (s) | 71.855 | 67.141 | 0 |
| Peak writers | 3 | 3 | 1 |
| Writer input plus output tokens | 2,004,187 | 2,321,593 | 1,585,688 |
| Writer timing and token coverage | 4/4 | 4/4 | 4/4 |
| Named feature tests | 13 | 12 | 19 |
| Verified Go injections | 12/12 | 12/12 | 12/12 |
| Detected by feature tests alone | 12/12 | 12/12 | 12/12 |
| Detected independently | 12/12 | 12/12 | 12/12 |
| Independent-only, missed or unknown | 0 | 0 | 0 |

The native isolated workers used three different worktrees at the pinned
commit. The six changes matched the integrated parent byte for byte.
The shared group used collective acceptance. In sequential mode each
writer finished and its work was accepted before the next launch.

Every accepted implementation passed both release controls in JSON and
Markdown with all 49 rows, six counts and both release fields. All used
insertion point A. An isolated test file changed during the first measurement,
so the entire measurement was repeated on the accepted snapshot. All three
inventories then matched. In shared mode `TestKBCoveragePilot` caught every
mutation. In isolated mode `TestKBCoverageRelease` did so. In sequential
mode `TestKBCoveragePilot` and `TestKBCoverageWire` caught eight and four.
Overlapping failures in the unapproved-release tests did not increase scores.

### Recovery after the server interruption

A T3 interruption affected all three trials after stage 4.5. The three
original worktrees retained all 164 measured module files and the accepted
changes. Each parent reclaimed its existing task under a new generation.
No implementation job ran twice. Stage 5 was interrupted in isolated and
sequential mode. The interruption occurred in stage 6 in shared mode.
The elapsed times below include the outage. They cannot measure relative
end-to-end speed.

| Observation | Shared | Isolated | Sequential |
| --- | ---: | ---: | ---: |
| Stage 4.5 (s) | 33.333 | 16.692 | 49.226 |
| Stage 5 (s) | 553.274 | 20,164.505 | 20,138.208 |
| Stage 6 (s) | 19,675.378 | 230.200 | 249.122 |
| Stage 7 (s) | 223.145 | 636.955 | 285.504 |
| Stage 8 (s) | 275.236 | Not entered | 248.896 |
| Native child runs including initialization | 24/32 | 32/32 | 31/32 |
| Review attempts including superseded runs | 10 | 13 | 13 |
| Stopped reviews without credit | 1 | 0 | 3 |
| Shell requests from reviewers | 0 | 0 | 0 |
| Unsettled children | 0 | 0 | 0 |
| Measured parent tokens | 21,370,413 | 25,669,165 | 23,461,604 |
| Measured review tokens including setup | 880,840 | 1,322,841 | 1,130,266 |
| Fixer and probe tokens | 0 | 459,406 | 368,899 |
| Known tokens including writers | 24,255,440 | 29,773,005 | 26,546,457 |
| Child turns with usage | 23/24 | 32/32 | 30/31 |
| Parent runs with usage | 5/6 | 9/10 | 12/13 |

The counts use dedicated T3 threads. Each missing turn leaves a lower bound.
The shared registry originally compared five explicit reviewer counts to
totals that also included setup. It reported a model mismatch even though
both turns used the authorized Neon High route. A subsequent accounting fix
was replayed offline on all five receipts. It reproduced the observed sums,
kept the original receipt counters and rejected each one-token discrepancy.
Saved conflicts were preserved. The original cohort used the release
identified above, before that accounting fix.

Every one of the four Astra external attempts read its own supplied
message at offsets 0, 20000, 40000 and 60000. All passed the delivery
check. The 32 other review attempts made no tool calls. The interrupted
runs retained their terminal evidence. Separate automatic rejections of
tracker updates containing local paths did not affect review permissions.

Shared and sequential passed the final two review lenses. After the restart
the sequential fixer expanded the feature tests from 19 to 21, including
error disclosure and read-only behavior. Isolated repeated all five
stage 5 reviews. External review found that an identifier could render
as a Markdown link or image. The isolated fixer escaped the markup and
a new independent review passed. That exhausted the 32 native runs.
The last two lenses would require four more runs including initialization.
This attempt stopped at stage 7. It earned no stage 8 credit.

Both repaired snapshots passed the two release checks and all 12 injections
again. The mutation catalogue covers output values and wire names. It did
not detect the Markdown rendering issue. The live trials are local candidate
changes and do not establish safe rendering for arbitrary untrusted identifiers.

### Independent isolated control after the outage

A separate isolated trial used the same third release and inputs, a fresh
T3 checkout at the same base, an empty registry and the same 32-run cap.
It reused no attempt or result from the interrupted trial. It completed
stages 4 through 8 in 33 minutes 51 seconds from registration, including
804.732 s in stage 4 and 33.067 s in stage 4.5. Stages 5 through 8 took
546.225, 186.417, 164.306 and 237.997 seconds respectively.

Three distinct worktrees contributed six files. Every file matched its
integrated copy. The four writers spanned 634.364 seconds. At least two
ran for 144.55 seconds and all three overlapped for 98.486 seconds.
The parent accepted the group at 08:40:22.986 UTC and the CLI writer
started at 08:40:56.716. Preparation, integration and verification covered
93, 5 and 31 seconds. The interrupted cohort recorded 30, 44 and 54 seconds
of verification respectively, with 89 seconds of preparation and 2 seconds
of integration in isolated mode. These observations overlap stage timings.

All nine mandatory reviews passed. The external review read four pages of
its own message. No reviewer requested shell access. All 23 child runs were
accounted for, including nine initializations and the checkout probe.
The native audit measured 2,127,056 writer tokens, 838,099 review and setup
tokens, 24,194 probe tokens and 19,707,470 parent tokens across 32/32 turns.
The 22,696,819 total includes 21,611,036 cached input tokens. The registry
alone did not attribute the full parent cost. Three automatic rejections
concerned tracker metadata containing local paths.

The 16 feature tests and the independent check each detected 12/12 verified
injections using insertion point A. Both controls passed all 49 rows in both
formats. Final inventory checks matched all four third-trial snapshots to
their respective measurements. All four registries reported zero outstanding
attempts and the main Appercept checkout retained all four original digests.

Shared and sequential each completed stage 8 after recovery. Isolated
completed it in this separate control. This establishes functional acceptance
for all three strategies. It does not establish an end-to-end speed winner.
Only the implementation stages ran under comparable conditions before the
outage. The solutions differed and the sample is too small to generalize.

### Auto strategy control with a verified worktree probe

The first trial lacked a worktree probe, so the dirty preview alone could
not establish why the scheduler selected one writer. The third trial's
separate control held the parent, T3 capabilities and one completed native
worktree probe constant. It had neither host attribution nor collective
approval. Item 4 remained blocked by dependencies throughout.

| Working copy | Selected mode | Items | CLI reason |
| --- | --- | --- | --- |
| Clean | Isolated | 1, 2, 3 | `confirmed worktree base` |
| One untracked marker | Sequential | 1 | `no safe shared or isolated route` |
| Marker removed | Isolated | 1, 2, 3 | `confirmed worktree base` |

The first and last previews were byte-identical. The parent passed test,
vet and diff. No feature writer was reserved or submitted. The checkout
remained clean after the control. Parent and probe token counts are unknown
for this separate exercise and excluded from implementation measurements.

### Replay after tightening Markdown validation

During Pipeline review the checker accepted a blank line splitting a table
into disconnected rows. After fixing that case, we rebuilt the CLI on
temporary copies of four third-trial snapshots (Shared at review start,
Isolated and Sequential after review, and the verified Isolated control).
Both release controls still matched the archived results in JSON and
Markdown, including all 49 rows. In each snapshot the feature tests and
the independent checker each detected all 12 verified JSON mutations.
These are repeat measurements on saved code, without new writer sessions.

## Local verification

The post-recovery build passed 689 discovery tests and 68 tests in the
four focused suites below. After the first round of Pipeline review fixes,
discovery passed 749 tests in 660.885 seconds. The same four suites passed
98 tests in 238.013 seconds. The focused tests are a subset of discovery.
Both Git whitespace checks passed at each checkpoint. The clean install
after the first review matched all 38 Python modules and all four skill
documents byte for byte.

Run `python3 -m unittest tests.test_evals tests.test_restart tests.test_integration tests.test_installer`
for the focused local checks. Repeat the project gate after recording the results,
including `git diff --check`, `git diff --cached --check` and `python3 -m unittest discover`.
Local fixtures and synthetic receipts establish regression coverage only.

### Step 8 verification checkpoint

After the Step 8 critical-review fixes and before this documentation pass, the
full local gate passed on tree `03010221ed403af4`. Both `git diff --check` and
`git diff --cached --check` passed, and unittest discovery passed 833 tests in
799.952 seconds.

The reviewed safeguards require a policy-backed group reservation even when
only one planned item is ready, and verify native evidence for completed
repairs in these groups. Markdown report checks use visible content and reject
HTML-hidden evidence. Review packet assembly withholds sensitive diff content.
If a child checkout disappears after integration intent is recorded but
before the parent write, the controller can rebuild the patch from verified
artifacts at the exact parent baseline. It checks the patch against the
recorded intent. An already applied tree is recognized without reapplying
the patch. An intermediate tree still requires inspection.

After the Step 7 changes, we repeated the frozen-input checks on the four
saved snapshots. Both detectors again caught all 12 mutations on each
snapshot. The release controls and mutation identities matched the earlier
measurements. The live T3 runs above predate these fixes.
