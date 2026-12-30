"""Operational projections use durable time and evidence, never assignment guesses."""
import json
from unittest.mock import patch

from pipeline import analytics, dashboard, lifecycle, operations, verification, workflow
from tests.test_dispatch import PipelineFixture


class OperationsTests(PipelineFixture):
    def operations(self):
        return analytics.stats(self.registry)["tasks"][0]["operations"]

    def test_overlap_and_ambiguous_intervals(self):
        self.assertEqual(operations.union_seconds([(3, 7), (1, 6), (4, 5), (9, 10)]), 7)
        for data in ([], [(1, None)], [(None, 3)], [(4, 2)], [(1, "[REDACTED]")]):
            self.assertIsNone(operations.union_seconds(data))

    def test_explicit_edit_green_coverage_and_role_shares(self):
        self.run_task()
        self.begin("4")
        job = self.reserve()
        self.assertIsNone(self.operations()["first_edit_s"])
        self.file.write_text("edited\n")
        self.report(job, metrics=dict(inputTokens=2, outputTokens=3))
        self.invoke(verification.verify)
        self.db.execute("""INSERT INTO usage(task_id,run_id,input_tokens,output_tokens)
                        SELECT task_id,id,4,1 FROM runs""")
        op = self.operations()
        self.assertIsNotNone(op["first_edit_s"])
        self.assertIsNotNone(op["first_green_s"])
        self.assertEqual(op["parent_share"], .5)
        self.assertEqual(op["roles"]["implementer"]["task_share"], .5)
        self.assertEqual(op["covered_attempts"], 1)
        self.assertTrue(0 <= op["utilization"] <= 1)
        self.assertIsNone(op["review_overhead"])
        self.db.execute("UPDATE usage SET input_tokens='[REDACTED]' WHERE agent_id IS NULL")
        self.assertIsNone(self.operations()["parent_share"])

    def test_pause_crossing_open_step_and_missing_spend(self):
        self.run_task()
        self.begin("4")
        self.reserve()
        self.invoke(lifecycle.pause, reason="switch")
        op = self.operations()
        self.assertIsNone(op["stage_seconds"]["4"])
        self.assertIsNone(op["parent_share"])
        self.assertIsNone(op["utilization"])
        self.assertIsNone(op["first_edit_s"])
        self.assertEqual(op["dispatch_pending"], 1)

    def test_overhead_uses_completed_stages_and_creation_window(self):
        self.run_task()
        self.db.execute("UPDATE tasks SET created_at=10")
        self.db.execute("UPDATE runs SET started_at=10")
        run = self.db.execute("SELECT id FROM runs").fetchone()[0]
        for i, name in enumerate(operations.REVIEW):
            self.db.execute("""INSERT INTO steps(id,task_id,run_id,name,status,started_at,finished_at)
                            VALUES(?,?,?,?,'done',?,?)""", (name, self.task, run, name, 10+2*i, 12+2*i))
            for kind in ("step_started", "step_finished"):
                self.registry.event(self.task, kind, dict(step_id=name), run_id=run)
        with patch("pipeline.analytics.time.time", return_value=30):
            self.assertEqual(self.operations()["review_overhead"], .4)
            self.db.execute("UPDATE runs SET finished_at=15,status='paused'")
            self.assertIsNone(self.operations()["review_overhead"])

    def test_dashboard_coverage_budget_private_receipts_and_links(self):
        self.run_task(budgets={"max_tokens": 555})
        self.begin("4")
        job = self.reserve()
        self.report(job, host=dict(taskId="native", childThreadId="child"), summary="PRIVATE_PAYLOAD")
        html = dashboard.render(self.registry, thread_links={"child": "t3code://settings/reset"})
        for value in ("555", "Usage coverage", "Model coverage", "Dispatch budget", "Timed attempts",
                      "Next action", "Leases", "Parent share", "Agent utilization", "Unknown"):
            self.assertIn(value, html)
        self.assertNotIn("PRIVATE_PAYLOAD", html)
        self.assertNotIn("settings/reset", html)
        self.assertNotIn("href", dashboard._thread("child", None, {"child": "t3://thread/other"}))
        self.assertNotIn("href", dashboard._thread("../danger", None, {}))

    def test_retries_separate_from_repair_and_distinct_reviews(self):
        self.run_task()
        self.begin("4")
        failed = self.reserve()
        self.report(failed, "failed")
        self.discard(failed)
        writer = self.reserve()
        self.report(writer)
        self.invoke(verification.verify)
        self.invoke(verification.accept, item_id=writer["item_id"], reason="checked")
        self.end("4")
        self.begin("4.5")
        issue = self.invoke(workflow.finding, severity="major", summary="problem")
        self.invoke(workflow.verdict, finding_id=issue["finding_id"], verdict="confirmed", reason="proved")
        op = self.operations()
        self.assertEqual((op["retries"], op["rework_ratio"], op["reviewed_findings"]), (1, 0, 1))
        fixer = self.reserve("fixer", files=["source"])
        self.file.write_text("repaired\n")
        self.report(fixer)
        self.invoke(verification.verify)
        self.invoke(workflow.verdict, finding_id=issue["finding_id"], verdict="fixed", reason="verified")
        op = self.operations()
        self.assertEqual(op["retries"], 1)
        self.assertEqual((op["repair_attempts"], op["rework_ratio"], op["reviewed_findings"]), (1, 1/3, 1))
        self.assertNotIn("problem", json.dumps(op))

    def test_explicit_parent_checkpoint_requires_real_delta(self):
        self.run_task()
        args = dict(note="parent edit", next_action="inspect", edit=True)
        with self.assertRaises(ValueError):
            self.invoke(lifecycle.checkpoint, **args)
        self.file.write_text("new parent edit")
        self.invoke(lifecycle.checkpoint, **args)
        self.assertIsNotNone(self.operations()["first_edit_s"])
        with self.assertRaises(ValueError):
            self.invoke(lifecycle.checkpoint, **args)

    def test_zero_window_and_redacted_times_never_infer_metrics(self):
        self.run_task()
        self.db.execute("UPDATE tasks SET created_at=10")
        self.db.execute("UPDATE runs SET started_at=10")
        with patch("pipeline.analytics.time.time", return_value=10):
            op = self.operations()
            for key in ("parent_share", "review_overhead", "utilization", "rework_ratio"):
                self.assertIsNone(op[key])
        self.db.execute("UPDATE tasks SET created_at='[REDACTED]'")
        self.assertIsNone(self.operations()["window_end"])
