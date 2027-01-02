"""Task budgets are enforced in the same transaction as the reservation."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import sqlite3
from threading import Barrier
from unittest.mock import patch

from pipeline import analytics, budgets, dispatch, guidance, lifecycle, verification
from pipeline.registry import Registry
from tests.legacy_execution import start_legacy
from tests.test_dispatch import PipelineFixture
from tests.test_reviews import PacketFixture
from tests.test_t3 import capabilities, task


class ReviewRetryTests(PacketFixture):
    def hint(self):
        return guidance.next_action(self.registry, self.task)

    def review(self, **options):
        return self.invoke(dispatch.reserve, role="testing", capabilities=capabilities(), **options)

    def reopen(self):
        self.registry.close()
        self.registry = Registry(self.product)
        self.db = self.registry.db

    def test_mixed_failures_replay_and_new_inputs(self):
        self.start(thread_id="parent")
        job = self.review(review_transport="direct")
        self.assertEqual(self.submit(job)["review_result_v1"]["violation"], "delivery")
        self.discard(job)
        self.assertEqual(self.hint()["review_retry"]["cause"], "delivery")

        for reply, cause in ((dict(summary="invalid reply"), "invalid_reply"),
                             (dict(missing=["context"]), "missing_evidence"),
                             (dict(summary="still invalid"), "invalid_reply")):
            job = self.review()
            receipt = self.submit(job, **reply)
            self.assertEqual(self.submit(job, **reply), receipt)
            self.discard(job)
            self.assertEqual(self.hint()["review_retry"]["cause"], cause)
        rejected = receipt["review_result_v1"]
        self.assertEqual(rejected, dict(complete=False, missing=[], violation="invalid reply"))
        self.reopen()
        hint = self.hint()
        self.assertEqual(hint["next_action"], "inspect_retry_inputs")
        self.assertEqual(hint["review_retry"]["remaining"], dict(delivery=3, invalid_reply=1, missing_evidence=2))
        self.assertIn("reinforced reply", hint["review_retry"]["strategy"])
        with self.assertRaisesRegex(ValueError, "changed strategy"):
            self.review()
        job = self.review(retry_reason="Ask for strict JSON with bare fields")
        self.assertIn("Omit Markdown fences", job["launch"]["task"])
        self.submit(job, summary="invalid after clarification")
        self.discard(job)
        self.assertEqual(self.hint()["next_action"], "checkpoint_budget_exhausted")
        with self.assertRaisesRegex(ValueError, "retry budget exhausted for invalid_reply"):
            self.review()

        self.invoke(verification.verify)
        self.invoke(verification.review_index)
        self.assertEqual(self.hint()["next_action"], "dispatch")
        self.assertEqual(self.submit(self.review())["status"], "completed")

    def test_delivery_requires_a_verified_strategy_change_and_has_three_retries(self):
        self.start(thread_id="parent")
        for _ in range(2):
            job = self.review(review_transport="direct")
            self.submit(job)
            self.discard(job)
        self.assertEqual(self.hint()["next_action"], "inspect_retry_inputs")
        with self.assertRaisesRegex(ValueError, "change review transport"):
            self.review(review_transport="direct", retry_reason="Try the same launch again")
        with self.assertRaisesRegex(ValueError, "change review transport"):
            self.review(retry_reason="Use the legacy receipt")
        for method, reason in (("ready", "Start a verified READY setup"), ("direct", "Use one exact launch")):
            job = self.review(review_transport=method, retry_reason=reason)
            self.submit(job)
            self.discard(job)
        self.assertEqual(self.hint()["next_action"], "checkpoint_budget_exhausted")
        with self.assertRaisesRegex(ValueError, "retry budget exhausted for delivery"):
            self.review(review_transport="ready", retry_reason="Start a new READY setup")

    def test_explicit_default_aggregate_and_old_tasks_remain_capped(self):
        self.start(budgets={"max_retries_per_task": 2})
        self.assertEqual(lifecycle.requirements(self.registry, self.task)["review_retries_v1"],
                         dict(version=1, aggregate=2))
        self.check_aggregate()

    def test_verified_task_requires_retry_policy_in_creation_event(self):
        record = lifecycle._record

        def incomplete(registry, db, row, kind, details, current=None):
            if kind == "new":
                del details["review_retries_v1"]
            return record(registry, db, row, kind, details, current)

        with patch.object(lifecycle, "_record", side_effect=incomplete):
            self.new("--mode", "quick")
        with self.assertRaisesRegex(ValueError, "unverified review retry requirements"):
            lifecycle.requirements(self.registry, self.task)

    def test_pre_version_packet_task_still_uses_legacy_aggregate(self):
        record = lifecycle._record

        def legacy(registry, db, row, kind, details, current=None):
            if kind == "new":
                old = dict(row["details"])
                old.pop("review_retries_v1")
                db.execute("UPDATE tasks SET details=? WHERE id=?", (json.dumps(old), row["task_id"]))
                details.pop("review_retries_v1")
                _, details["requirements_digest"] = lifecycle._requirements(old)
            return record(registry, db, row, kind, details, current)

        with patch.object(lifecycle, "_record", side_effect=legacy):
            self.start()
        self.assertNotIn("review_retries_v1", lifecycle.requirements(self.registry, self.task))
        self.check_aggregate()
        self.assertNotIn("review_retry", self.hint())

    def check_aggregate(self):
        job = self.review()
        self.report(job, status="failed")
        self.discard(job)
        for reply in (dict(summary="malformed reply"), dict(missing=["context"])):
            job = self.review()
            self.submit(job, **reply)
            self.discard(job)
        self.reopen()
        self.assertEqual(self.hint()["next_action"], "checkpoint_budget_exhausted")
        with self.assertRaisesRegex(ValueError, "retry budget"):
            self.review()


class BudgetTests(PipelineFixture):
    def test_group_capacity_includes_hard_dimensions_slots_and_attempts(self):
        self.start_parallel(dict(max_agents=3, max_parallel=4, max_tokens=16, max_output_tokens=5))
        row = lifecycle.state(self.db, self.task)
        estimate = dict(inputTokens=2, outputTokens=2)
        self.assertEqual(budgets.group_capacity(self.db, row)["capacity"], 1)
        self.assertEqual(budgets.group_capacity(self.db, row, estimate)["capacity"], 2)
        job, = self.reserve_group(estimate)
        remaining = budgets.group_capacity(self.db, row, estimate)
        self.assertEqual((remaining["agents"], remaining["parallel"], remaining["capacity"]), (2, 3, 1))
        self.settle(job, "failed")
        with self.assertRaisesRegex(ValueError, "unknown"):
            budgets.group_capacity(self.db, row, estimate)

    def start_parallel(self, limits):
        self.run_task("from-plan", plan=task(1, "source")+task(2, "two"), budgets=limits)
        self.begin_parallel()

    def begin_parallel(self):
        self.decision("plan")
        self.begin("4")
        self.first, self.second = [r["item_id"] for r in dispatch.ready(self.registry, self.task)]

    def reserve_group(self, estimate, *, parallel=False):
        options = dict(capabilities=dict(capabilities(), canAttributeChangedFiles=parallel),
                       host_workspace=self.root, estimate=estimate)
        preview = dispatch.preview_group(self.registry, self.task, **options)
        group = self.invoke(dispatch.reserve_group, preview=preview, **options)
        self.assertEqual([job["item_id"] for job in group["requests"]],
                         [self.first, self.second] if parallel else [self.first])
        self.invoke(dispatch.submit_group, group_id=group["group_id"], submit=self.writer_ids)
        return group["requests"]

    def settle(self, job, status="completed", **kwargs):
        target = job["launch"]["target"]
        result = self.report(job, status, dict(self.writer_ids(job), changedFiles=[]), settle=True,
                             observed=dict(target, executedModel=target["model"]), **kwargs)
        self.assertEqual(result["status"], status)

    def accept(self, job):
        self.assertTrue(self.invoke(verification.verify)["green"])
        self.assertTrue(self.invoke(verification.accept_group, group_id=job["execution_group_v1"],
                                    reason="checked")["accepted"])

    def capacity(self, estimate):
        return budgets.group_capacity(self.db, lifecycle.state(self.db, self.task), estimate)

    def test_opencode_turn_without_model_consumes_hard_allowances(self):
        self.run_task("full", budgets=dict(max_tokens=12, max_input_tokens=10, max_output_tokens=5,
                                           max_uncached_input_tokens=4))
        self.begin("0")
        job = self.reserve("research")
        target = job["launch"]["target"]
        self.assertEqual(target["providerInstanceId"], "opencode")
        path = self.home / "projection.sqlite"
        payload = dict(model=None, turnTokenUsage=dict(usageScope="main_agent", usageStatus="complete",
                       inputTokens=8, cachedInputTokens=5, outputTokens=2))
        with closing(sqlite3.connect(path)) as host:
            host.execute("CREATE TABLE orchestration_v2_projection_provider_turns "
                         "(provider_turn_id, thread_id, started_at, completed_at, payload_json)")
            host.execute("INSERT INTO orchestration_v2_projection_provider_turns VALUES(?,?,?,?,?)",
                         ("turn", "child", "2026-01-01T00:00:00Z", "2026-01-01T00:00:01Z", json.dumps(payload)))
            host.commit()
        result = self.report(job, host=dict(taskId="native", childThreadId="child", childRunId="run"),
                             observed=dict(target, executedModel=None), database=path)
        self.assertEqual(result["status"], "completed")
        self.assertIsNone(analytics.agents(self.registry)[0]["executed_model"])
        balance = budgets.balance(self.db, self.task)
        for name, used, left in (("total", 10, 2), ("input", 8, 2), ("output", 2, 3), ("uncached_input", 3, 1)):
            self.assertEqual(balance[name], dict(limit=used+left, consumed=used, reserved=0,
                                                 remaining=left, unknown=0))
        with self.assertRaisesRegex(ValueError, "total budget exhausted"):
            budgets.reserve(self.db, self.task, dict(inputTokens=1, outputTokens=2))
        self.assertEqual(budgets.reserve(self.db, self.task, None)["total"], 2)

    def test_all_dimensions_cache_unknown_and_resume(self):
        limits = dict(max_total_tokens=12, max_input_tokens=10, max_output_tokens=4, max_uncached_tokens=6)
        self.start_parallel(limits)
        job, = self.reserve_group(dict(inputTokens=7, outputTokens=2, cachedInputTokens=3))
        self.assertEqual(job["reservation"], dict(total=9, input=7, output=2, uncached_input=4))
        for estimate in (dict(inputTokens=3, outputTokens=1), dict(inputTokens=1, outputTokens=3),
                         dict(inputTokens=4, cachedInputTokens=3, outputTokens=1),
                         dict(inputTokens=1, cachedInputTokens=2, outputTokens=1), {}, {"total": 0}):
            with self.assertRaisesRegex(ValueError, "budget exhausted|invalid dispatch estimate"):
                self.capacity(estimate)
        self.settle(job, "failed", metrics=dict(inputTokens=4, outputTokens=1))
        self.discard(job)
        self.resume()
        balance = budgets.balance(self.db, self.task)
        self.assertEqual(balance["total"], dict(limit=12, consumed=5, reserved=0, remaining=7, unknown=0))
        self.assertIsNone(balance["uncached_input"]["remaining"])
        self.assertEqual(balance["uncached_input"]["unknown"], 1)
        with self.assertRaisesRegex(ValueError, "unknown uncached_input"):
            self.reserve_group(dict(inputTokens=1, outputTokens=1))
        self.assertEqual(lifecycle.requirements(self.registry, self.task)["budgets"], limits)

    def test_duplicate_input_cannot_fund_another_dispatch(self):
        self.start_parallel(dict(max_input_tokens=10))
        job, = self.reserve_group(None)
        path = self.home / "projection.sqlite"
        payload = (r'{"turnTokenUsage":{"usageScope":"main_agent","usageStatus":"complete",'
                   r'"inputTokens":100,"input\u0054okens":0,"outputTokens":0}}')
        with closing(sqlite3.connect(path)) as host:
            host.execute("CREATE TABLE orchestration_v2_projection_provider_turns "
                         "(provider_turn_id, thread_id, started_at, completed_at, payload_json)")
            host.execute("INSERT INTO orchestration_v2_projection_provider_turns VALUES(?,?,?,?,?)",
                         ("turn", self.writer_ids(job)["childThreadId"], "2026-01-01T00:00:00Z",
                          "2026-01-01T00:00:01Z", payload))
            host.commit()
        self.settle(job, database=path)
        self.accept(job)
        self.assertIsNone(budgets.balance(self.db, self.task)["input"]["remaining"])
        with self.assertRaisesRegex(ValueError, "unknown input"):
            self.reserve_group(dict(inputTokens=1))

    def test_partial_projection_cannot_reduce_spend_below_measured_input(self):
        self.start_parallel(dict(max_input_tokens=10))
        job, = self.reserve_group(None)
        rows = [dict(thread=self.writer_ids(job)["childThreadId"], turn=str(i), started=i, ended=i+1, model=None,
                     inputTokens=value, outputTokens=None, cachedInputTokens=None)
                for i, value in enumerate((12, None))]
        with patch("pipeline.usage.turns", return_value=rows):
            self.settle(job, database=self.home, metrics=dict(inputTokens=1))
        self.accept(job)
        self.assertIsNone(budgets.balance(self.db, self.task)["input"]["remaining"])
        with self.assertRaisesRegex(ValueError, "unknown input"):
            self.reserve_group(dict(inputTokens=1))

    def test_parallel_estimates_release_only_on_settlement(self):
        self.start_parallel(dict(max_uncached_input_tokens=8, max_output_tokens=6))
        a, = self.reserve_group(dict(inputTokens=8, outputTokens=2, cachedInputTokens=3))
        with self.assertRaisesRegex(ValueError, "uncached_input"):
            self.capacity(dict(inputTokens=4, outputTokens=1))
        with self.assertRaisesRegex(ValueError, "output"):
            self.capacity(dict(inputTokens=2, outputTokens=5))
        self.assertEqual(self.capacity(dict(inputTokens=3, outputTokens=4))["capacity"], 1)
        self.settle(a, "failed", metrics=dict(inputTokens=5, outputTokens=0, cachedInputTokens=5))
        self.discard(a)
        a, b = self.reserve_group(dict(inputTokens=5, outputTokens=3, cachedInputTokens=1), parallel=True)
        self.assertEqual(budgets.balance(self.db, self.task)["uncached_input"]["remaining"], 0)
        self.settle(a, metrics=dict(inputTokens=5, outputTokens=0, cachedInputTokens=5))
        self.assertEqual(budgets.balance(self.db, self.task)["uncached_input"]["remaining"], 4)
        self.settle(b, metrics=dict(inputTokens=0, outputTokens=0, cachedInputTokens=0))
        self.assertEqual(budgets.balance(self.db, self.task)["uncached_input"],
                         dict(limit=8, consumed=0, reserved=0, remaining=8, unknown=0))

    def test_atomic_race_cannot_overbook(self):
        self.start_parallel(dict(max_tokens=10))
        options = dict(capabilities=dict(capabilities(), canAttributeChangedFiles=True),
                       host_workspace=self.root, estimate=dict(inputTokens=5, outputTokens=1))
        preview = dispatch.preview_group(self.registry, self.task, **options)
        self.assertEqual(preview["budget"]["capacity"], 1)

        def reserve(registry, _):
            dispatch.reserve_group(registry, *self.identity, preview=preview, **options)

        self.check_race(reserve, "reconcile outstanding agents first")
        with self.assertRaisesRegex(ValueError, "total budget exhausted or missing estimate"):
            self.capacity(options["estimate"])

    def test_legacy_concurrent_individual_claims_share_one_budget(self):
        start_legacy(self, "from-plan", plan=task(1, "source") + task(2, "two"), budgets=dict(max_tokens=10))
        self.begin_parallel()

        def reserve(registry, item):
            dispatch.reserve(registry, *self.identity, role="implementer", item_id=item,
                             capabilities=dict(capabilities(), canAttributeChangedFiles=True),
                             host_workspace=self.root, estimate=dict(inputTokens=5, outputTokens=1))

        self.check_race(reserve, "total budget exhausted or missing estimate")

    def check_race(self, reserve, rejection):
        barrier = Barrier(2)

        def claim(item):
            with closing(Registry(self.product)) as registry:
                barrier.wait(timeout=15)
                for attempt in range(2):
                    try:
                        reserve(registry, item)
                    except ValueError as exc:
                        # A stale snapshot can lose the fence before seeing the winning claim.
                        if not attempt and str(exc) in ("concurrent transition, refresh state",
                                                        "concurrent transition, refresh evidence"):
                            continue
                        return str(exc)
                    return "reserved"

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(claim, [self.first, self.second]))
        self.assertCountEqual(results, ["reserved", rejection])
        self.assertEqual(self.db.execute("SELECT count(*) FROM agents").fetchone()[0], 1)
        self.assertEqual(budgets.balance(self.db, self.task)["total"]["remaining"], 4)

    def test_legacy_estimate_and_missing_after_crash(self):
        self.start_parallel(dict(max_input_tokens=9))
        a, = self.reserve_group(None)
        self.assertEqual(a["reservation"]["input"], 9)
        with self.assertRaisesRegex(ValueError, "budget"):
            self.capacity(dict(inputTokens=1))
        self.resume([dict(request_id=a["request_id"], status="stopped", source="verified", **self.writer_ids(a))])
        self.discard(a)
        with self.assertRaisesRegex(ValueError, "unknown input"):
            self.reserve_group(None)

    def test_original_budget_digest_is_checked_inside_claim(self):
        self.start_parallel(dict(max_tokens=1))
        options = dict(capabilities=capabilities(), host_workspace=self.root)
        preview = dispatch.preview_group(self.registry, self.task, **options)
        self.db.execute("UPDATE tasks SET details=json_set(details,'$.budgets.max_tokens',100)")
        with self.assertRaisesRegex(ValueError, "digest"):
            self.reserve_group(dict(inputTokens=5, outputTokens=1))
        with self.assertRaisesRegex(ValueError, "digest"):
            self.invoke(dispatch.reserve_group, preview=preview, **options)
        self.assertFalse(self.db.execute("SELECT 1 FROM agents").fetchone())

    def test_unmetered_takeover_cannot_drop_bound_parent_or_task_limits(self):
        self.run_task(thread_id="parent", budgets={"max_tokens": 8})
        self.begin("4")
        with self.assertRaisesRegex(ValueError, "unknown total"):
            self.reserve()
        self.db.execute("""INSERT INTO usage(task_id,run_id,input_tokens,output_tokens)
                        SELECT task_id,id,3,1 FROM runs""")
        self.resume()
        balance = budgets.balance(self.db, self.task)["total"]
        self.assertEqual(balance, dict(limit=8, consumed=4, reserved=0, unknown=1, remaining=None))
        with self.assertRaisesRegex(ValueError, "unknown total"):
            self.reserve()

    def test_unknown_output_does_not_hide_known_input_and_cannot_fund_total(self):
        self.start_parallel(dict(max_tokens=8, max_input_tokens=6))
        a, = self.reserve_group(dict(inputTokens=1, outputTokens=1))
        self.settle(a, "failed", metrics={"inputTokens": 2})
        self.discard(a)
        balance = budgets.balance(self.db, self.task)
        self.assertEqual(balance["input"]["remaining"], 4)
        self.assertIsNone(balance["total"]["remaining"])
        with self.assertRaisesRegex(ValueError, "unknown total"):
            self.reserve_group(dict(inputTokens=1, outputTokens=1))
