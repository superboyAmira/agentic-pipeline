"""Task budgets are enforced in the same transaction as the reservation."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import sqlite3
from threading import Barrier
from unittest.mock import patch

from pipeline import analytics, budgets, dispatch, lifecycle
from pipeline.registry import Registry
from tests.test_dispatch import PipelineFixture
from tests.test_t3 import capabilities, task


class BudgetTests(PipelineFixture):
    def start_parallel(self, limits):
        self.run_task("from-plan", plan=task(1, "source")+task(2, "two"), budgets=limits)
        self.decision("plan")
        self.begin("4")
        self.first, self.second = [r["item_id"] for r in dispatch.ready(self.registry, self.task)]

    def reserve_item(self, item, estimate, registry=None):
        return dispatch.reserve(registry or self.registry, *self.identity, role="implementer", item_id=item,
                                capabilities=dict(capabilities(), canAttributeChangedFiles=True),
                                host_workspace=self.root, estimate=estimate)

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
        job = self.reserve_item(self.first, dict(inputTokens=7, outputTokens=2, cachedInputTokens=3))
        self.assertEqual(job["reservation"], dict(total=9, input=7, output=2, uncached_input=4))
        for estimate in (dict(inputTokens=3, outputTokens=1), dict(inputTokens=1, outputTokens=3),
                         dict(inputTokens=4, cachedInputTokens=3, outputTokens=1),
                         dict(inputTokens=1, cachedInputTokens=2, outputTokens=1), {}, {"total": 0}):
            with self.assertRaises(ValueError):
                self.reserve_item(self.second, estimate)
        self.report(job, "failed", metrics=dict(inputTokens=4, outputTokens=1))
        self.discard(job)
        self.resume()
        balance = budgets.balance(self.db, self.task)
        self.assertEqual(balance["total"], dict(limit=12, consumed=5, reserved=0, remaining=7, unknown=0))
        self.assertIsNone(balance["uncached_input"]["remaining"])
        self.assertEqual(balance["uncached_input"]["unknown"], 1)
        with self.assertRaisesRegex(ValueError, "unknown uncached_input"):
            self.reserve_item(self.first, dict(inputTokens=1, outputTokens=1))
        self.assertEqual(lifecycle.requirements(self.registry, self.task)["budgets"], limits)

    def test_duplicate_input_cannot_fund_another_dispatch(self):
        self.start_parallel(dict(max_input_tokens=10))
        job = self.reserve_item(self.first, None)
        path = self.home / "projection.sqlite"
        payload = (r'{"turnTokenUsage":{"usageScope":"main_agent","usageStatus":"complete",'
                   r'"inputTokens":100,"input\u0054okens":0,"outputTokens":0}}')
        with closing(sqlite3.connect(path)) as host:
            host.execute("CREATE TABLE orchestration_v2_projection_provider_turns "
                         "(provider_turn_id, thread_id, started_at, completed_at, payload_json)")
            host.execute("INSERT INTO orchestration_v2_projection_provider_turns VALUES(?,?,?,?,?)",
                         ("turn", "child", "2026-01-01T00:00:00Z", "2026-01-01T00:00:01Z", payload))
            host.commit()
        self.report(job, host=dict(taskId="native", childThreadId="child"), database=path)
        self.assertIsNone(budgets.balance(self.db, self.task)["input"]["remaining"])
        with self.assertRaisesRegex(ValueError, "unknown input"):
            self.reserve_item(self.second, dict(inputTokens=1))

    def test_partial_projection_cannot_reduce_spend_below_measured_input(self):
        self.start_parallel(dict(max_input_tokens=10))
        job = self.reserve_item(self.first, None)
        rows = [dict(thread="child", turn=str(i), started=i, ended=i+1, model=None,
                     inputTokens=value, outputTokens=None, cachedInputTokens=None)
                for i, value in enumerate((12, None))]
        with patch("pipeline.usage.turns", return_value=rows):
            self.report(job, host=dict(taskId="native", childThreadId="child"),
                        database=self.home, metrics=dict(inputTokens=1))
        self.assertIsNone(budgets.balance(self.db, self.task)["input"]["remaining"])
        with self.assertRaisesRegex(ValueError, "unknown input"):
            self.reserve_item(self.second, dict(inputTokens=1))

    def test_parallel_estimates_release_only_on_settlement(self):
        self.start_parallel(dict(max_uncached_input_tokens=8, max_output_tokens=6))
        a = self.reserve_item(self.first, dict(inputTokens=8, outputTokens=2, cachedInputTokens=3))
        self.report(a, "running")
        with self.assertRaisesRegex(ValueError, "uncached_input"):
            self.reserve_item(self.second, dict(inputTokens=4, outputTokens=1))
        with self.assertRaisesRegex(ValueError, "output"):
            self.reserve_item(self.second, dict(inputTokens=2, outputTokens=5))
        b = self.reserve_item(self.second, dict(inputTokens=3, outputTokens=4))
        self.assertEqual(budgets.balance(self.db, self.task)["uncached_input"]["remaining"], 0)
        self.report(a, host=dict(taskId=a["request_id"]+".host", changedFiles=[]),
                    metrics=dict(inputTokens=5, outputTokens=0, cachedInputTokens=5))
        self.report(b, host=dict(taskId=b["request_id"], changedFiles=[]),
                    metrics=dict(inputTokens=0, outputTokens=0, cachedInputTokens=0))
        self.assertEqual(budgets.balance(self.db, self.task)["uncached_input"],
                         dict(limit=8, consumed=0, reserved=0, remaining=8, unknown=0))

    def test_atomic_race_cannot_overbook(self):
        self.start_parallel(dict(max_tokens=10))
        barrier = Barrier(2)

        def claim(item):
            with closing(Registry(self.product)) as registry:
                barrier.wait(timeout=15)
                for attempt in range(2):
                    try:
                        self.reserve_item(item, dict(inputTokens=5, outputTokens=1), registry)
                    except ValueError as exc:
                        # A stale snapshot can lose the fence before reaching the budget check.
                        if not attempt and str(exc) in ("concurrent transition, refresh state",
                                                        "concurrent transition, refresh evidence"):
                            continue
                        return str(exc)
                    return "reserved"

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(claim, [self.first, self.second]))
        self.assertCountEqual(results, ["reserved", "total budget exhausted or missing estimate"])
        self.assertEqual(self.db.execute("SELECT count(*) FROM agents").fetchone()[0], 1)
        self.assertEqual(budgets.balance(self.db, self.task)["total"]["remaining"], 4)

    def test_legacy_estimate_and_missing_after_crash(self):
        self.start_parallel(dict(max_input_tokens=9))
        a = self.reserve_item(self.first, None)
        self.assertEqual(a["reservation"]["input"], 9)
        with self.assertRaisesRegex(ValueError, "budget"):
            self.reserve_item(self.second, dict(inputTokens=1))
        self.resume([dict(request_id=a["request_id"], status="stopped", taskId="host", source="verified")])
        self.discard(a)
        with self.assertRaisesRegex(ValueError, "unknown input"):
            self.reserve_item(self.first, None)

    def test_original_budget_digest_is_checked_inside_claim(self):
        self.start_parallel(dict(max_tokens=1))
        self.db.execute("UPDATE tasks SET details=json_set(details,'$.budgets.max_tokens',100)")
        with self.assertRaisesRegex(ValueError, "digest"):
            self.reserve_item(self.first, dict(inputTokens=5, outputTokens=1))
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
        a = self.reserve_item(self.first, dict(inputTokens=1, outputTokens=1))
        self.report(a, "failed", metrics={"inputTokens": 2})
        self.discard(a)
        balance = budgets.balance(self.db, self.task)
        self.assertEqual(balance["input"]["remaining"], 4)
        self.assertIsNone(balance["total"]["remaining"])
        with self.assertRaisesRegex(ValueError, "unknown total"):
            self.reserve_item(self.first, dict(inputTokens=1, outputTokens=1))
