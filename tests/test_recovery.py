"""Recovery evidence, uncertainty, and preservation across sessions."""
import json
from pathlib import Path

from pipeline import dispatch, lifecycle as life, recovery, verification
from pipeline.registry import Registry, active_slots, attempt_state, change_blockers
from tests.test_dispatch import PipelineFixture
from tests.test_lifecycle import Fixture
from tests.test_t3 import settled


class NativeRecoveryTests(PipelineFixture):
    def setUp(self):
        super().setUp()
        self.run_task("review-only")
        self.file.write_text("patch")
        self.assertTrue(self.invoke(verification.verify)["green"])
        self.begin("5")
        self.invoke(verification.review_index)
        self.job = self.reserve("testing")
        request = self.job["request_id"]
        self.proof = settled("interrupted", request_id=request, clientRequestId=request, taskId="native",
                             childThreadId="thread", childRunId="run", source="T3",
                             startedAt="2026-12-01T00:00:00Z", completedAt="2026-12-01T00:00:06Z")

    def test_takeover_closes_lost_launch_reply_once_and_preserves_history(self):
        self.invoke(life.pause, reason="switch")
        history = list(self.db.execute("SELECT * FROM events ORDER BY id"))
        self.registry.close()
        self.registry = Registry(self.product)
        self.db = self.registry.db
        for proof in (dict(self.proof, childThreadId=None), dict(self.proof, hasPendingChildRuns=True),
                      dict(self.proof, latestTerminalRunId="wrong"), dict(self.proof, clientRequestId="wrong")):
            with self.assertRaises(ValueError):
                recovery.resume(self.registry, self.task, "two", 1, jobs=[proof])
            self.assertEqual(len(active_slots(self.db, self.task)), 1)
        recovery.resume(self.registry, self.task, "two", 1, jobs=[dict(self.proof, metrics={"inputTokens": 3})])
        self.assertEqual(list(self.db.execute("SELECT * FROM events ORDER BY id LIMIT ?", (len(history),))), history)
        job, = self.db.execute("SELECT * FROM agents")
        self.assertEqual(job["generation"], 1)
        self.assertFalse(attempt_state(job).creditable)
        self.assertEqual(json.loads(job["details"])["settlement_v1"]["host_status"], "interrupted")
        self.assertFalse(active_slots(self.db, self.task))
        dispatch.require_idle(self.db, self.task)
        self.assertEqual(tuple(self.db.execute("SELECT input_tokens,output_tokens,duration_s FROM usage").fetchone()),
                         (3, None, 6))
        with self.assertRaisesRegex(ValueError, "stale"):
            recovery.resume(self.registry, self.task, "two", 1, jobs=[self.proof])
        with self.assertRaisesRegex(ValueError, "stale"):
            self.invoke(dispatch.record, request_id=self.job["request_id"], host={})

    def test_changed_review_input_still_blocks_after_takeover(self):
        self.file.write_text("unexpected")
        self.resume([self.proof])
        self.assertFalse(active_slots(self.db, self.task))
        job, = change_blockers(self.db, self.task)
        self.assertIn("changed inputs", json.loads(job["details"])["problems"])

    def test_reported_review_edits_block_takeover_disposition_without_storing_paths(self):
        request = self.reserve("quality")["request_id"]
        interrupted = dict(self.proof, changedFiles=["NEVER_STORE"])
        cancelled = dict(interrupted, request_id=request, clientRequestId=request, status="cancelled",
                         taskId="other", childThreadId="other-thread", childRunId="other-run")
        self.resume([interrupted, cancelled])
        self.assertFalse(active_slots(self.db, self.task))
        blockers = list(change_blockers(self.db, self.task))
        self.assertEqual({job["request_id"] for job in blockers}, {interrupted["request_id"], request})
        for job in blockers:
            details = json.loads(job["details"])
            self.assertIn("changed inputs", details["problems"])
            self.assertNotIn("disposition", details)
        self.assertNotIn("NEVER_STORE", "\n".join(self.db.iterdump()))

    def test_wrong_model_in_recovered_success_cannot_be_adopted(self):
        target = self.job["launch"]["target"]
        proof = dict(self.proof, status="completed", observed=dict(target, executedModel="foreign"))
        self.assertEqual(self.resume([proof])["next_action"], "discard")
        self.assertFalse(active_slots(self.db, self.task))
        details = json.loads(self.db.execute("SELECT details FROM agents").fetchone()[0])
        self.assertTrue(details["route_mismatch"])
        self.assertEqual(details["rejection_v1"], ["route mismatch"])


class WriterTakeoverTests(PipelineFixture):
    def test_adoption_checks_writer_delta_saved_during_takeover(self):
        self.run_task()
        self.begin("4")
        job = self.reserve()
        self.file.write_text("reported")
        ids = dict(taskId="native", clientRequestId=job["request_id"], childThreadId="thread", childRunId="run")
        proof = settled(**ids, source="T3", request_id=job["request_id"], changedFiles=["source"])
        self.assertEqual(self.resume([proof])["next_action"], "adopt_or_discard")
        self.file.write_text("later edit")
        target = job["launch"]["target"]
        event = self.report(job, host=ids, adopt=True, settle=True, observed=dict(target, executedModel=target["model"]))
        self.assertIn("changed writer evidence", event["rejection_v1"])
        self.assertEqual(len(change_blockers(self.db, self.task)), 1)
        self.assertEqual(self.file.read_text(), "later edit")

    def test_recovered_writer_cannot_omit_invalid_attribution_on_adoption(self):
        self.run_task()
        self.begin("4")
        job = self.reserve()
        ids = dict(taskId="native", clientRequestId=job["request_id"], childThreadId="thread", childRunId="run")
        proof = settled(**ids, source="T3", request_id=job["request_id"], changedFiles=["NEVER_STORE"])
        self.assertEqual(self.resume([proof])["next_action"], "discard")
        self.assertFalse(active_slots(self.db, self.task))
        writer, = change_blockers(self.db, self.task)
        self.assertIn("invalid host file attribution", json.loads(writer["details"])["rejection_v1"])
        self.assertNotIn("NEVER_STORE", "\n".join(self.db.iterdump()))
        target = job["launch"]["target"]
        with self.assertRaisesRegex(ValueError, "missing completed host evidence"):
            self.report(job, host=ids, adopt=True, settle=True, observed=dict(target, executedModel=target["model"]))

    def test_adoption_preserves_original_native_duration_and_attempt(self):
        self.run_task()
        self.begin("4")
        job = self.reserve()
        ids = dict(taskId="native", clientRequestId=job["request_id"], childThreadId="thread", childRunId="run")
        proof = settled(**ids, source="T3", request_id=job["request_id"], metrics={"inputTokens": 5},
                        startedAt="2026-12-01T00:00:00Z", completedAt="2026-12-01T00:00:06Z")
        self.assertEqual(self.resume([proof])["next_action"], "adopt_or_discard")
        target = job["launch"]["target"]
        event = self.report(job, host=ids, adopt=True, settle=True, observed=dict(target, executedModel=target["model"]))
        self.assertEqual(event["settlement_v1"]["reported"]["inputTokens"], 5)
        self.assertEqual([tuple(r) for r in self.db.execute("SELECT input_tokens,output_tokens,duration_s FROM usage")],
                         [(5, None, 6)])
        self.assertEqual(self.db.execute("SELECT attempt FROM work_items").fetchone()[0], 1)


class RecoveryTest(Fixture):
    def restart(self):
        self.registry.close()
        self.registry = Registry(self.product)

    def proof(self, run):
        return {"owner": "one", "run_id": run, "status": "stopped", "source": "host report"}

    def test_restart_preserves_task_progress_and_checkpoint(self):
        first = self.new("--constraint", "read only", "--budgets", '{"max_tokens":4400}',
                         "--plan", "two steps", "--item", "done", "--item", "next",
                         "--thread-id", "old")
        self.call("decision", *self.flags, "--scope", "item:1", "--verdict", "accept",
                  "--reason", "checked")
        self.file.write_text("in progress")
        with life.guard(self.registry, *self.identity) as (db, run):
            db.execute("UPDATE work_items SET status='accepted',accepted_at=1,attempt=2 WHERE position=1")
            db.execute("""INSERT INTO verifications(id,task_id,run_id,status,head,fingerprint)
                          VALUES('old',?,?,'passed','previous','stale')""", (self.task, run))
        self.call("checkpoint", *self.flags, "--pre-compaction", "--note", "ready",
                  "--next-action", "test")
        self.call("handoff", *self.flags, "--target", "two", "--reason", "switch")
        self.restart()
        with self.assertRaisesRegex(ValueError, "recipient"):
            recovery.resume(self.registry, self.task, "other", 1)
        second = self.call("resume", self.task, "--owner", "two", "--generation", "1",
                           "--thread-id", "new")
        self.assertNotEqual(second["run_id"], first["run_id"])
        self.assertEqual(second["generation"], 2)
        self.assertEqual(second["plan_path"], first["plan_path"])
        self.assertEqual(Path(second["plan_path"]).read_text(), "two steps")
        bundle = self.call("recovery", self.task)
        self.assertEqual(bundle["goal"], "ship")
        self.assertEqual(bundle["constraints"], ["read only"])
        self.assertEqual(bundle["budgets"], {"max_tokens": 4400})
        self.assertEqual(bundle["checkpoint"]["next_action"], "test")
        self.assertEqual(bundle["decisions"]["entries"][0]["scope"], "item:1")
        self.assertTrue(bundle["checks"]["entries"][0]["stale"])
        self.assertEqual(bundle["accepted"], 1)
        self.assertEqual(bundle["items"]["entries"][0]["title"], "next")
        self.assertEqual(bundle["items"]["entries"][1]["attempt"], 2)
        self.assertEqual(self.registry.db.execute("SELECT count(*) FROM sessions").fetchone()[0], 2)
        with self.assertRaises(ValueError):
            life.heartbeat(self.registry, *self.identity)

    def test_journal_activity_does_not_duplicate_or_supersede_checkpoint(self):
        self.new()
        self.call("checkpoint", *self.flags, "--note", "durable", "--next-action", "verify")
        self.call("heartbeat", *self.flags)
        self.call("decision", *self.flags, "--scope", "plan", "--verdict", "defer", "--reason", "check")
        self.restart()
        self.assertEqual([r[0] for r in self.registry.db.execute("SELECT status FROM checkpoints ORDER BY rowid")],
                         ["new", "checkpoint"])
        self.assertEqual([r[0] for r in self.registry.db.execute("SELECT kind FROM events ORDER BY id")],
                         ["new", "checkpoint", "heartbeat", "decision"])
        self.assertEqual(self.call("recovery", self.task)["checkpoint"]["note"], "durable")

    def test_expiry_is_not_owner_evidence(self):
        run = self.new()["run_id"]
        self.registry.db.execute("UPDATE leases SET expires_at=0")
        self.restart()
        info = self.call("recovery", self.task)
        self.assertTrue(info["interrupted"])
        self.assertEqual(info["next_action"], "confirm_owner_stopped")
        for proof in (None, self.proof("other"), {**self.proof(run), "status": "unknown"},
                      {**self.proof(run), "owner": "other"}):
            with self.assertRaises(ValueError):
                recovery.resume(self.registry, self.task, "one", 1, stopped=proof)
        claimed = self.call("resume", self.task, "--owner", "one", "--generation", "1",
                            "--stopped", json.dumps(self.proof(run)))
        self.assertEqual(claimed["generation"], 2)
        with self.assertRaises(ValueError):
            recovery.resume(self.registry, self.task, "two", 1, stopped=self.proof(run))
        with self.assertRaises(ValueError):
            self.call("pause", *self.flags, "--reason", "stale")

    def test_all_uncertain_attempts_need_independent_evidence(self):
        run = self.new()["run_id"]
        db = self.registry.db
        db.executemany("""INSERT INTO agents(id,task_id,run_id,request_id,status,t3_task_id)
                          VALUES(?,'AL-001',?,?,?,?)""",
                       [(str(i), run, f"req{i}", status, task)
                        for i, (status, task) in enumerate([
                            ("dispatch_pending", None), ("unknown", "host-id"),
                            ("completed", "finished"), ("dispatch_pending", None)])])
        self.call("pause", *self.flags, "--reason", "switch")
        self.restart()
        self.assertEqual(self.call("recovery", self.task)["next_action"], "reconcile_jobs")
        jobs = [{"request_id": "req0", "status": "not_dispatched", "source": "host confirmed"},
                settled("cancelled", request_id="req1", taskId="host-id", source="T3"),
                settled(request_id="req3", taskId="found", source="T3")]
        for proofs in ([], jobs[:2], [jobs[0], jobs[0]], [{**jobs[0], "status": "completed"}],
                       [jobs[0], {**jobs[1], "taskId": "wrong"}, jobs[2]],
                       [jobs[0], {**jobs[1], "status": "running"}, jobs[2]]):
            with self.assertRaises(ValueError):
                recovery.resume(self.registry, self.task, "two", 1, jobs=proofs)
            self.assertEqual(len(self.call("recovery", self.task)["jobs"]["entries"]), 3)
        recovery.resume(self.registry, self.task, "two", 1, jobs=jobs)
        self.assertFalse(self.call("recovery", self.task)["jobs"]["entries"])
        self.assertEqual([row[0] for row in self.registry.db.execute("SELECT status FROM agents ORDER BY id")],
                         ["not_dispatched", "stopped", "completed", "stopped"])

    def test_missing_checkout_or_moved_head_cannot_be_acknowledged(self):
        self.new()
        self.call("pause", *self.flags, "--reason", "break")
        moved = self.home / "moved"
        self.root.rename(moved)
        self.assertEqual(self.call("recovery", self.task)["next_action"], "restore_recorded_workspace")
        with self.assertRaises(ValueError):
            recovery.resume(self.registry, self.task, "two", 1)
        moved.rename(self.root)
        self.git("commit", "--allow-empty", "-qm", "new head")
        with self.assertRaisesRegex(ValueError, "HEAD"):
            recovery.resume(self.registry, self.task, "two", 1)
        self.assertEqual(self.registry.db.execute("SELECT count(*) FROM runs").fetchone()[0], 1)

    def test_resume_rejects_contradictions_and_duplicate_host_identities(self):
        self.new()
        db = self.registry.db
        db.executemany("""INSERT INTO agents(id,task_id,request_id,status,t3_task_id,thread_id,t3_run_id,environment_id)
                          VALUES(?,'AL-001',?,?,?,?,?,?)""",
                       [("a", "req1", "dispatch_pending", None, None, None, None),
                        ("b", "req2", "running", "task", "thread", "run", "env")])
        self.call("pause", *self.flags, "--reason", "switch")
        absent = dict(request_id="req1", status="not_dispatched", source="host")
        receipt = settled(request_id="req2", source="host", taskId="task")
        for field in ("taskId", "childThreadId", "runId", "childRunId", "latestTerminalRunId",
                      "environmentId", "clientRequestId", "thread_id"):
            for proofs in ([{**absent, field: "other"}, receipt], [absent, {**receipt, field: "other"}]):
                with self.subTest(proofs=proofs), self.assertRaises(ValueError):
                    recovery.resume(self.registry, self.task, "two", 1, jobs=proofs)
        found = settled("failed", request_id="req1", source="host", taskId="new",
                        runId="new-run", childThreadId="new-thread")
        for field, duplicate in (("taskId", "task"), ("childThreadId", "thread"), ("runId", "run")):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "duplicate"):
                recovery.resume(self.registry, self.task, "two", 1, jobs=[{**found, field: duplicate}, receipt])
        self.assertEqual(db.execute("SELECT status FROM agents WHERE id='a'").fetchone()[0], "dispatch_pending")
        recovery.resume(self.registry, self.task, "two", 1, jobs=[found, receipt])
        self.assertEqual(tuple(db.execute("SELECT t3_task_id,thread_id,t3_run_id FROM agents WHERE id='a'").fetchone()),
                         ("new", "new-thread", "new-run"))
        view = recovery.bundle(self.registry, self.task)
        self.assertEqual([a["action"] for a in view["pending_results"]["entries"]], ["discard", "adopt_or_discard"])
        self.assertEqual(view["next_action"], "discard")

    def test_resume_requires_settled_native_status_or_explicit_stop(self):
        self.new()
        db = self.registry.db
        db.execute("INSERT INTO agents(id,task_id,request_id,status) VALUES('a','AL-001','req','dispatch_pending')")
        self.call("pause", *self.flags, "--reason", "switch")
        base = dict(request_id="req", source="operator", taskId="native")
        receipt = settled(**base)
        for proof in (dict(base, status="completed"), dict(base, status="cancelled"),
                      dict(receipt, hasPendingChildRuns=True), dict(receipt, workState="working"),
                      dict(receipt, waitTimedOut=True), dict(receipt, hasPendingQuestion=True),
                      dict(receipt, latestTerminalStatus="failed"), dict(receipt, status="stopped"),
                      dict(receipt, childRunId="one", latestTerminalRunId="two"),
                      dict(receipt, runId="one", childRunId="two")):
            with self.subTest(proof=proof), self.assertRaises(ValueError):
                recovery.resume(self.registry, self.task, "two", 1, jobs=[proof])
            self.assertEqual(tuple(db.execute("SELECT status,t3_run_id FROM agents").fetchone()),
                             ("dispatch_pending", None))
        stopped = dict(base, status="stopped", childRunId="bound")
        result = recovery.resume(self.registry, self.task, "two", 1, jobs=[stopped])
        self.assertEqual(result["next_action"], "discard")
        self.assertEqual(db.execute("SELECT t3_run_id FROM agents").fetchone()[0], "bound")

    def test_all_running_checks_need_exact_evidence_in_the_takeover_transaction(self):
        self.new()
        self.call("pause", *self.flags, "--reason", "switch")
        db = self.registry.db
        db.executemany("INSERT INTO verifications(id,task_id,status) VALUES(?,'AL-001','running')",
                       [(str(i),) for i in range(13)])
        db.execute("INSERT INTO agents(id,task_id,request_id,status) VALUES('a','AL-001','req','dispatch_pending')")
        jobs = [dict(request_id="req", status="not_dispatched", source="host")]
        page = recovery.bundle(self.registry, self.task)["running_checks"]
        self.assertTrue(page["more"])
        last = recovery.bundle(self.registry, self.task, job_offset=page["next_offset"])["running_checks"]
        proofs = [dict(verification_id=c["verification_id"], status="stopped", source="operator")
                  for c in page["entries"] + last["entries"]]
        self.assertEqual(len(proofs), 13)
        for bad in ([], proofs[:-1], proofs + [proofs[0]], proofs + [dict(proofs[0], verification_id="extra")],
                    [dict(proofs[0], status="unknown"), *proofs[1:]], [dict(proofs[0], source=" "), *proofs[1:]]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                recovery.resume(self.registry, self.task, "two", 1, jobs=jobs, checks=bad)
            self.assertEqual(db.execute("SELECT count(*) FROM verifications WHERE status='running'").fetchone()[0], 13)
            self.assertEqual(db.execute("SELECT status FROM agents").fetchone()[0], "dispatch_pending")
            self.assertEqual(life.state(db, self.task)["generation"], 1)
        recovery.resume(self.registry, self.task, "two", 1, jobs=jobs, checks=proofs)
        self.assertEqual(db.execute("SELECT count(*) FROM verifications WHERE status='interrupted'").fetchone()[0], 13)
        self.assertEqual(json.loads(db.execute("SELECT details FROM events WHERE kind='resume'").fetchone()[0])["checks"],
                         proofs)

    def test_findings_and_pending_attempts_prioritize_unresolved_and_are_bounded(self):
        self.new()
        db = self.registry.db
        db.executemany("INSERT INTO agents(id,task_id,request_id,status) VALUES(?,'AL-001',?,'failed')",
                       [(str(i), f"request-{i}") for i in range(15)])
        db.execute("""UPDATE agents SET details='{"disposition":{"reason":"done"}}' WHERE id='0'""")
        db.execute("""INSERT INTO findings(id,task_id,status,summary,path,line,agent_id,severity)
                      VALUES('open-id','AL-001','open','fix crash','source',1,'1','major')""")
        db.executemany("INSERT INTO findings(id,task_id,status,summary) VALUES(?,'AL-001','fixed',?)",
                       [(str(i), "password=hidden") for i in range(13)])
        view = recovery.bundle(self.registry, self.task)
        self.assertTrue(view["pending_results"]["more"])
        self.assertEqual(view["pending_results"]["entries"][0]["request_id"], "request-1")
        self.assertTrue(view["findings"]["more"])
        self.assertEqual(view["findings"]["entries"][0],
                         dict(id="open-id", status="open", severity="major", summary="fix crash",
                              path="source", line=1, agent_id="1"))
        self.assertNotIn("hidden", json.dumps(view))

    def test_tampered_external_plan_blocks_resume_before_new_run(self):
        result = self.new("--plan", "original", "--item", "work")
        self.call("pause", *self.flags, "--reason", "stop")
        Path(result["plan_path"]).write_text("tampered")
        self.restart()
        self.assertEqual(self.call("recovery", self.task)["next_action"], "restore_recorded_plan")
        with self.assertRaisesRegex(ValueError, "corrupt artifact"):
            recovery.resume(self.registry, self.task, "two", 1)
        self.assertEqual(self.registry.db.execute("SELECT count(*) FROM runs").fetchone()[0], 1)

    def test_heartbeat_does_not_acknowledge_partial_changes(self):
        run = self.new()["run_id"]
        self.file.write_text("partial")
        self.call("heartbeat", *self.flags)
        info = self.call("recovery", self.task)
        self.assertEqual(info["next_action"], "reconcile_changes")
        changes = {"fingerprint": info["fingerprint"], "source": "inspected diff"}
        self.file.write_text("changed again")
        for evidence in (None, changes):
            with self.assertRaisesRegex(ValueError, "partial changes"):
                recovery.resume(self.registry, self.task, "two", 1, stopped=self.proof(run),
                                changes=evidence)
        changes["fingerprint"] = self.call("recovery", self.task)["fingerprint"]
        recovery.resume(self.registry, self.task, "two", 1, stopped=self.proof(run), changes=changes)
        self.assertEqual(self.file.read_text(), "changed again")
        self.assertEqual(self.call("recovery", self.task)["next_action"], "continue")

    def test_recovery_is_bounded_and_redacted(self):
        self.new("--constraint", "password=hidden", "--plan", "large",
                 *[part for i in range(80) for part in ("--item", "x " * 2500 + str(i))])
        bundle = self.call("recovery", self.task)
        self.assertTrue(bundle["items"]["more"])
        self.assertLess(len(json.dumps(bundle)), 32000)
        self.assertNotIn("hidden", json.dumps(bundle))
        self.assertEqual(self.registry.db.execute("SELECT count(*) FROM work_items").fetchone()[0], 80)

    def test_job_pages_never_hide_unresolved_attempts_from_takeover(self):
        self.new()
        self.call("pause", *self.flags, "--reason", "stop")
        self.registry.db.executemany("""INSERT INTO agents(id,task_id,request_id,status)
                                        VALUES(?,'AL-001',?,'dispatch_pending')""",
                                     [(str(i), f"req{i}") for i in range(15)])
        first = self.call("recovery", self.task)["jobs"]
        second = self.call("recovery", self.task, "--job-offset", first["next_offset"])["jobs"]
        self.assertEqual(len(first["entries"]) + len(second["entries"]), 15)
        self.assertFalse(second["more"])
        evidence = [{"request_id": job["request_id"], "source": "T3", "status": "not_dispatched"}
                    for job in first["entries"]]
        with self.assertRaisesRegex(ValueError, "unresolved"):
            recovery.resume(self.registry, self.task, "two", 1, jobs=evidence)
        self.assertEqual(self.call("recovery", self.task, "--job-offset", 100)["next_action"],
                         "reconcile_jobs")

    def test_takeover_refuses_changed_budget_even_with_no_jobs(self):
        self.new("--budgets", '{"max_input_tokens":4}')
        self.call("pause", *self.flags, "--reason", "switch")
        self.registry.db.execute("UPDATE tasks SET details=json_remove(details,'$.budgets.max_input_tokens')")
        with self.assertRaisesRegex(ValueError, "digest"):
            recovery.resume(self.registry, self.task, "two", 1)
        self.assertEqual(life.state(self.registry.db, self.task)["generation"], 1)
