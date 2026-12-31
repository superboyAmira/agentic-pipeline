"""Operational projections use durable time and evidence, never assignment guesses."""
import json
from unittest.mock import patch

from pipeline import analytics, dashboard, dispatch, lifecycle, operations, recovery, verification, workflow
from tests.test_dispatch import PipelineFixture
from tests.test_t3 import capabilities, settled, task


class OperationsTests(PipelineFixture):
    def operations(self):
        return analytics.stats(self.registry)["tasks"][0]["operations"]

    def test_overlap_and_ambiguous_intervals(self):
        self.assertEqual(operations.union_seconds([(3, 7), (1, 6), (4, 5), (9, 10)]), 7)
        for data in ([], [(1, None)], [(None, 3)], [(4, 2)], [(1, "[REDACTED]")]):
            self.assertIsNone(operations.union_seconds(data))
            self.assertEqual(operations.concurrency(data), dict(active_s=None, peak=None, overlap_s=None))
        self.assertEqual(operations.concurrency([(1, 5), (2, 6), (3, 4), (6, 7)]),
                         dict(active_s=6, peak=3, overlap_s=3))
        self.assertEqual(operations.concurrency([(1, 1), (1, 3), (3, 8)]),
                         dict(active_s=7, peak=1, overlap_s=0))

    def test_missing_timing_is_not_a_zero_or_a_reservation(self):
        self.run_task()
        self.begin("4")
        job = self.reserve()
        writers = self.operations()["writers"]
        self.assertEqual((writers["open_reservations"], writers["running"]), (1, 0))
        self.report(job, "running")
        self.assertEqual(self.operations()["writers"]["running"], 1)
        self.report(job)
        op = self.operations()
        self.assertIsNotNone(op["reservation_s"])
        self.assertEqual(op["writers"]["measured"], 0)
        for field in ("peak", "overlap_s", "active_s", "permission_wait_s"):
            self.assertIsNone(op["writers"][field])

    def test_local_intervals_do_not_cross_owner_runs_or_accept_duplicate_events(self):
        self.run_task()
        self.invoke(verification.verify)
        self.assertEqual(self.operations()["phases"]["verification"]["measured"], 1)
        run, details = self.db.execute("SELECT run_id,details FROM events WHERE kind='check_finished'").fetchone()
        self.registry.event(self.task, "check_finished", json.loads(details), run_id=run)
        duplicate = self.operations()["phases"]["verification"]
        self.assertEqual((duplicate["expected"], duplicate["measured"], duplicate["seconds"]), (1, 0, None))
        self.invoke(lifecycle.pause, reason="switch")
        other = recovery.resume(self.registry, self.task, "two", 1)["run_id"]
        self.registry.event(self.task, "check_started", dict(verification_id="another"), run_id=run)
        self.registry.event(self.task, "check_finished", dict(verification_id="another"), run_id=other)
        both = self.operations()["phases"]["verification"]
        self.assertEqual((both["expected"], both["measured"], both["seconds"]), (2, 0, None))

    def test_one_verification_across_owners_has_no_interval(self):
        run = self.run_task()["run_id"]
        check = dict(verification_id="one")
        self.registry.event(self.task, "check_started", check, run_id=run)
        other = self.resume()["run_id"]
        self.registry.event(self.task, "check_finished", check, run_id=other)
        self.assertEqual(self.operations()["phases"]["verification"],
                         dict(intervals=[], expected=1, measured=0, seconds=None))
        self.registry.event(self.task, "check_finished", check, run_id=run)
        self.assertEqual(self.operations()["phases"]["verification"]["measured"], 0)

    def test_isolated_phases_count_one_attempt_across_owners_even_with_stale_boundaries(self):
        run = self.run_task()["run_id"]
        groups = [dict(mode="isolated", group_id="group", submissions=["request"])]
        submission = dict(request_id="request", group_id="group")
        intent = dict(group_id="group")
        self.registry.event(self.task, "submission_started_v1", submission, run_id=run)
        self.registry.event(self.task, "integration_intent_v1", intent, run_id=run)
        other = self.resume()["run_id"]
        for owner in (other, run):
            self.registry.event(self.task, "agent_result", dict(request_id="request", patch_start_v1={"ok": True}),
                                run_id=owner)
            self.registry.event(self.task, "integration_finished_v1", intent, run_id=owner)
            phases = operations._phases(self.db, self.task, groups)
            for phase in ("preparation", "integration"):
                with self.subTest(owner=owner, phase=phase):
                    self.assertEqual(phases[phase], dict(intervals=[], expected=1, measured=0, seconds=None))

    def test_only_matching_rejection_ends_verification_attribution(self):
        run = self.run_task()["run_id"]
        self.registry.event(self.task, "execution_group_v1", dict(group_id="active"), run_id=run)
        for group in ("other", "active"):
            self.registry.event(self.task, "integration_rejected_v1", dict(group_id=group), run_id=run)
            for kind in ("check_started", "check_finished"):
                self.registry.event(self.task, kind, dict(verification_id=group), run_id=run)
        phases = operations._phases(self.db, self.task, [])
        self.assertEqual([i["group_id"] for i in phases["verification"]["intervals"]], ["active", None])
        self.assertEqual(phases["integration"]["expected"], 0)

    def start_group(self, strategy):
        self.run_task("from-plan", plan=task(1, "source") + task(2, "two"),
                      execution=dict(strategy=strategy, collective_acceptance=True))
        self.decision("plan")
        self.begin("4")
        options = dict(capabilities=capabilities(), host_workspace=self.root)
        preview = dispatch.preview_group(self.registry, self.task, **options)
        group = self.invoke(dispatch.reserve_group, preview=preview, **options)
        self.assertEqual(group["mode"], strategy)
        hosts = {}
        for index, job in enumerate(group["requests"]):
            hosts[job["request_id"]] = dict(taskId=f"task-{index}", childThreadId=f"thread-{index}",
                                            childRunId=f"run-{index}", clientRequestId=job["request_id"])
        self.invoke(dispatch.submit_group, group_id=group["group_id"],
                    submit=lambda request: hosts[request["request_id"]])
        return [(job, hosts[job["request_id"]]) for job in group["requests"]]

    def settle_member(self, job, host, status):
        target = job["launch"]["target"]
        return self.report(job, status, host, settle=True, observed=dict(target, executedModel=target["model"]))

    def verify_group(self, expected):
        self.assertTrue(self.invoke(verification.verify)["green"])
        phase = self.operations()["phases"]["verification"]
        self.assertEqual(phase["measured"], phase["expected"])
        self.assertEqual(phase["intervals"][-1]["group_id"], expected)

    def test_verification_after_final_shared_discard_precedes_any_retry(self):
        members = self.start_group("shared")
        for job, host in members:
            self.settle_member(job, host, "partial")
        for job, _ in members:
            self.discard(job)
        self.verify_group(None)

    def test_verification_after_discard_of_recovered_and_invalidated_members(self):
        (first, host), (second, other) = self.start_group("shared")
        self.assertEqual(self.settle_member(first, host, "completed")["status"], "completed")
        self.resume([settled("failed", request_id=second["request_id"], source="T3", **other)])
        self.assertEqual(self.discard(second)["invalidated"], [first["agent_id"]])
        self.discard(first)
        self.verify_group(None)

    def test_sequential_discard_ends_attribution(self):
        (job, host), = self.start_group("sequential")
        self.settle_member(job, host, "partial")
        self.discard(job)
        self.verify_group(None)

    def test_discarding_repair_preserves_completed_group_attribution(self):
        (job, host), = self.start_group("sequential")
        self.assertEqual(self.settle_member(job, host, "completed")["status"], "completed")
        self.verify_group(job["execution_group_v1"])
        fix = self.reserve("fixer", job["item_id"])
        self.finish_writer(fix, "partial")
        self.discard(fix)
        self.verify_group(job["execution_group_v1"])

    def adopt_writer(self, *, complete, extra_resumes=0):
        self.run_task()
        self.begin("4")
        job = self.reserve()
        host = dict(taskId="native", clientRequestId=job["request_id"], childThreadId="thread",
                    childRunId="run", startedAt="2026-12-01T01:00:01Z", completedAt="2026-12-01T01:00:07Z",
                    permissionWaits=[])
        proof = settled(request_id=job["request_id"], source="T3", **(host if complete else {"taskId": "native"}))
        run = self.resume([proof])["run_id"]
        for _ in range(extra_resumes):
            run = self.resume()["run_id"]
        before = self.operations()["writers"]
        self.assertEqual((before["expected"], before["measured"]), (1, int(complete)))
        if complete:
            self.assertEqual(before["active_s"], 6)
            # The adoption cannot replace native timing already recorded at takeover.
            host.pop("startedAt")
            host.pop("completedAt")
        target = job["launch"]["target"]
        event = self.report(job, host=host, adopt=True, settle=True,
                            observed=dict(target, executedModel=target["model"]))
        self.assertEqual(event["status"], "completed")
        after = self.operations()
        self.assertIsNone(after["reservation_s"])
        for key in ("native", "writers"):
            activity = after[key]
            self.assertEqual((activity["expected"], activity["measured"], activity["active_s"]), (1, 1, 6))
            self.assertEqual(activity["permission_wait_s"], 0)
        return run, event

    def test_incomplete_takeover_gets_native_timing_only_from_bound_adoption(self):
        self.adopt_writer(complete=False)
        self.db.execute("UPDATE agents SET t3_run_id='other'")
        self.assertIsNone(self.operations()["writers"]["active_s"])

    def test_complete_takeover_and_adoption_share_one_settlement_but_duplicates_invalidate(self):
        run, event = self.adopt_writer(complete=True)
        self.registry.event(self.task, "agent_result", event, run_id=run)
        self.assertIsNone(self.operations()["writers"]["active_s"])

    def test_cross_run_result_without_adoption_is_not_evidence(self):
        run, event = self.adopt_writer(complete=False)
        agent = dict(self.db.execute("SELECT * FROM agents").fetchone())
        details = json.loads(agent["details"])
        key = self.task, agent["request_id"]
        takeover, result = operations.settlements(self.db, self.task)[key]
        # Even a matching saved receipt cannot authorize an ordinary cross-run result.
        ordinary = dict(event, adopt=False)
        details["receipt_v1"]["event"] = ordinary
        result = (*result[:-1], ordinary)
        for evidence in ([result], [takeover, result]):
            with self.subTest(events=len(evidence)):
                self.assertIsNone(operations.native_timing(agent, details, {key: evidence}))
        self.registry.event(self.task, "agent_result", dict(event, adopt=False), run_id=run)
        self.assertIsNone(self.operations()["writers"]["active_s"])

    def test_later_adoption_replays_one_settlement_only_along_the_resume_chain(self):
        self.adopt_writer(complete=True, extra_resumes=2)
        self.db.execute("UPDATE runs SET generation=20 WHERE generation=3")
        self.assertIsNone(self.operations()["writers"]["active_s"])

    def test_later_adoption_may_complete_an_incomplete_takeover_once(self):
        run, event = self.adopt_writer(complete=False, extra_resumes=1)
        self.registry.event(self.task, "agent_result", event, run_id=run)
        self.assertIsNone(self.operations()["writers"]["active_s"])

    def test_later_adoption_cannot_fill_missing_time_in_a_complete_settlement(self):
        self.run_task()
        self.begin("4")
        job = self.reserve()
        host = dict(taskId="native", clientRequestId=job["request_id"], childThreadId="thread", childRunId="run",
                    startedAt="2026-12-01T01:00:01Z")
        self.resume([settled(request_id=job["request_id"], source="T3", **host)])
        self.resume()
        target = job["launch"]["target"]
        event = self.report(job, host=dict(host, completedAt="2026-12-01T01:00:07Z"), adopt=True, settle=True,
                            observed=dict(target, executedModel=target["model"]))
        self.assertEqual(event["status"], "completed")
        self.assertIsNone(event["settlement_v1"]["ended"])
        self.assertIsNone(self.operations()["writers"]["active_s"])

    def test_adoption_requires_the_saved_receipt_to_match_the_immutable_event(self):
        self.adopt_writer(complete=False)
        self.db.execute("UPDATE agents SET details=json_set(details,'$.receipt_v1.event.agent_id','other')")
        self.assertIsNone(self.operations()["writers"]["active_s"])

    def test_not_dispatched_takeover_has_no_native_attempt(self):
        self.run_task()
        self.begin("4")
        job = self.reserve()
        self.resume([dict(request_id=job["request_id"], source="T3", status="not_dispatched")])
        activity = self.operations()["writers"]
        self.assertEqual((activity["expected"], activity["measured"], activity["active_s"]), (0, 0, None))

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
