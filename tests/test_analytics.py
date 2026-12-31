from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from unittest.mock import patch

from pipeline import analytics, cli, dashboard, dispatch, guidance, lifecycle, recovery, usage, verification, workflow
from pipeline.artifacts import write_artifact
from tests.test_dispatch import PipelineFixture
from tests.test_t3 import capabilities, settled, task as plan_task


class AnalyticsTests(PipelineFixture):
    def test_native_group_intervals_permissions_and_usage_reach_report(self):
        self.run_task("from-plan", plan=plan_task(1, "source") + plan_task(2, "two"),
                      execution=dict(collective_acceptance=True))
        self.decision("plan")
        self.begin("4")
        options = dict(capabilities=capabilities(), host_workspace=self.root)
        preview = dispatch.preview_group(self.registry, self.task, **options)
        group = self.invoke(dispatch.reserve_group, preview=preview, **options)
        stamp = "2026-12-30T22:51:"
        for i, job in enumerate(group["requests"]):
            request = job["request_id"]
            self.invoke(dispatch.begin_submission, group_id=group["group_id"], request_id=request)
            self.invoke(dispatch.record, request_id=request, host=dict(taskId=f"job{i}"),
                        structured=True, status="running")
        for i, job in enumerate(group["requests"]):
            run = f"run{i}"
            waits = [dict(runId=run, requestedAt=stamp + "33Z", resolvedAt=stamp + "34Z",
                          body="PRIVATE_APPROVAL")]
            host = settled(taskId=f"job{i}", clientRequestId=job["request_id"],
                           childThreadId=f"thread{i}", childRunId=run, permissionWaits=waits,
                           startedAt=stamp + ("32.500Z" if i else "30.000Z"),
                           completedAt=stamp + ("36Z" if i else "34Z"))
            target = job["launch"]["target"]
            result = self.invoke(dispatch.record, host=host, request_id=job["request_id"], summary="checked",
                                 observed=dict(target, executedModel=target["model"]),
                                 metrics=dict(inputTokens=5, outputTokens=6) if i == 0 else None)
            self.assertEqual(result["status"], "completed")
        data = analytics.stats(self.registry, self.task)["tasks"][0]
        op = data["operations"]
        self.assertNotIn("PRIVATE_APPROVAL", json.dumps(data))
        writers = op["writers"]
        self.assertEqual(writers, op["groups"][0]["writers"])
        self.assertEqual((writers["peak"], writers["overlap_s"], writers["active_s"]), (2, 1.5, 6))
        self.assertEqual(writers["permission_wait_s"], 1)
        self.assertEqual(writers["usage"], dict(known=11, expected=2, measured=1, total_tokens=None))
        self.assertEqual(op["reviewers"]["expected"], 0)
        html = dashboard.render(self.registry)
        self.assertIn("Writer peak", html)
        self.assertIn("1.5</td>", html)
        self.assertNotIn("PRIVATE_APPROVAL", html)
        self.db.execute("UPDATE agents SET t3_run_id='wrong' WHERE t3_run_id='run1'")
        writers = analytics.stats(self.registry, self.task)["tasks"][0]["operations"]["writers"]
        self.assertEqual(writers["measured"], 1)
        self.assertIsNone(writers["peak"])
        self.assertIsNone(writers["permission_wait_s"])

    def test_abandon_exhausted_task_requires_settled_attempts_and_checks(self):
        self.run_task(budgets={"max_agents": 1}, plan="keep this plan")
        self.begin("4")
        job = self.reserve()
        args = dict(reason="budget exhausted", confirm_stopped=True)
        with self.assertRaisesRegex(ValueError, "unresolved"):
            self.invoke(lifecycle.abandon, **args)
        self.report(job, "running")
        with self.assertRaisesRegex(ValueError, "unresolved"):
            self.invoke(lifecycle.abandon, **args)
        self.report(job, "partial")
        with self.assertRaisesRegex(ValueError, "disposition"):
            self.invoke(lifecycle.abandon, **args)
        self.discard(job)
        with self.assertRaisesRegex(ValueError, "budget exhausted"):
            self.reserve()
        with patch.object(verification.checks, "run_checks", side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                self.invoke(verification.verify)
        with self.assertRaisesRegex(ValueError, "running verification"):
            self.invoke(lifecycle.abandon, **args)
        bundle = recovery.bundle(self.registry, self.task)
        self.assertEqual(bundle["next_action"], "reconcile_checks")
        check = bundle["running_checks"]["entries"][0]["verification_id"]
        self.invoke(verification.interrupt, verification_id=check, reason="process stopped")
        self.file.write_text("staged")
        self.git("add", "source")
        self.file.write_text("unstaged")
        extra = self.root / "extra"
        extra.write_text("untracked")
        self.invoke(lifecycle.abandon, **args)
        self.assertEqual(self.git("show", ":source"), "staged")
        self.assertEqual(self.file.read_text(), "unstaged")
        self.assertEqual(extra.read_text(), "untracked")
        self.assertEqual(self.call("artifact", self.task, "--name", "plan.md")["content"], "keep this plan")
        self.assertEqual(tuple(self.db.execute("SELECT status,accepted_at FROM work_items").fetchone()),
                         ("retry", None))
        summary = analytics.stats(self.registry, self.task)["summary"]
        self.assertEqual(summary["attempts"], 1)
        self.assertEqual(summary["verifications"]["full"]["interrupted"], 1)
        self.assertFalse(self.db.execute("SELECT 1 FROM leases").fetchone())
        with self.assertRaises(ValueError):
            self.end("4")

    def test_abandon_blocked_review_is_inspectable_but_never_successful(self):
        self.run_task("review-only")
        self.invoke(verification.verify)
        self.begin("5")
        issue = self.invoke(workflow.finding, severity="blocker", summary="unresolved issue")
        self.invoke(workflow.verdict, finding_id=issue["finding_id"], verdict="confirmed", reason="verified")
        with self.assertRaisesRegex(ValueError, "findings"):
            self.end("5")
        parser = cli.parser()

        def command(*args):
            return cli.execute(parser.parse_args(["--home", str(self.product), *args]))

        abandon = ("abandon", *self.flags, "--reason", "review stopped")
        with self.assertRaisesRegex(ValueError, "confirm-stopped"):
            command(*abandon)
        self.assertEqual(command("tasks")[0]["status"], "running")
        self.assertEqual(command(*abandon, "--confirm-stopped")["status"], "abandoned")
        for args in (("tasks",), ("recover",), ("resume",), ("recover", "--search", "patch")):
            self.assertEqual(command(*args), [])
        for args in (("recover", self.task), ("resume", *self.flags), ("heartbeat", *self.flags),
                     (*abandon, "--confirm-stopped")):
            with self.assertRaises(ValueError):
                command(*args)
        self.assertEqual(command("tasks", "--all")[0]["status"], "abandoned")
        status = command("status", self.task)
        self.assertEqual(status["blockers"], 1)
        self.assertIsNone(status["next_action"])
        self.assertEqual(status["stop"]["reason"], "review stopped")
        history = command("history", self.task)
        self.assertEqual(history[-1]["kind"], "abandoned")
        self.assertTrue(history[-1]["details"]["confirm_stopped"])
        self.assertEqual(history[-1]["details"]["reason"], "review stopped")
        self.assertEqual(next(e for e in history if e["kind"] == "finding")["details"]["status"], "confirmed")
        for table in ("runs", "sessions", "checkpoints"):
            row = self.db.execute(f"SELECT status FROM {table} ORDER BY rowid DESC LIMIT 1").fetchone()
            self.assertEqual(row[0], "abandoned")
        report = command("stats", self.task)
        self.assertEqual(report["summary"]["abandoned"], 1)
        self.assertEqual(report["summary"]["completed"], 0)
        self.assertEqual(report["summary"]["success_rate"], 0)
        self.assertIsNone(report["tasks"][0]["first_pass_success"])
        with patch("pipeline.analytics.time.time", return_value=10**10):
            self.assertEqual(analytics.stats(self.registry)["summary"]["elapsed_s"], report["summary"]["elapsed_s"])
        self.assertIn("review stopped", dashboard.render(self.registry))
        self.assertTrue(command("doctor")["ok"])

    def test_stats_sum_stage_counters_for_replacements_and_manual_bumps(self):
        run = self.run_task("full", plan=plan_task(1, "source"))
        self.begin("0")
        self.invoke(verification.verify)
        self.end("0")
        self.begin("1")
        self.end("1")
        self.begin("2")
        self.invoke(workflow.bump, counter="review_rounds", reason="initial review")
        self.end("2")
        self.begin("3")
        for path in ("second", "third"):
            self.invoke(lifecycle.set_plan, plan=plan_task(1, path), revise=True)
        self.invoke(workflow.bump, counter="plan_revisions", reason="manual revision")
        self.invoke(workflow.bump, counter="review_rounds", reason="review replacement")
        previous = workflow.stage_report(self.registry, self.task, step="2")["counters"]
        current = workflow.stage_report(self.registry, self.task, step="3")["counters"]
        self.assertEqual(current, {"plan_revisions": 3, "review_rounds": 1})
        expected = dict(current, review_rounds=previous["review_rounds"] + current["review_rounds"])
        report = analytics.stats(self.registry, self.task)
        row = report["tasks"][0]
        for view in (row, row["summary"], report["projects"][run["project_id"]], report["summary"]):
            self.assertEqual(view["counters"], expected)

    def test_agent_partial_result_preserves_terminal_status_and_pending_disposition(self):
        self.run_task()
        self.begin("4")
        job = self.reserve()
        self.assertIsNone(analytics.agents(self.registry, self.task)[0]["result"])
        self.report(job, "partial")
        stage = workflow.stage_report(self.registry, self.task)["agents"][0]
        self.assertEqual((stage["status"], stage["result"]), ("failed", "partial"))
        report = analytics.stats(self.registry, self.task)
        for agent in (analytics.agents(self.registry)[0], report["tasks"][0]["agents"][0]):
            self.assertEqual((agent["status"], agent["result"]), (stage["status"], stage["result"]))
            self.assertFalse(agent["accepted"])
        self.assertIsNone(recovery.unresolved(self.db, self.task).fetchone())
        self.assertEqual(report["tasks"][0]["outstanding"], 1)
        self.discard(job)
        self.assertEqual(analytics.tasks(self.registry)[0]["outstanding"], 0)
        self.assertEqual(analytics.agents(self.registry)[0]["result"], "partial")

    def test_history_matches_finding_details_across_handoff(self):
        self.run_task()
        self.begin("4")
        job = self.reserve()
        self.report(job)
        first = self.invoke(workflow.finding, severity="major", summary="first issue",
                            path="source", line=1, agent_id=job["agent_id"])
        second = self.invoke(workflow.finding, severity="major", summary="second issue")
        self.resume()
        self.invoke(workflow.verdict, finding_id=second["finding_id"], verdict="rejected", reason="checked")
        self.db.execute("UPDATE findings SET details=?,summary=? WHERE id=?",
                        (json.dumps({"raw": "private context"}), "user: private context", first["finding_id"]))
        before = self.db.total_changes
        entries = [e["details"] for e in analytics.history(self.registry, self.task) if e["kind"] == "finding"]
        self.assertEqual(entries, [
            dict(first, summary="[REDACTED]", path="source", line=1,
                 agent_id=job["agent_id"], status="open"),
            dict(second, summary="second issue", path=None, line=None, agent_id=None, status="rejected"),
        ])
        self.assertEqual(self.db.total_changes, before)

    def test_interruption_preserves_elapsed_but_not_active_or_wait(self):
        run = self.run_task()
        recovery.resume(self.registry, self.task, "next", 1,
                        stopped=dict(owner="one", run_id=run["run_id"], status="stopped", source="host"))
        self.db.execute("UPDATE tasks SET created_at=10")
        self.db.execute("UPDATE runs SET started_at=10,finished_at=90 WHERE generation=1")
        self.db.execute("UPDATE runs SET started_at=90 WHERE generation=2")
        with patch("pipeline.analytics.time.time", return_value=100):
            report = analytics.stats(self.registry, self.task)
        for row in (report["tasks"][0], report["summary"], report["projects"][run["project_id"]]):
            self.assertEqual(row["elapsed_s"], 90)
            self.assertIsNone(row["active_s"])
            self.assertIsNone(row["wait_s"])

    def test_history_matches_ids_before_pairing_legacy_decisions(self):
        run = self.run_task()["run_id"]
        self.registry.event(self.task, "decision", {"scope": "plan"}, run_id=run)
        self.invoke(lifecycle.decide, scope="plan", verdict="approved", reason="ready")
        # The legacy row sorts after the new decision, unlike its event.
        self.db.execute("INSERT INTO decisions(id,task_id,verdict,reason,details) VALUES(?,?,?,?,?)",
                        ("old", self.task, "deferred", "pending", json.dumps(dict(run_id=run, scope="plan"))))

        def decisions():
            return [e["details"] for e in analytics.history(self.registry, self.task) if e["kind"] == "decision"]

        approved = dict(scope="plan", verdict="approved", reason="ready")
        self.assertEqual(decisions(), [dict(scope="plan", verdict="deferred", reason="pending"), approved])
        self.registry.event(self.task, "decision", {"scope": "plan", "decision_id": "missing"}, run_id=run)
        self.assertEqual(decisions()[-1], {"scope": "plan"})
        self.registry.event(self.task, "decision", {"scope": "plan"}, run_id=run)
        self.assertEqual(decisions(), [{"scope": "plan"}, approved, {"scope": "plan"}, {"scope": "plan"}])

    def test_status_reuses_only_the_current_recovery_inspection(self):
        from pipeline import workspace
        self.run_task()
        self.invoke(verification.verify)
        with patch.object(workspace, "_content", wraps=workspace._content) as reads:
            self.assertFalse(analytics.status(self.registry, self.task)["checks"]["entries"][0]["stale"])
            self.assertEqual(reads.call_count, 2)
            self.file.write_text("edit")
            self.assertTrue(analytics.status(self.registry, self.task)["checks"]["entries"][0]["stale"])
            self.assertEqual(reads.call_count, 4)

    def test_status_uses_bundle_freshness_once(self):
        self.run_task()
        self.begin("4")
        self.invoke(verification.verify)
        with patch.object(verification, "require_green", wraps=verification.require_green) as green:
            status = analytics.status(self.registry, self.task)
        green.assert_called_once()
        self.assertFalse(status["checks"]["entries"][0]["stale"])
        self.db.execute("UPDATE verifications SET details=json_set(details,'$.config','changed')")
        status = analytics.status(self.registry, self.task)
        self.assertTrue(status["checks"]["entries"][0]["stale"])
        self.assertEqual(status["next_action"], "reverify")

    def test_read_only_recovery_and_inventory(self):
        self.run_task()
        self.begin("4")
        self.reserve()
        self.db.execute("UPDATE leases SET expires_at=0")
        before = self.db.total_changes
        self.assertFalse(analytics.tasks(self.registry, "absent"))
        task = analytics.recover(self.registry, "PATCH")[0]
        self.assertEqual(task["next_action"], "confirm_owner_stopped")
        self.assertEqual(task["outstanding"], 1)
        self.assertTrue(analytics.status(self.registry, self.task)["interrupted"])
        self.assertEqual(analytics.cleanup(self.registry)["worktrees"][0]["action"], "retain")
        self.assertEqual(analytics.history(self.registry, self.task)[-1]["kind"], "dispatch_pending")
        self.assertEqual(self.db.total_changes, before)

    def test_missing_agent_metrics_and_timing(self):
        self.run_task()
        self.begin("4")
        job = self.reserve()
        self.report(job, metrics={"inputTokens": 0, "outputTokens": 3})
        for verdict in ("confirmed", "rejected"):
            finding = self.invoke(workflow.finding, severity="major", summary="failure")
            self.invoke(workflow.verdict, finding_id=finding["finding_id"],
                        verdict=verdict, reason="checked")
        self.invoke(lifecycle.pause, reason="wait")
        self.db.execute("UPDATE tasks SET created_at=10")
        self.db.execute("UPDATE runs SET started_at=10,finished_at=20")
        with patch("pipeline.analytics.time.time", return_value=50):
            data = analytics.stats(self.registry)
        self.assertEqual(data["summary"]["review_yield"], .5)
        self.assertEqual(data["summary"]["roles"]["implementer"]["attempts"], 1)
        self.assertEqual(data["summary"]["usage"]["coverage"], "incomplete")
        self.assertIsNone(data["summary"]["usage"]["input_tokens"])
        self.assertEqual(data["summary"]["child_usage"]["input_tokens"], 0)
        self.assertIsNone(data["summary"]["usage"]["cost"])
        self.assertEqual(data["summary"]["active_s"], 10)
        self.assertEqual(data["summary"]["wait_s"], 30)
        agent = data["tasks"][0]["agents"][0]
        self.assertEqual(agent["requested_model"], agent["observed_model"])
        self.assertIsNone(agent["executed_model"])
        self.assertEqual(len(data["projects"]), 1)

    def test_paused_with_outstanding_request_needs_reconciliation(self):
        self.run_task()
        self.begin("4")
        self.reserve()
        self.invoke(lifecycle.pause, reason="interrupted")
        self.assertEqual(analytics.recover(self.registry)[0]["next_action"], "reconcile_jobs")

    def complete(self):
        self.end("4")
        self.begin("4.5")
        self.end("4.5")

    def test_agent_fields_and_acceptance_apply_to_the_accepted_attempt(self):
        self.run_task()
        self.begin("4")
        job = self.reserve()
        self.report(job, status="failed")
        self.discard(job)
        retry = self.reserve()
        self.report(retry, metrics={"inputTokens": 1, "outputTokens": 2})
        self.assertIsNone(analytics.agents(self.registry)[1]["accepted"])
        self.invoke(verification.verify)
        self.invoke(verification.accept, item_id=retry["item_id"], reason="verified")
        self.complete()
        report = analytics.stats(self.registry)
        failed, accepted = report["tasks"][0]["agents"]
        self.assertFalse(failed["accepted"])
        self.assertIsNone(failed["accepted_at"])
        self.assertTrue(accepted["accepted"])
        self.assertIsNotNone(accepted["accepted_at"])
        self.assertEqual(accepted["role"], "implementer")
        self.assertEqual(accepted["launch_role"], "implementation")
        self.assertEqual(accepted["summary"], "inspected")
        self.assertEqual(accepted["runtime_mode"], "auto")
        self.assertEqual(accepted["requested_effort"], "high")
        self.assertEqual(accepted["observed_effort"], "high")
        self.assertEqual(report["summary"]["roles"]["implementer"]["accepted"], 1)
        self.assertEqual(report["summary"]["first_pass_rate"], 0)
        self.assertIsNone(report["summary"]["usage_per_completed_task"]["mean"])

    def test_verification_outcomes_and_first_green_after_failure(self):
        self.run_task()
        self.begin("4")
        self.invoke(verification.verify, local=True)
        self.file.write_text("trailing  \n")
        self.assertEqual(self.invoke(verification.verify)["status"], "fail")
        partial = analytics.stats(self.registry)
        self.assertIsNone(partial["summary"]["first_pass_rate"])
        self.assertIsNone(partial["tasks"][0]["first_green_s"])
        self.file.write_text("base\n")
        self.invoke(verification.verify)
        first = self.db.execute("SELECT max(created_at) FROM events WHERE kind='check_finished'").fetchone()[0]
        self.db.execute("UPDATE tasks SET created_at=?", (first - 17,))
        self.complete()
        report = analytics.stats(self.registry)
        self.assertEqual(report["tasks"][0]["first_green_s"], 17)
        self.assertFalse(report["tasks"][0]["first_pass_success"])
        for summary in (report["summary"], next(iter(report["projects"].values()))):
            self.assertEqual(summary["first_pass_rate"], 0)
            self.assertEqual(summary["mean_first_green_s"], 17)
            self.assertEqual(summary["verifications"], {"local": {"partial": 1}, "full": {"pass": 1, "fail": 1}})

    def test_completed_usage_excludes_active_tasks_and_preserves_unknown_counts(self):
        self.run_task()
        self.begin("4")
        self.invoke(lifecycle.checkpoint, note="saved", next_action="verify")
        self.invoke(lifecycle.checkpoint, note="saved", next_action="resume", pre_compaction=True)
        self.resume()
        self.invoke(workflow.bump, counter="task_retries", reason="retry")
        self.invoke(verification.verify)
        self.complete()
        self.db.execute("""INSERT INTO usage(task_id,run_id,input_tokens,output_tokens)
                        SELECT task_id,id,0,3 FROM runs WHERE generation=1""")
        summary = analytics.stats(self.registry)["summary"]
        self.assertEqual(summary["sessions"], 2)
        self.assertEqual(summary["checkpoints"], 2)
        self.assertEqual(summary["pre_compaction_checkpoints"], 1)
        self.assertEqual(summary["first_pass_rate"], 0)
        self.assertIsNone(summary["usage_per_completed_task"]["mean"])
        self.db.execute("""INSERT INTO usage(task_id,run_id,input_tokens,output_tokens)
                        SELECT task_id,id,2,0 FROM runs WHERE generation=2""")
        self.run_task()
        summary = analytics.stats(self.registry)["summary"]
        self.assertIsNone(summary["usage"]["total_tokens"])
        self.assertEqual(summary["usage_per_completed_task"], {"unit": "tokens", "mean": 5})

    def test_project_totals_preserve_executed_models_and_zero_cost(self):
        first = self.run_task()
        self.begin("4")
        self.invoke(workflow.bump, counter="task_retries", reason="retry")
        job = self.reserve()
        target = job["launch"]["target"]
        self.report(job, observed=dict(target, executedModel=target["model"]),
                    metrics={"inputTokens": 4, "outputTokens": 2})
        self.db.execute("UPDATE usage SET cost=0")
        other = self.home / "second"
        other.mkdir()
        self.git("init", "-q", "-b", "main", cwd=other)
        self.git("-c", "user.name=test", "-c", "user.email=<EMAIL_2>", "commit",
                 "-qm", "base", "--allow-empty", cwd=other)
        second = lifecycle.new(self.registry, other, "another task", "owner")
        report = analytics.stats(self.registry)
        self.assertEqual(report["summary"]["tasks"], 2)
        self.assertEqual(report["summary"]["counters"], {"task_retries": 1})
        self.assertEqual(report["projects"][first["project_id"]]["child_usage"]["cost"], 0)
        self.assertIsNone(report["projects"][second["project_id"]]["usage"]["cost"])
        self.assertEqual(report["summary"]["executed_models"][target["model"]]["completed"], 1)
        self.assertEqual(analytics.stats(self.registry, self.task)["summary"]["tasks"], 1)

    def test_explicit_t3_database_uses_saved_counts_and_bounded_parent_turns(self):
        self.run_task(thread_id="p")
        self.begin("4")
        job = self.reserve()
        self.report(job, host=dict(taskId="job", childThreadId="c"), metrics={"inputTokens": 0})
        path = self.home / "usage.sqlite"
        self.db.execute("UPDATE runs SET started_at=10,finished_at=20")
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE orchestration_v2_projection_provider_turns "
                       "(provider_turn_id, thread_id, started_at, completed_at, payload_json)")
            for thread, ts in (("p", 1), ("p", 11), ("c", 12)):
                payload = dict(model="seen", turnTokenUsage=dict(usageScope="main_agent",
                               usageStatus="complete", inputTokens=8, outputTokens=2))
                stamps = [datetime.fromtimestamp(t, timezone.utc).isoformat() for t in (ts, ts+1)]
                db.execute("INSERT INTO orchestration_v2_projection_provider_turns VALUES(?,?,?,?,?)",
                           (str(ts), thread, *stamps, json.dumps(payload)))
            db.commit()
        before = path.read_bytes()
        result = analytics.stats(self.registry, database=path)
        self.assertEqual(result["summary"]["usage"]["input_tokens"], 8)
        self.assertEqual(result["summary"]["usage"]["output_tokens"], 4)
        self.assertEqual(result["summary"]["usage"]["coverage"], "complete")
        self.assertEqual(result["tasks"][0]["agents"][0]["usage_models"], ["seen"])
        self.assertEqual(path.read_bytes(), before)
        self.assertIsNone(analytics.stats(self.registry)["summary"]["usage"]["output_tokens"])

    def test_native_thread_links_require_safe_matching_identifiers(self):
        self.run_task(thread_id="parent", environment_id="env")
        self.begin("4")
        child = "thread:delegated-task:42"
        self.report(self.reserve(), host=dict(taskId="job", childThreadId=child, environmentId="env"))
        native = "t3-thread://v2/env/thread%3Adelegated-task%3A42"
        for links in (None, {child: native}):
            html = dashboard.render(self.registry, thread_links=links)
            self.assertIn(f'href="{native}"', html)
            self.assertIn('href="t3-thread://v2/env/parent"', html)
        for url in ("t3-thread://v2/env/other", "t3-thread://v2/../parent",
                    "t3-thread://v2/env/parent?x", "t3-thread://v2/env/parent%0a",
                    "t3-thread://v2/env/parent%2Fmore", "t3-thread://evil/env/parent"):
            self.assertEqual(dashboard._thread("parent", "env", {"parent": url}), "parent")
        self.assertNotIn("href", dashboard._thread("../bad", "env", {}))
        self.assertNotIn("href", dashboard._thread("parent", "..", {}))
        self.assertIn("t3code://thread/parent", dashboard._thread("parent", None,
                      {"parent": "t3code://thread/parent"}))

    def test_escaped_private_html_and_evidence(self):
        lifecycle.new(self.registry, self.root, '<script>alert("x")</script>', "one",
                      mode="quick", thread_id="parent")
        self.begin("4")
        job = self.reserve()
        self.report(job, host=dict(taskId="j", childThreadId="child"))
        self.invoke(workflow.finding, summary="<b>block</b>", severity="critical")
        write_artifact(self.registry, self.task, "index.json", {"files": {"<file>": "M"},
                       "comparison": {"patch": "private source"}}, kind="index")
        before = self.db.total_changes
        result = dashboard.generate(self.registry, thread_links={"child": "javascript:alert(1)"})
        path = Path(result["path"])
        html = path.read_text()
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        for bad in ("<script", "javascript:", "private source", "https://"):
            self.assertNotIn(bad, html)
        for good in ("&lt;script", "&lt;file&gt;", "&lt;b&gt;", "t3://thread/parent", "implementer",
                     "default-src 'none'", "Unknown"):
            self.assertIn(good, html)
        self.assertEqual(self.db.total_changes, before)


class MeteringTests(PipelineFixture):
    def setUp(self):
        super().setUp()
        self.path = self.home / ".t3/userdata/statev2.sqlite"
        self.path.parent.mkdir(parents=True)
        self.host = sqlite3.connect(self.path)
        self.addCleanup(self.host.close)
        self.host.execute("CREATE TABLE orchestration_v2_projection_provider_turns "
                          "(provider_turn_id, thread_id, started_at, completed_at, payload_json)")
        mock = patch("pwd.getpwuid")
        mock.start().return_value.pw_dir = str(self.home)
        self.addCleanup(mock.stop)
        self.run_task(thread_id="parent")
        self.db.execute("UPDATE runs SET started_at=10")
        self.begin("4")
        self.job = self.reserve()

    def add(self, thread, turn, start, model="gpt-6.3-astra", **metrics):
        data = dict(model=model, messages=["PRIVATE"], turnTokenUsage=dict(
            usageScope="main_agent", usageStatus="complete", **metrics))
        stamps = [datetime.fromtimestamp(t, timezone.utc).isoformat() for t in (start, start+2)]
        self.host.execute("INSERT INTO orchestration_v2_projection_provider_turns VALUES(?,?,?,?,?)",
                          (turn, thread, *stamps, json.dumps(data)))
        self.host.commit()

    def settle(self, **kwargs):
        return self.report(self.job, host=dict(taskId="native", childThreadId="child"), **kwargs)

    def test_late_mismatch_after_takeover_revokes_adoption_without_writes(self):
        self.registry.projection_consent(True)
        proof = dict(taskId="native", childThreadId="child", status="completed", hasPendingChildRuns=False,
                     workState="result_available", source="host", request_id=self.job["request_id"])
        self.assertEqual(self.resume([proof])["next_action"], "adopt_or_discard")
        self.add("child", "late", 11, model="foreign", inputTokens=1)
        before = self.db.total_changes
        self.assertEqual(guidance.next_action(self.registry, self.task)["next_action"], "discard")
        bundle = recovery.bundle(self.registry, self.task)
        self.assertEqual(bundle["next_action"], "discard")
        self.assertEqual(bundle["pending_results"]["entries"][0]["action"], "discard")
        with self.assertRaisesRegex(ValueError, "missing completed host"):
            self.settle(adopt=True)
        self.assertEqual(self.db.total_changes, before)
        self.assertEqual(self.db.execute("SELECT status FROM agents").fetchone()[0], "stopped")
        self.registry.projection_consent(False)
        self.assertEqual(guidance.next_action(self.registry, self.task)["next_action"], "adopt_or_discard")

    def test_invalid_sqlite_text_does_not_erase_sibling_models(self):
        self.registry.projection_consent(True)
        self.add("child", "good", 11, model="foreign", inputTokens=9)
        self.add("parent", "valid", 19, inputTokens=5)
        for field in ("started_at", "completed_at", "provider_turn_id"):
            with self.subTest(field=field):
                self.host.execute("DELETE FROM orchestration_v2_projection_provider_turns WHERE payload_json LIKE '%other%'")
                self.add("child", "bad", 15, model="other", inputTokens=1)
                self.host.execute(f"""UPDATE orchestration_v2_projection_provider_turns
                                       SET {field}=CAST(X'80' AS TEXT) WHERE provider_turn_id='bad'""")
                self.host.commit()
                source = usage.observations(self.registry, self.task, extra=["child"])
                self.assertEqual(usage._models(usage.turns(source, "child")), {"foreign", "other"})
                self.assertEqual(usage.summarize(usage.turns(source, "parent"))["inputTokens"], 5)
                self.assertNotIn("PRIVATE", json.dumps(source.rows))
        self.assertEqual(self.settle()["status"], "failed")
        self.registry.projection_consent(False)
        agent = analytics.agents(self.registry)[0]
        self.assertEqual(agent["usage_models"], ["foreign", "other"])
        self.assertIsNone(agent["input_tokens"])

    def test_duplicate_usage_fields_are_conflicts_even_with_escaped_names(self):
        self.add("child", "turn", 11)
        usage_json = ('{"usageScope":"main_agent","usageStatus":"complete","inputTokens":0,'
                      '"outputTokens":0,"cachedInputTokens":0}')
        field = '"turnTokenUsage":' + usage_json
        for duplicate in ('"usageScope":"other"', r'"usage\u0053tatus":"partial"', '"inputTokens":100',
                          r'"output\u0054okens":2', '"cachedInputTokens":1'):
            payload = '{"model":"foreign","turnTokenUsage":{' + duplicate + ',' + usage_json[1:] + '}'
            self.host.execute("UPDATE orchestration_v2_projection_provider_turns SET payload_json=?", (payload,))
            self.host.commit()
            with self.subTest(duplicate=duplicate):
                row, = usage.turns(self.path, "child")
                self.assertTrue(row["conflict"])
                self.assertEqual(row["model"], "foreign")
                self.assertTrue(all(row[key] is None for key in usage._FIELDS))
        for duplicate, models in ((r'"turnTokenUsag\u0065":null', ["primary"]),
                                  (field, ["primary"]), (r'"mod\u0065l":"foreign"', ["foreign", "primary"]),
                                  ('"model":"primary"', ["primary"])):
            payload = '{"model":"primary",' + duplicate + ',' + field + ',"messages":["PRIVATE"]}'
            self.host.execute("UPDATE orchestration_v2_projection_provider_turns SET payload_json=?", (payload,))
            self.host.commit()
            with self.subTest(duplicate=duplicate):
                row, = usage.turns(self.path, "child")
                self.assertEqual(row["models"], models)
                self.assertTrue(row["conflict"])
                self.assertTrue(all(row[key] is None for key in usage._FIELDS))
                self.assertNotIn("PRIVATE", json.dumps(row))

    def test_explicit_database_cannot_mask_automatic_route_contradiction(self):
        self.registry.projection_consent(True)
        self.add("child", "bad", 11, model="foreign", inputTokens=1)
        empty = self.home / "manual.sqlite"
        with closing(sqlite3.connect(empty)) as manual:
            manual.execute("CREATE TABLE orchestration_v2_projection_provider_turns "
                           "(provider_turn_id, thread_id, started_at, completed_at, payload_json)")
        result = self.settle(database=empty, metrics=dict(inputTokens=0, outputTokens=0))
        self.assertEqual(result["status"], "failed")
        self.assertIn("route mismatch", result["problems"])
        self.registry.projection_consent(False)
        agent = analytics.agents(self.registry)[0]
        self.assertEqual(agent["usage_models"], ["foreign"])
        self.assertEqual(agent["usage_coverage"]["status"], "conflict")
        self.assertIsNone(agent["input_tokens"])
        self.assertNotIn("PRIVATE", "\n".join(self.db.iterdump()))

    def test_bad_row_cannot_mask_foreign_turn_or_provide_usable_counters(self):
        self.registry.projection_consent(True)
        self.settle()
        self.add("child", "foreign", 11, model="foreign", inputTokens=9)
        self.add("child", "bad", 15, inputTokens=3)
        for start, payload in (("2026-01-01", '{"turnTokenUsage":[]}'),
                               ("2026-01-01", "PRIVATE invalid JSON"),
                               ("PRIVATE invalid date", '{"turnTokenUsage":{"inputTokens":9}}')):
            self.host.execute("""UPDATE orchestration_v2_projection_provider_turns
                                 SET started_at=?,payload_json=? WHERE provider_turn_id='bad'""", (start, payload))
            self.host.commit()
            with self.subTest(start=start, payload=payload):
                self.assertTrue(usage.contradicted(self.registry, self.task))
                agent = analytics.agents(self.registry)[0]
                self.assertEqual(agent["usage_models"], ["foreign"])
                self.assertIsNone(agent["input_tokens"])
                self.assertNotIn("PRIVATE", json.dumps(agent))
                with self.assertRaisesRegex(ValueError, "model mismatch"):
                    self.settle()
        self.invoke(usage.refresh)
        self.assertNotIn("PRIVATE", "\n".join(self.db.iterdump()))
        self.registry.projection_consent(False)
        self.assertTrue(usage.contradicted(self.registry, self.task))

    def test_undated_parent_gap_keeps_independent_dated_model_evidence(self):
        self.registry.projection_consent(True)
        self.add("parent", "one", 11, model="foreign", inputTokens=9)
        self.add("parent", "two", 14, model="unattributed", inputTokens=3)
        self.host.execute("""UPDATE orchestration_v2_projection_provider_turns
                             SET started_at='invalid' WHERE provider_turn_id='two'""")
        self.host.commit()
        for database in (None, self.path):
            with self.subTest(database=database):
                parent = analytics.stats(self.registry, self.task, database)["tasks"][0]["parents"][0]
                self.assertEqual(parent["usage_models"], ["foreign"])
                self.assertIsNone(parent["input_tokens"])

    def test_many_threads_share_one_stable_host_image_per_operation(self):
        self.registry.projection_consent(True)
        self.host.execute("PRAGMA journal_mode=WAL")
        self.add("parent", "one", 11, inputTokens=1)
        self.add("child", "one", 11, inputTokens=1)
        with patch.object(guidance, "_wal_image", wraps=guidance._wal_image) as image:
            self.settle()
            self.assertEqual(image.call_count, 1)
        for number in range(11):
            thread = f"peer-{number}"
            self.db.execute("""INSERT INTO agents(id,task_id,run_id,request_id,thread_id,model,status)
                               SELECT ?,task_id,run_id,?,?,model,'completed' FROM agents WHERE thread_id='child'""",
                            (thread, thread, thread))
            self.add(thread, "one", 11, inputTokens=1)

        def files():
            return {p.name: p.read_bytes() for p in self.path.parent.iterdir()}

        before = files()
        for operation in (usage.contradicted, analytics.agents, analytics.stats, recovery.bundle,
                          guidance.next_action, lambda registry, key: analytics.stats(registry, key, self.path),
                          lambda registry, key: self.invoke(usage.refresh)):
            with self.subTest(operation=operation), patch.object(
                    guidance, "_wal_image", wraps=guidance._wal_image) as image:
                operation(self.registry, self.task)
                self.assertEqual(image.call_count, 1)
                self.assertEqual(files(), before)
        self.assertFalse(usage.contradicted(self.registry, self.task))
        self.add("peer-10", "late", 17, model="foreign", inputTokens=1)
        self.assertTrue(usage.contradicted(self.registry, self.task))
        self.host.close()
        self.assertTrue(usage.contradicted(self.registry, self.task))

    def test_changed_projection_drops_the_whole_unstable_batch(self):
        self.registry.projection_consent(True)
        self.settle()
        self.add("child", "late", 11, model="foreign", inputTokens=9)
        original = guidance._files

        def changed(path, **kwargs):
            files = original(path, **kwargs)
            if files == initial:
                self.add("parent", "new", 15, inputTokens=3)
            return files

        initial = original(self.path, private=False)
        with patch.object(guidance, "_files", changed):
            self.assertFalse(usage.contradicted(self.registry, self.task))
        self.assertTrue(usage.contradicted(self.registry, self.task))

    def test_partial_turn_totals_bound_receipt_including_uncached_spend(self):
        self.add("child", "first", 11, inputTokens=8, outputTokens=5, cachedInputTokens=3)
        self.add("child", "next", 14, inputTokens=4, outputTokens=2, cachedInputTokens=1)
        self.add("child", "gap", 17)
        rows = usage.turns(self.path, "child")
        for claims in (dict(inputTokens=11), dict(outputTokens=6),
                       dict(inputTokens=13, cachedInputTokens=3),
                       dict(inputTokens=13, cachedInputTokens=6)):
            with self.subTest(claims=claims):
                result = usage._merge(rows, "gpt-6.3-astra", claims)
                self.assertTrue(result["conflict"])
                self.assertTrue(all(result[k] is None for k in usage._FIELDS))
        claims = dict(inputTokens=13, cachedInputTokens=5)
        result = usage._merge(rows, "gpt-6.3-astra", claims)
        self.assertEqual({k: result[k] for k in usage._FIELDS}, dict(claims, outputTokens=None))
        self.assertEqual(result["usageCoverage"], "incomplete")

    def test_adoption_preserves_new_explicit_counter_without_freezing_projected_input(self):
        self.registry.projection_consent(True)
        self.add("child", "one", 11, inputTokens=8)
        proof = dict(taskId="native", childThreadId="child", status="completed", hasPendingChildRuns=False,
                     workState="result_available", source="host", request_id=self.job["request_id"])
        self.assertEqual(self.resume([proof])["next_action"], "adopt_or_discard")
        with self.assertRaisesRegex(ValueError, "conflicting saved measurements"):
            self.settle(adopt=True, metrics=dict(inputTokens=7))
        self.settle(adopt=True, metrics=dict(outputTokens=3, tools=1))

        def saved():
            return json.loads(self.db.execute("SELECT details FROM usage WHERE agent_id IS NOT NULL").fetchone()[0])

        self.assertEqual(saved()["projection_v1"]["explicit"], dict(outputTokens=3))
        self.assertEqual(saved()["outputTokens"], 3)
        self.add("child", "two", 14, inputTokens=1, outputTokens=1)
        self.invoke(usage.refresh)
        self.assertEqual([saved()[k] for k in usage._FIELDS], [9, 3, None])
        self.assertEqual(self.invoke(usage.refresh)["changed"], 0)
        self.add("child", "three", 17, inputTokens=0, outputTokens=3)
        self.invoke(usage.refresh)
        self.assertTrue(saved()["conflict"])
        self.assertIsNone(saved()["outputTokens"])

    def test_same_second_resume_keeps_disjoint_parent_windows(self):
        self.settle()
        with patch("time.time", return_value=100.25):
            self.invoke(lifecycle.pause, reason="handoff")
        with patch("time.time", return_value=100.75):
            recovery.resume(self.registry, self.task, "two", 1, thread_id="parent")
        runs = self.db.execute("SELECT id,started_at,finished_at FROM runs ORDER BY generation").fetchall()
        self.assertEqual((runs[0][2], runs[1][1]), (100.25, 100.75))
        for key, start, end in runs:
            self.assertTrue(usage.unique_parent(self.db, key, "parent", start, end or 101))
        self.db.execute("UPDATE runs SET started_at=100.2 WHERE generation=2")
        self.assertFalse(usage.unique_parent(self.db, runs[0][0], "parent", 10, 100.25))

    def test_advisory_parent_requires_unique_ownership_within_each_window(self):
        self.settle()
        self.invoke(lifecycle.pause, reason="handoff")
        recovery.resume(self.registry, self.task, "two", 1, thread_id="parent")
        self.add("parent", "first", 11, inputTokens=8, outputTokens=2)
        self.add("parent", "second", 21, inputTokens=3, outputTokens=1)
        self.db.execute("UPDATE runs SET started_at=10*generation,finished_at=10*(generation+1)")

        def inputs():
            parents = analytics.stats(self.registry, database=self.path)["tasks"][0]["parents"]
            return [r["input_tokens"] for r in parents]

        self.assertEqual(inputs(), [8, 3])
        self.db.execute("UPDATE runs SET started_at=19 WHERE generation=2")
        self.assertEqual(inputs(), [None, None])
        self.db.execute("UPDATE runs SET started_at=20 WHERE generation=2")
        self.db.execute("UPDATE agents SET thread_id='parent'")
        self.assertEqual(inputs(), [None, None])

    def test_late_model_mismatch_revokes_acceptance_and_replay_after_counter_conflict(self):
        self.registry.projection_consent(True)
        self.add("child", "turn", 11, model=None, inputTokens=90)
        original = self.settle()
        self.assertEqual(analytics.agents(self.registry)[0]["input_tokens"], 90)
        self.host.execute("""UPDATE orchestration_v2_projection_provider_turns SET payload_json=json_set(
                          payload_json,'$.turnTokenUsage.inputTokens',10,'$.turnTokenUsage.outputTokens',2)""")
        self.host.commit()
        self.invoke(usage.refresh)
        self.assertIsNone(analytics.agents(self.registry)[0]["input_tokens"])
        self.assertEqual(self.settle(), original)
        self.add("child", "later", 17, model="foreign", inputTokens=0, outputTokens=0)
        self.invoke(usage.refresh)
        self.registry.projection_consent(False)
        self.assertEqual(analytics.agents(self.registry)[0]["usage_models"], ["foreign"])
        with self.assertRaisesRegex(ValueError, "model mismatch"):
            self.settle()
        self.invoke(verification.verify)
        with self.assertRaisesRegex(ValueError, "model mismatch"):
            self.invoke(verification.accept, item_id=self.job["item_id"], reason="checked")
        self.assertEqual(guidance.next_action(self.registry, self.task)["next_action"], "inspect_blocker")
        self.assertEqual(recovery.bundle(self.registry, self.task)["next_action"], "inspect_blocker")
        self.assertEqual(self.db.execute("SELECT status FROM agents").fetchone()[0], "completed")
        self.assertIsNone(self.db.execute("SELECT accepted_at FROM work_items").fetchone()[0])

    def test_current_projection_blocks_acceptance_and_replay_without_refresh_or_writes(self):
        self.registry.projection_consent(True)
        result = self.settle()
        self.host.execute("PRAGMA journal_mode=WAL")
        self.add("child", "late", 11, model="foreign", inputTokens=1)
        self.assertTrue(self.invoke(verification.verify)["green"])
        writes = self.db.total_changes

        def host_files():
            return {p.name: p.read_bytes() for p in self.path.parent.iterdir()}

        host = host_files()
        self.assertIn(self.path.name + "-wal", host)
        with guidance.readonly(self.product, self.registry.profile) as view:
            self.assertEqual(guidance.next_action(view, self.task)["next_action"], "inspect_blocker")
        self.assertEqual(recovery.bundle(self.registry, self.task)["next_action"], "inspect_blocker")
        with self.assertRaisesRegex(ValueError, "model mismatch"):
            self.settle()
        with self.assertRaisesRegex(ValueError, "model mismatch"):
            self.invoke(verification.accept, item_id=self.job["item_id"], reason="checked")
        self.assertEqual(self.db.total_changes, writes)
        self.assertEqual(host_files(), host)
        self.registry.projection_consent(False)
        with patch.object(usage, "turns", side_effect=AssertionError("no consent")):
            self.assertEqual(self.settle(), result)
            self.invoke(verification.accept, item_id=self.job["item_id"], reason="checked")

    def test_missing_model_and_counter_gap_allow_acceptance_but_late_contradiction_blocks_delivery(self):
        self.registry.projection_consent(True)
        self.add("child", "one", 11, model=None, inputTokens=1)
        self.settle()
        self.invoke(verification.verify)
        self.invoke(verification.accept, item_id=self.job["item_id"], reason="checked")
        self.end("4")
        self.begin("4.5")
        self.add("child", "two", 14, model="other", inputTokens=2)
        self.assertEqual(guidance.next_action(self.registry, self.task)["next_action"], "inspect_blocker")
        with self.assertRaisesRegex(ValueError, "model mismatch"):
            self.end("4.5")
        self.assertIsNotNone(self.db.execute("SELECT accepted_at FROM work_items").fetchone()[0])

    def test_takeover_rejects_adoption_on_projected_model_mismatch(self):
        self.registry.projection_consent(True)
        self.add("child", "one", 11, model="foreign", inputTokens=1)
        proof = dict(taskId="native", childThreadId="child", status="completed", hasPendingChildRuns=False,
                     workState="result_available", source="host", request_id=self.job["request_id"])
        self.assertEqual(self.resume([proof])["next_action"], "discard")
        with self.assertRaisesRegex(ValueError, "missing completed host"):
            self.settle(adopt=True)

    def test_turns_without_model_survive_refresh_without_execution_attribution(self):
        from pipeline import usage
        self.registry.projection_consent(True)
        self.settle(observed=dict(self.job["launch"]["target"], executedModel=None))
        self.add("child", "one", 11, model=None, inputTokens=8, cachedInputTokens=5, outputTokens=0)
        self.add("child", "two", 15, model=None, inputTokens=2, cachedInputTokens=0, outputTokens=1)
        self.assertEqual(self.invoke(usage.refresh)["changed"], 1)
        self.assertEqual(self.invoke(usage.refresh)["changed"], 0)
        self.registry.projection_consent(False)
        report = analytics.stats(self.registry, self.task)
        agent = report["tasks"][0]["agents"][0]
        self.assertEqual(agent["usage_coverage"], dict(status="complete", turns=2, covered=2))
        self.assertEqual(agent["usage_model_coverage"], "unknown")
        self.assertEqual(agent["usage_models"], [])
        self.assertIsNone(agent["executed_model"])
        self.assertEqual(agent["uncached_input_tokens"], 5)
        summary = report["summary"]
        self.assertEqual(summary["child_usage"]["total_tokens"], 11)
        self.assertEqual(set(summary["executed_models"]), {"unknown"})
        self.assertEqual(summary["executed_models"]["unknown"]["usage"]["total_tokens"], 11)

    def test_mixed_model_evidence_does_not_hide_conflicts(self):
        self.registry.projection_consent(True)
        self.add("child", "one", 11, model=None, inputTokens=8, outputTokens=3)
        self.add("child", "two", 15, inputTokens=1, outputTokens=0)
        self.settle()
        agent = analytics.agents(self.registry)[0]
        self.assertEqual(agent["input_tokens"], 9)
        self.assertEqual(agent["usage_model_coverage"], "incomplete")
        self.assertIsNone(agent["executed_model"])
        self.add("child", "three", 18, model="foreign", inputTokens=2, outputTokens=0)
        agent = analytics.agents(self.registry)[0]
        self.assertEqual(agent["usage_coverage"]["status"], "conflict")
        self.assertIsNone(agent["input_tokens"])

    def test_missing_model_does_not_validate_incomplete_or_invalid_turns(self):
        self.registry.projection_consent(True)
        self.add("child", "one", 11, model=None, inputTokens=2, outputTokens=1)
        self.host.execute("UPDATE orchestration_v2_projection_provider_turns SET completed_at=NULL")
        self.host.commit()
        self.settle(metrics=dict(inputTokens=2, outputTokens=1))
        agent = analytics.agents(self.registry)[0]
        self.assertEqual(agent["usage_coverage"], dict(status="incomplete", turns=1, covered=0))
        self.assertIsNone(agent["input_tokens"])
        self.add("child", "two", 15, model=None, inputTokens=1, cachedInputTokens=2, outputTokens=0)
        agent = analytics.agents(self.registry)[0]
        self.assertEqual(agent["usage_coverage"]["status"], "conflict")
        self.assertIsNone(agent["output_tokens"])

    def test_invalid_model_is_not_missing_evidence(self):
        self.registry.projection_consent(True)
        self.add("child", "one", 11, model=42, inputTokens=2, outputTokens=1)
        self.settle()
        agent = analytics.agents(self.registry)[0]
        self.assertEqual(agent["usage_coverage"]["status"], "conflict")
        self.assertIsNone(agent["input_tokens"])

    def test_consent_auto_deferred_refresh_and_idempotence(self):
        from pipeline import usage
        self.registry.projection_consent(True)
        self.add("parent", "parent-turn", 11, inputTokens=0, cachedInputTokens=0, outputTokens=2)
        self.settle()
        task = analytics.stats(self.registry, self.task)["tasks"][0]
        self.assertEqual(task["parents"][0]["usage_coverage"], dict(status="complete", turns=1, covered=1))
        self.assertEqual(task["agents"][0]["usage_coverage"]["status"], "unknown")
        self.assertEqual(task["budget_balance"]["total"]["unknown"], 1)
        self.add("child", "turn", 12, inputTokens=10, cachedInputTokens=7, outputTokens=1)
        before = self.path.read_bytes()
        self.assertEqual(self.invoke(usage.refresh)["changed"], 1)
        writes = self.db.total_changes
        self.assertEqual(self.invoke(usage.refresh)["changed"], 0)
        self.assertEqual(self.db.total_changes, writes)
        self.assertEqual(before, self.path.read_bytes())
        self.assertNotIn("PRIVATE", "\n".join(self.db.iterdump()))
        self.registry.projection_consent(False)
        task = analytics.stats(self.registry, self.task)["tasks"][0]
        self.assertEqual(task["total_tokens"], 13)
        self.assertEqual(task["agents"][0]["uncached_input_tokens"], 3)
        self.assertEqual(task["budget_balance"]["uncached_input"]["consumed"], 3)
        with self.assertRaises(ValueError):
            self.invoke(usage.refresh)

    def test_no_consent_wrong_model_and_ambiguous_parent(self):
        from pipeline import usage
        self.add("child", "one", 11, "foreign", inputTokens=8, outputTokens=3)
        self.add("parent", "two", 9, model=None, inputTokens=40, outputTokens=5)
        self.settle()
        self.assertIsNone(analytics.agents(self.registry)[0]["input_tokens"])
        self.registry.projection_consent(True)
        self.invoke(usage.refresh)
        task = analytics.stats(self.registry, self.task)["tasks"][0]
        self.assertEqual(task["parents"][0]["usage_coverage"]["status"], "ambiguous")
        self.assertIsNone(task["parents"][0]["input_tokens"])
        self.assertIsNone(task["agents"][0]["input_tokens"])
        self.assertEqual(task["agents"][0]["usage_coverage"]["status"], "conflict")
        self.assertEqual(task["budget_balance"]["total"]["unknown"], 2)

    def test_counter_conflict_and_late_projection_changes_are_never_charged_twice(self):
        from pipeline import usage
        self.add("child", "one", 11, inputTokens=8, outputTokens=3)
        self.registry.projection_consent(True)
        self.settle()
        self.assertEqual(analytics.agents(self.registry)[0]["input_tokens"], 8)
        self.add("child", "two", 21, inputTokens=2, outputTokens=0)
        self.invoke(usage.refresh)
        self.assertEqual(analytics.agents(self.registry)[0]["input_tokens"], 10)
        self.add("child", "two", 21, inputTokens=3, outputTokens=0)
        self.invoke(usage.refresh)
        self.assertIsNone(analytics.agents(self.registry)[0]["output_tokens"])
        self.assertEqual(self.db.execute("SELECT count(*) FROM usage WHERE agent_id IS NOT NULL").fetchone()[0], 1)

    def test_explicit_and_automatic_counts_must_agree(self):
        self.add("child", "one", 11, inputTokens=8, outputTokens=3)
        self.registry.projection_consent(True)
        self.settle(metrics=dict(inputTokens=0))
        agent = analytics.agents(self.registry)[0]
        self.assertEqual(agent["usage_coverage"]["status"], "conflict")
        self.assertIsNone(agent["input_tokens"])

    def test_wrong_model_at_terminal_and_partial_counters(self):
        from pipeline import usage
        self.add("parent", "parent-turn", 11, inputTokens=2, cachedInputTokens=1)
        self.add("child", "child-turn", 12, model="foreign", inputTokens=3, outputTokens=0)
        self.registry.projection_consent(True)
        result = self.settle()
        self.assertEqual(result["status"], "failed")
        self.assertIn("route mismatch", result["problems"])
        self.invoke(usage.refresh)
        task = analytics.stats(self.registry, self.task)["tasks"][0]
        self.assertIsNone(task["agents"][0]["input_tokens"])
        parent = task["parents"][0]
        self.assertEqual(parent["input_tokens"], 2)
        self.assertEqual(parent["uncached_input_tokens"], 1)
        self.assertIsNone(parent["output_tokens"])
        self.assertIsNone(task["total_tokens"])
