"""Mode ordering, required evidence, fresh handoff and continuation."""
import argparse
from contextlib import closing
import json
import sqlite3
from unittest.mock import patch

from pipeline import dispatch, guidance, lifecycle as life, task_commands, usage, verification, workflow, workflow_commands
from tests.test_dispatch import PipelineFixture
from tests.test_t3 import capabilities, task


class WorkflowTests(PipelineFixture):
    def setUp(self):
        super().setUp()
        self.parser = argparse.ArgumentParser()
        sub = self.parser.add_subparsers(required=True)
        for module in (task_commands, workflow_commands):
            module.register(sub)

    def verify(self):
        self.assertTrue(self.invoke(verification.verify)["green"])

    def review(self):
        for step in ("5", "6", "7", "8"):
            self.begin(step)
            with self.assertRaisesRegex(ValueError, "review index"):
                self.reserve(dispatch.REVIEW[step][0])
            with self.assertRaisesRegex(ValueError, "review index"):
                self.end(step)
            self.invoke(verification.review_index)
            with self.assertRaisesRegex(ValueError, "read-only evidence"):
                self.end(step)
            for role in dispatch.REVIEW[step]:
                job = self.reserve(role)
                self.assertEqual(job["access"], "read-only")
                self.assertEqual(self.report(job)["status"], "completed")
            result = self.end(step)
        return result

    def execute(self):
        self.begin("4")
        job, = self.launch_group()
        self.file.write_text("fixed\n")
        self.assertEqual(self.finish_writer(job)["status"], "completed")
        self.verify()
        with self.assertRaisesRegex(ValueError, "parent-accepted"):
            self.end("4")
        self.invoke(verification.accept, item_id=job["item_id"], reason="meets plan")
        self.end("4")
        self.begin("4.5")
        self.end("4.5")

    def handoff(self, *, reviewed=True):
        original = self.file.read_text()
        entry = self.begin("9")
        if "reviews" in entry or "handoff" in entry:
            decision, = self.call("stage-report", self.task)["decisions"]
            self.assertEqual(decision["reason"], "explicitly confirmed")
            self.assertEqual(decision["scope"], "handoff" if reviewed else "reviews")
        self.end("9")
        self.begin("10")
        self.verify()
        with self.assertRaisesRegex(ValueError, "local draft"):
            self.end("10")
        self.call("draft", *self.flags, "--name", "draft.md", "--content", "Summary and checks")
        self.file.write_text("newer\n")
        with self.assertRaisesRegex(ValueError, "verification"):
            self.end("10")
        self.verify()
        self.call("draft", *self.flags, "--name", "drift.md", "--content", "New code and checks")
        with self.assertRaisesRegex(ValueError, "step 8 review" if reviewed else "step 9 reviews"):
            self.end("10")
        self.assertEqual(dispatch.active(self.db, self.task)["name"], "10")
        self.file.write_text(original)
        (self.root / "README.md").write_text("Usage\n")
        with self.assertRaisesRegex(ValueError, "verification"):
            self.end("10")
        self.verify()
        with self.assertRaisesRegex(ValueError, "local draft"):
            self.end("10")
        self.call("draft", *self.flags, "--name", "draft-v2.md", "--content", "Updated summary and checks")
        self.verify()
        with self.assertRaisesRegex(ValueError, "local draft"):
            self.end("10")
        self.call("draft", *self.flags, "--name", "draft-v3.md", "--content", "Latest verification")
        self.assertIsNone(self.end("10")["next_step"])
        self.assertFalse(self.db.execute("SELECT 1 FROM leases").fetchone())

    def test_quick_cli_and_final_freshness(self):
        self.run_task()
        self.assertEqual(self.call("stage-report", self.task)["next_step"], "4")
        with self.assertRaises(ValueError):
            self.begin("4.5")
        self.call("start", *self.flags, "4")
        with self.assertRaises(ValueError):
            self.end("4")
        item = self.call("batch", self.task)[0]
        job = self.call("dispatch", *self.flags, "--host-workspace", str(self.root),
                        "--role", "implementer", "--item-id", item["item_id"],
                        "--file", "source", "--capabilities", json.dumps(capabilities()))
        self.call("record", *self.flags, "--request-id", job["request_id"], "--status", "completed",
                  "--host", json.dumps(dict(taskId="t3", status="completed", workState="result_available",
                                            hasPendingChildRuns=False)),
                  "--observed", json.dumps(job["launch"]["target"]),
                  "--summary", "tests added")
        self.call("verify", *self.flags)
        self.call("accept", *self.flags, "--item-id", item["item_id"], "--reason", "checked")
        self.call("finish", *self.flags, "4", "--note", "accepted")
        self.begin("4.5")
        self.file.write_text("more")
        with self.assertRaises(ValueError):
            self.end("4.5")
        self.verify()
        self.end("4.5")
        self.assertIsNone(self.call("stage-report", self.task)["next_step"])
        self.assertEqual(self.call("stage-report", self.task, "--step", "4")["note"], "accepted")
        self.assertFalse(self.db.execute("SELECT 1 FROM leases").fetchone())

    def test_parent_quick_resumes_active_step_without_replay(self):
        self.run_task()
        self.begin("4")
        self.verify()
        self.end("4")
        self.begin("4.5")
        self.resume()
        with self.assertRaises(ValueError):
            self.begin("4")
        with self.assertRaises(ValueError):
            self.end("4.5")
        self.verify()
        self.end("4.5")
        self.assertEqual(self.db.execute("SELECT count(*) FROM steps").fetchone()[0], 2)
        self.assertEqual(self.db.execute("SELECT status FROM tasks").fetchone()[0], "completed")

    def test_four_requires_latest_accepted_fingerprint_even_after_another_pass(self):
        self.run_task("from-plan", plan=task(1, "source") + task(2, "second", "1"))
        self.decision("plan")
        self.begin("4")
        for path in (self.file, self.root / "second"):
            item = dispatch.ready(self.registry, self.task)[0]["item_id"]
            job, = self.launch_group()
            self.assertEqual((job["item_id"], job["files"]), (item, [path.name]))
            path.write_text("implemented\n")
            self.assertEqual(self.finish_writer(job)["status"], "completed")
            self.verify()
            self.invoke(verification.accept, item_id=item, reason="reviewed")
        path.unlink()
        self.verify()
        with self.assertRaisesRegex(ValueError, "parent-accepted"):
            self.end("4")
        path.write_text("implemented\n")
        self.verify()
        self.end("4")
        path.write_text("changed after step four")
        self.verify()
        with self.assertRaisesRegex(ValueError, "parent-accepted"):
            self.begin("4.5")
        path.write_text("implemented\n")
        self.verify()
        self.begin("4.5")

    def test_stage_report_limits_usage_and_decision_reasons_to_selected_step(self):
        self.run_task()
        step = self.begin("4")
        self.invoke(life.decide, scope="design", verdict="approved", reason="keeps API stable token=private")
        job = self.reserve()
        self.report(job, metrics={"inputTokens": 0, "outputTokens": 3, "cachedInputTokens": 0})
        self.db.execute("""INSERT INTO usage(task_id,run_id,input_tokens,output_tokens)
                        SELECT task_id,id,500,600 FROM runs""")
        self.verify()
        self.invoke(verification.accept, item_id=job["item_id"], reason="reviewed")
        report = self.end("4")
        self.assertEqual(report["child_usage"]["coverage"], "complete")
        self.assertEqual(report["child_usage"]["total_tokens"], 3)
        self.assertEqual(report["child_usage"]["cached_tokens"], 0)
        self.assertEqual(report["parent_usage"]["coverage"], "unknown")
        self.assertIsNone(report["parent_usage"]["total_tokens"])
        self.db.execute("""INSERT INTO usage(task_id,run_id,input_tokens,output_tokens,details)
                        SELECT task_id,id,2,0,? FROM runs""",
                        (json.dumps({"step_id": step["step_id"], "raw": "private"}),))
        self.begin("4.5")
        self.decision("followup")
        final = self.end("4.5")
        self.assertEqual([d["scope"] for d in final["decisions"]], ["followup"])
        self.assertEqual(final["child_usage"]["expected"], 0)
        self.assertIsNone(final["parent_usage"]["total_tokens"])
        saved = self.call("stage-report", self.task, "--step", "4")
        self.assertEqual(saved["parent_usage"]["total_tokens"], 2)
        self.assertEqual(saved["parent_usage"]["coverage"], "complete")
        decision, = saved["decisions"]
        self.assertEqual(decision["scope"], "design")
        self.assertIn("keeps API stable", decision["reason"])
        self.assertNotIn("private", json.dumps(saved))

    def test_stage_report_reads_only_unambiguous_parent_turns_from_explicit_database(self):
        self.run_task(thread_id="parent")
        self.begin("4")
        self.verify()
        self.end("4")
        self.db.execute("UPDATE runs SET started_at=1")
        self.db.execute("UPDATE steps SET started_at=10,finished_at=20")
        path = self.home / "projection.sqlite"
        args = ("stage-report", self.task, "--step", "4")
        self.assertIsNone(self.call(*args)["parent_usage"]["total_tokens"])
        args += ("--database", path)
        self.assertIsNone(self.call(*args)["parent_usage"]["total_tokens"])
        self.assertFalse(path.exists())
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE orchestration_v2_projection_provider_turns "
                       "(provider_turn_id,thread_id,started_at,completed_at,payload_json)")

            def add(turn, thread, start, end):
                stamps = [f"1970-01-01T00:00:{ts:02d}Z" for ts in (start, end)]
                payload = dict(turnTokenUsage=dict(usageScope="main_agent", usageStatus="complete",
                                                   inputTokens=4, outputTokens=0, cachedInputTokens=2))
                db.execute("INSERT INTO orchestration_v2_projection_provider_turns VALUES(?,?,?,?,?)",
                           (turn, thread, *stamps, json.dumps(payload)))
                db.commit()

            add("before", "parent", 5, 9)
            add("other", "child", 11, 12)
            add("after", "parent", 21, 22)
            self.assertEqual(self.call(*args)["parent_usage"]["coverage"], "unknown")
            add("inside", "parent", 12, 14)
            before = path.read_bytes()
            measured = self.call(*args)["parent_usage"]
            self.assertEqual(measured["coverage"], "complete")
            self.assertEqual((measured["total_tokens"], measured["cached_tokens"]), (4, 2))
            self.assertEqual(path.read_bytes(), before)
            self.assertIsNone(self.db.execute("SELECT 1 FROM usage").fetchone())
            run = self.db.execute("SELECT r.*,s.thread_id FROM runs r JOIN sessions s ON s.run_id=r.id").fetchone()
            self.assertEqual(len(usage._parent_rows(self.db, run, path)), 3)
            self.db.execute("""INSERT INTO agents(id,task_id,request_id,thread_id)
                               VALUES('child',?,'request','parent')""", (self.task,))
            self.assertIsNone(usage._parent_rows(self.db, run, path))
            ambiguous = self.call(*args)["parent_usage"]
            self.assertEqual(ambiguous["coverage"], "unknown")
            self.assertIsNone(ambiguous["total_tokens"])
            self.db.execute("UPDATE agents SET thread_id='child'")
            self.assertEqual(self.call(*args)["parent_usage"], measured)
            self.db.execute("UPDATE sessions SET thread_id=NULL")
            self.assertIsNone(self.call(*args)["parent_usage"]["total_tokens"])
            self.db.execute("UPDATE sessions SET thread_id='parent'")
            self.db.execute("UPDATE runs SET finished_at=16")
            self.assertEqual(self.call(*args)["parent_usage"]["coverage"], "unknown")
            self.db.execute("UPDATE runs SET finished_at=NULL")
            add("crossing", "parent", 18, 21)
            self.assertEqual(self.call(*args)["parent_usage"]["coverage"], "unknown")

    def test_full_baseline_plan_approval_and_handoff_gate(self):
        self.run_task("full")
        self.begin("0")
        with self.assertRaises(ValueError):
            self.end("0")
        self.verify()
        self.end("0")
        self.begin("1")
        self.end("1")
        self.begin("2")
        with self.assertRaises(ValueError):
            self.end("2")
        self.invoke(life.set_plan, plan=task(1, "source"), items=["fix"])
        with self.assertRaisesRegex(ValueError, "fresh full"):
            self.end("2")
        self.verify()
        self.end("2")
        self.begin("3")
        with self.assertRaises(ValueError):
            self.begin("4")
        self.decision("plan")
        with self.assertRaisesRegex(ValueError, "plan-review"):
            self.end("3")
        first = self.reserve("plan-review")
        self.assertEqual(first["lens"], "completeness")
        self.report(first)
        self.decision("plan", "rejected")
        with self.assertRaises(ValueError):
            self.end("3")
        self.decision("plan")
        with self.assertRaisesRegex(ValueError, "scope"):
            self.end("3")
        second = self.reserve("plan-review")
        self.assertEqual(second["lens"], "scope")
        self.assertEqual(second["attempt"], 1)
        self.report(second)
        with self.assertRaisesRegex(ValueError, "approval must follow"):
            self.end("3")
        self.decision("plan")
        self.end("3")
        self.execute()
        self.review()
        with self.assertRaisesRegex(ValueError, "handoff"):
            self.begin("9")
        self.decision("handoff")
        self.file.write_text("changed after review\n")
        self.verify()
        with self.assertRaisesRegex(ValueError, "step 8 review"):
            self.begin("9")
        self.file.write_text("fixed\n")
        self.verify()
        self.handoff()

    def test_optional_bootstrap_first_only(self):
        self.run_task("full")
        self.rules.rename(self.root / "rules.example")
        self.begin("-1")
        with self.assertRaises(ValueError):
            self.end("-1")
        self.report(self.reserve("bootstrap"))
        self.assertEqual(self.end("-1")["next_step"], "0")
        with self.assertRaises(ValueError):
            self.begin("-1")

    def test_plan_items_and_dispatch_share_headers_and_checkboxes(self):
        done = task(1, "first", done=True).replace("- [x]", "* [X]")
        pending = task(3, "source", "1").replace("Task", "Iteration").replace("- [ ]", "* [ ]")
        self.run_task("from-plan", plan=done+pending)
        self.decision("plan")
        self.begin("4")
        self.assertEqual(tuple(self.db.execute("SELECT position,title FROM work_items").fetchone()),
                         (3, "Iteration 3: example"))
        item, = dispatch.ready(self.registry, self.task)
        self.assertEqual((item["number"], item["files"]), (3, ["source"]))
        with self.assertRaisesRegex(ValueError, "checkboxes"):
            workflow._plan_items(self.root, done+pending.replace("* [ ]", "text")+task(4, "b"))

    def test_validate_all_unfinished_tasks_before_starting_four(self):
        prefix = "".join(task(n, f"file{n}") for n in range(1, 4))
        valid = task(4, "source", "1, 2, 3")
        self.assertEqual(len(workflow._plan_items(self.root, prefix + valid)), 4)
        for suffix in (task(4, "source", "99"), task(4, "source", "4"),
                       task(4, "source", "5") + task(5, "later"), task(4, "source", "invalid"),
                       task(4, "../outside"), task(4, ".env"), task(4, "a`, `A"), task(4, "source/child"),
                       valid.replace("**Files:**", "Unclear:"),
                       valid.replace("Depends on:", "- Modify: ../bad\nDepends on:")):
            with self.subTest(suffix=suffix), self.assertRaises(ValueError):
                workflow._plan_items(self.root, prefix + suffix)
        self.run_task("from-plan", plan=prefix + task(4, "source", "99"))
        self.decision("plan")
        with self.assertRaisesRegex(ValueError, "dependencies"):
            self.begin("4")
        for table in ("steps", "work_items"):
            self.assertIsNone(self.db.execute(f"SELECT 1 FROM {table}").fetchone())

    def start_plan_review(self, plan=task(1, "source"), **kwargs):
        self.run_task("full", plan=plan, **kwargs)
        self.begin("0")
        self.verify()
        self.end("0")
        for step in ("1", "2"):
            self.begin(step)
            self.end(step)
        self.begin("3")

    def test_invalid_late_dependency_blocks_three_and_allows_revision(self):
        prefix = "".join(task(n, f"file{n}") for n in range(1, 4))
        self.start_plan_review(plan=prefix + task(4, "source", "99"))
        for lens in dispatch.PLAN_LENSES:
            self.report(self.reserve("plan-review"))
        self.decision("plan")
        with self.assertRaisesRegex(ValueError, "dependencies"):
            self.end("3")
        self.assertIsNone(self.db.execute("SELECT 1 FROM work_items").fetchone())
        self.invoke(life.set_plan, plan=prefix + task(4, "source", "3"), revise=True)
        self.verify()
        for lens in dispatch.PLAN_LENSES:
            self.report(self.reserve("plan-review"))
        self.decision("plan")
        self.end("3")
        self.begin("4")
        self.assertEqual(self.db.execute("SELECT count(*) FROM work_items").fetchone()[0], 4)

    def test_three_rejects_invalid_files_and_checkboxes_before_advancement(self):
        self.start_plan_review(plan=task(1, "source") + task(2, "../outside"))
        self.decision("plan")
        with self.assertRaisesRegex(ValueError, "Files block"):
            self.end("3")
        with self.assertRaisesRegex(ValueError, "checkboxes"):
            self.invoke(life.set_plan, plan=task(1, "source").replace("- [ ]", "text"), revise=True)
        self.assertEqual(dispatch.active(self.db, self.task)["name"], "3")

    def test_three_checks_explicit_work_items_while_revision_is_possible(self):
        self.start_plan_review(plan=task(2, "source"), items=["custom"])
        self.decision("plan")
        with self.assertRaisesRegex(ValueError, "work items"):
            self.end("3")
        self.invoke(life.set_plan, plan=task(1, "source"), revise=True)
        self.assertEqual(self.db.execute("SELECT title FROM work_items").fetchone()[0], "custom")

    def test_guidance_and_reservations_count_retries_per_plan_version_and_lens(self):
        self.start_plan_review(budgets={"max_retries_per_task": 1})

        def check(lens, attempt, status):
            hint = guidance.next_action(self.registry, self.task)
            self.assertEqual(hint["next_action"], "dispatch")
            job = self.reserve("plan-review")
            for field, expected in (("lens", lens), ("attempt", attempt), ("plan_id", job["plan_id"])):
                self.assertEqual(hint["brief"][field], expected)
                self.assertEqual(job[field], expected)
            self.report(job, status)
            if status != "completed":
                self.discard(job)
            return job["plan_id"]

        first = check("completeness", 1, "failed")
        check("completeness", 2, "completed")
        check("scope", 1, "failed")
        check("scope", 2, "failed")
        exhausted = guidance.next_action(self.registry, self.task)
        self.assertEqual(exhausted["next_action"], "checkpoint_budget_exhausted")
        self.assertIsNone(exhausted["brief"])
        with self.assertRaisesRegex(ValueError, "retry budget"):
            self.reserve("plan-review")
        self.invoke(life.set_plan, plan=task(1, "replacement"), revise=True)
        self.verify()
        self.assertNotEqual(check("completeness", 1, "completed"), first)

    def test_plan_lenses_parallel_claims_and_independent_retries(self):
        self.start_plan_review(budgets={"max_retries_per_task": 1})
        with self.assertRaisesRegex(ValueError, "lens"):
            self.invoke(dispatch.reserve, role="plan-review", lens="unknown", capabilities=capabilities())
        args = ("dispatch", *self.flags, "--host-workspace", str(self.root), "--role", "plan-review",
                "--capabilities", json.dumps(capabilities()), "--lens", "scope")
        scope = self.call(*args)
        self.assertEqual(scope["lens"], "scope")
        with self.assertRaisesRegex(ValueError, "duplicate"):
            self.call(*args)
        complete = self.reserve("plan-review")
        self.assertEqual(complete["lens"], "completeness")
        with self.assertRaisesRegex(ValueError, "duplicate"):
            self.reserve("plan-review")
        self.report(scope, "failed", metrics={"inputTokens": 2, "outputTokens": 0})
        self.report(complete, "partial")
        self.discard(scope)
        self.discard(complete)
        retry = self.call(*args)
        peer = self.reserve("plan-review")
        self.assertEqual((retry["attempt"], peer["attempt"]), (2, 2))
        self.report(peer, host=dict(self.packet_receipt(peer)["host"], taskId="first", childThreadId="reviewer"))
        second = dict(self.packet_receipt(retry)["host"], taskId="second")
        for host in (dict(second, taskId="first"), dict(second, childThreadId="reviewer")):
            with self.assertRaisesRegex(ValueError, "duplicate"):
                self.report(retry, host=host)
        self.report(retry, host=second)
        with self.assertRaisesRegex(ValueError, "duplicate"):
            self.call(*args)
        self.decision("plan")
        report = self.end("3")
        self.assertEqual([a["lens"] for a in report["agents"]], ["scope", "completeness"] * 2)
        self.assertEqual(report["child_usage"]["coverage"], "incomplete")
        self.assertEqual(report["child_usage"]["measured"], 1)
        self.assertEqual(report["child_usage"]["expected"], 4)
        self.assertIsNone(report["child_usage"]["total_tokens"])

    def test_adaptive_plan_lenses_are_both_fresh_after_takeover(self):
        self.start_plan_review(review_policy="standard")
        for _ in dispatch.PLAN_LENSES:
            self.report(self.reserve("plan-review"))
        self.decision("plan")
        self.resume()
        self.verify()
        with self.assertRaisesRegex(ValueError, "completeness.*scope"):
            self.end("3")
        self.assertEqual(self.reserve("plan-review")["lens"], "completeness")

    def test_plan_lenses_must_cover_the_same_current_inputs(self):
        self.start_plan_review()
        self.report(self.reserve("plan-review"))
        self.file.write_text("changed inputs")
        self.verify()
        scope = self.invoke(dispatch.reserve, role="plan-review", lens="scope", capabilities=capabilities())
        self.report(scope)
        self.decision("plan")
        with self.assertRaisesRegex(ValueError, "completeness"):
            self.end("3")
        fresh = self.reserve("plan-review")
        self.assertEqual((fresh["lens"], fresh["attempt"]), ("completeness", 2))
        self.report(fresh)
        with self.assertRaisesRegex(ValueError, "approval must follow"):
            self.end("3")
        self.decision("plan")
        self.end("3")

    def test_revision_preserves_plan_and_requires_both_new_reviews_and_approval(self):
        self.start_plan_review(budgets={"max_retries_per_task": 0})
        first = self.reserve("plan-review")
        revised = task(1, "replacement")
        with self.assertRaisesRegex(ValueError, "outstanding"):
            self.invoke(life.set_plan, plan=revised, revise=True)
        self.report(first)
        self.report(self.reserve("plan-review"))
        self.decision("plan")
        with self.assertRaisesRegex(ValueError, "already"):
            self.invoke(life.set_plan, plan=revised)
        new = self.call("plan", *self.flags, "--revise", "--plan", revised)
        self.assertEqual(new["name"], "plan-v2.md")
        old = self.call("artifact", self.task, "--name", "plan.md")
        self.assertEqual(old["content"], task(1, "source"))
        with self.assertRaisesRegex(ValueError, "approval must follow"):
            self.end("3")
        resumed = self.resume()
        self.assertEqual(resumed["plan_path"], str(self.registry.root / new["path"]))
        self.verify()
        self.decision("plan")
        with self.assertRaisesRegex(ValueError, "completeness.*scope"):
            self.end("3")
        for lens in dispatch.PLAN_LENSES:
            job = self.reserve("plan-review")
            self.assertEqual(job["plan_id"], new["id"])
            self.assertEqual((job["lens"], job["attempt"]), (lens, 1))
            self.assertEqual(self.report(job)["status"], "completed")
        with self.assertRaisesRegex(ValueError, "approval must follow"):
            self.end("3")
        self.decision("plan")
        self.end("3")
        self.begin("4")
        self.assertEqual(dispatch.ready(self.registry, self.task)[0]["files"], ["replacement"])
        with self.assertRaisesRegex(ValueError, "full step 3"):
            self.invoke(life.set_plan, plan=task(1, "other"), revise=True)

    def test_plan_revision_limit_and_explicit_work_items(self):
        self.start_plan_review(items=["custom title"])
        original = dict(self.db.execute("SELECT * FROM work_items").fetchone())
        with self.assertRaisesRegex(ValueError, "work items"):
            self.invoke(life.set_plan, plan=task(2, "two"), revise=True)
        with self.assertRaisesRegex(ValueError, "work items"):
            self.invoke(life.set_plan, plan=task(1, "other"), items=["extra"], revise=True)
        for version in range(2, 5):
            plan = task(1, f"file{version}")
            self.invoke(life.set_plan, plan=plan, revise=True)
        with self.assertRaisesRegex(ValueError, "limit"):
            self.invoke(life.set_plan, plan=task(1, "too-many"), revise=True)
        self.assertEqual(dispatch.plan_text(self.registry, life.state(self.db, self.task)), plan)
        self.assertEqual([dict(r) for r in self.db.execute("SELECT * FROM work_items")], [original])
        self.assertEqual(self.db.execute("SELECT count(*) FROM artifacts WHERE kind='plan'").fetchone()[0], 4)

    def test_review_only_requires_verified_tree_and_stops_at_eight(self):
        self.run_task("review-only")
        with self.assertRaises(ValueError):
            self.begin("5")
        self.file.write_text("local changes for review\n")
        self.verify()
        result = self.review()
        self.assertIsNone(result["next_step"])
        with self.assertRaises(ValueError):
            self.begin("9")

    def test_review_index_cli_forwards_optional_comparison_base(self):
        with patch.object(verification, "review_index", return_value={}) as index:
            parser = argparse.ArgumentParser()
            workflow_commands.register(parser.add_subparsers(required=True))
            for flags, base in (([], None), (["--comparison-base", "a" * 40], "a" * 40)):
                args = parser.parse_args(["review-index", *self.flags, "--impact", "source", *flags])
                args.handler(self.registry, args)
                index.assert_called_with(self.registry, task_id=self.task, owner="one", generation=1,
                                         impacts=["source"], comparison_base=base)

    def test_from_plan_cannot_approve_before_plan_or_skip_execution(self):
        self.run_task("from-plan")
        self.decision("plan")
        with self.assertRaises(ValueError):
            self.begin("4")
        self.invoke(life.set_plan, plan=task(1, "source"))
        with self.assertRaises(ValueError):
            self.begin("4")
        self.decision("plan")
        with self.assertRaises(ValueError):
            self.begin("5")
        self.execute()
        self.resume()
        with self.assertRaises(ValueError):
            self.begin("5")
        self.verify()
        self.begin("5")

    def test_pr_only_requires_reviews_or_waiver_and_fresh_green(self):
        self.run_task("pr-only")
        with self.assertRaises(ValueError):
            self.begin("9")
        self.verify()
        with self.assertRaisesRegex(ValueError, "reviews"):
            self.begin("9")
        self.decision("reviews", "waived")
        self.handoff(reviewed=False)

    def test_pr_only_confirmation_binds_implementation_and_original_decision(self):
        self.run_task("pr-only")
        self.verify()
        self.decision("reviews", "confirmed")
        self.begin("9")
        self.file.write_text("changed after confirmation\n")
        self.verify()
        with self.assertRaisesRegex(ValueError, "step 9 reviews"):
            self.end("9")
        self.file.write_text("base\n")
        self.verify()
        self.decision("reviews", "waived")
        with self.assertRaisesRegex(ValueError, "superseded"):
            self.end("9")

    def test_ten_requires_own_pass_and_unsuperseded_reviews(self):
        self.run_task("pr-only")
        self.verify()
        self.decision("reviews", "confirmed")
        self.begin("9")
        self.end("9")
        self.begin("10")
        self.call("draft", *self.flags, "--name", "old.md", "--content", "Earlier pass")
        with self.assertRaisesRegex(ValueError, "verification must start in step 10"):
            self.end("10")
        self.verify()
        self.call("draft", *self.flags, "--name", "current.md", "--content", "Full pass")
        self.decision("reviews", "rejected")
        with self.assertRaisesRegex(ValueError, "reviews"):
            self.end("10")

    def test_from_plan_handoff_binds_index_and_worktree_except_plain_docs(self):
        self.run_task("from-plan", plan=task(1, "source"))
        self.decision("plan")
        self.execute()
        self.decision("handoff")
        self.review()
        with self.assertRaisesRegex(ValueError, "handoff approval must follow"):
            self.begin("9")
        self.decision("handoff")
        self.begin("9")
        self.file.write_text("unreviewed\n")
        self.git("add", "source")
        self.file.write_text("fixed\n")
        self.verify()
        with self.assertRaisesRegex(ValueError, "step 8 review"):
            self.end("9")
        self.git("restore", "--staged", "source")
        docs = self.root / "docs"
        docs.mkdir()
        script = docs / "build.py"
        script.write_text("print(1)\n")
        self.verify()
        with self.assertRaisesRegex(ValueError, "step 8 review"):
            self.end("9")
        script.unlink()
        guide = docs / "guide.md"
        guide.write_text("Guide\n")
        self.git("add", "docs/guide.md")
        with self.assertRaisesRegex(ValueError, "verification"):
            self.end("9")
        self.verify()
        self.end("9")
        self.begin("10")
        self.verify()
        self.call("draft", *self.flags, "--name", "draft.md", "--content", "Docs and checks")
        self.assertIsNone(self.end("10")["next_step"])

    def test_eval_requires_disposable_plan_and_stops_with_local_handoff(self):
        self.run_task("eval", plan=task(1, "source"))
        with self.assertRaisesRegex(ValueError, "disposable"):
            self.begin("4")
        self.decision("disposable", "confirmed")
        self.execute()
        self.review()
        self.handoff()
        self.assertEqual(self.db.execute("SELECT status FROM evals").fetchone()[0], "verified")

    def test_finding_and_counter_survive_resume(self):
        self.run_task()
        self.begin("4")
        issue = self.call("finding", *self.flags, "--severity", "MAJOR", "--summary", "edge case",
                          "--path", "source", "--line", "1")
        kwargs = dict(counter="task_retries", reason="failed tests")
        self.invoke(workflow.bump, **kwargs)
        self.resume()
        self.assertEqual(self.invoke(workflow.bump, **kwargs)["value"], 2)
        with self.assertRaisesRegex(ValueError, "limit"):
            self.invoke(workflow.bump, **kwargs)
        self.invoke(workflow.verdict, finding_id=issue["finding_id"], verdict="confirmed", reason="reproduced")
        with self.assertRaises(ValueError):
            self.invoke(workflow.verdict, finding_id=issue["finding_id"], verdict="fixed", reason="fixed")
        self.verify()
        with self.assertRaisesRegex(ValueError, "open findings"):
            self.end("4")
        self.invoke(workflow.verdict, finding_id=issue["finding_id"], verdict="fixed", reason="verified")
        report = self.end("4")
        self.assertEqual([d["reason"] for d in report["decisions"]], ["reproduced", "verified"])

    def test_fixed_requires_check_started_after_finding_confirmation_and_repair(self):
        self.run_task()
        self.begin("4")
        self.verify()
        issue = self.invoke(workflow.finding, severity="major", summary="edge case")
        params = dict(finding_id=issue["finding_id"], reason="reviewed")
        with self.assertRaisesRegex(ValueError, "verification must start"):
            self.invoke(workflow.verdict, verdict="fixed", **params)

        run = verification.checks.run_checks

        def confirm_during_check(*args, **kwargs):
            self.invoke(workflow.verdict, verdict="confirmed", **params)
            return run(*args, **kwargs)

        with patch.object(verification.checks, "run_checks", side_effect=confirm_during_check):
            self.verify()
        with self.assertRaisesRegex(ValueError, "verification must start"):
            self.invoke(workflow.verdict, verdict="fixed", **params)
        self.verify()
        self.invoke(workflow.bump, counter="verify_repairs", reason="repair cycle")
        with self.assertRaisesRegex(ValueError, "verification must start"):
            self.invoke(workflow.verdict, verdict="fixed", **params)
        self.verify()
        self.invoke(workflow.verdict, verdict="fixed", **params)
