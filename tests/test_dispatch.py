"""Dispatch fixtures use synthetic native replies and temporary workspaces."""
import json
from unittest.mock import patch

from pipeline import cli, dispatch, guidance, lifecycle as life, recovery, verification, workflow, workspace
from pipeline.registry import active_slots, attempt_state, change_blockers
from tests.legacy_execution import start_legacy
from tests.test_lifecycle import Fixture
from tests.test_t3 import capabilities, settled, task


class PipelineFixture(Fixture):
    def setUp(self):
        super().setUp()
        self.db = self.registry.db
        self.rules = self.root / ".llm/verify.json"
        self.rules.parent.mkdir()
        self.configure("git diff --check")
        self.git("add", ".llm")
        self.git("commit", "-qm", "rules")

    def configure(self, command):
        self.rules.write_text(json.dumps({"steps": [{"name": "test", "cmd": command}]}))

    def run_task(self, mode="quick", **kwargs):
        return life.new(self.registry, self.root, "patch", "one", mode=mode, **kwargs)

    def invoke(self, fn, *args, **kwargs):
        if fn is dispatch.reserve:
            kwargs.setdefault("host_workspace", self.root)
        return fn(self.registry, *self.identity, *args, **kwargs)

    def begin(self, step):
        return self.invoke(workflow.start, step)

    def end(self, step):
        return self.invoke(workflow.finish, step, note="reviewed")

    def decision(self, scope, verdict="approved"):
        self.invoke(life.decide, scope=scope, verdict=verdict, reason="explicitly confirmed")

    def reserve(self, role="implementer", item=None, files=None):
        if role == "implementer" and item is None:
            item = dispatch.ready(self.registry, self.task)[0]["item_id"]
            if files is None:
                files = ["source"]
        return self.invoke(dispatch.reserve, role=role, capabilities=capabilities(),
                           item_id=item, files=files or [])

    def packet_receipt(self, job):
        request = job["request_id"]
        target = job["launch"]["target"]
        reply = json.loads(job["launch"]["task"])["reply"]
        host = settled(taskId=request + ".host", clientRequestId=request, childThreadId=request + ".child",
                       childRunId=request + ".run", changedFiles=[])
        return dict(host=host, observed=dict(target, executedModel=target["model"]),
                    summary=json.dumps(dict(reply, summary="Reviewed the supplied sections.")))

    def report(self, job, status="completed", host=None, **extra):
        request = job["request_id"]
        if status == "completed" and "review_packet_v1" in job and "summary" not in extra:
            params = dict(structured=True, **self.packet_receipt(job))
            if host is not None:
                params["host"] = {**settled(), **host}
            return self.invoke(dispatch.record, request_id=request, status=status, **{**params, **extra})
        native = "completed" if status == "partial" else status
        receipt = {"status": "running"} if status == "running" else settled(native)
        receipt.update(host if host is not None else {"taskId": request + ".host"})
        params = dict(request_id=request, host=receipt,
                      status=status, observed=job["launch"]["target"], summary="inspected")
        return self.invoke(dispatch.record, **{**params, **extra})

    def writer_ids(self, job):
        request = job["request_id"]
        return dict(clientRequestId=request, taskId=request + ".host",
                    childThreadId=request + ".thread", childRunId=request + ".run")

    def launch_group(self, *, attributed=False):
        catalog = capabilities()
        if attributed:
            catalog["canAttributeChangedFiles"] = True
        options = dict(capabilities=catalog, host_workspace=self.root)
        preview = dispatch.preview_group(self.registry, self.task, **options)
        group = self.invoke(dispatch.reserve_group, preview=preview, **options)
        self.invoke(dispatch.submit_group, group_id=group["group_id"], submit=self.writer_ids)
        return group["requests"]

    def finish_writer(self, job, status="completed", *, adopt=False, **fields):
        target = job["launch"]["target"]
        return self.report(job, status, dict(self.writer_ids(job), **fields), adopt=adopt,
                           settle=True, observed=dict(target, executedModel=target["model"]))

    def discard(self, job):
        return self.invoke(dispatch.discard, request_id=job["request_id"], reason="reviewed partial output")

    def resume(self, jobs=()):
        self.invoke(life.pause, reason="switch owner")
        self.identity = (self.task, "two", self.identity[2]+1)
        return recovery.resume(self.registry, self.task, "two", self.identity[2]-1, jobs=jobs)


class DispatchTests(PipelineFixture):
    def test_native_fallback_proof_is_distinct_from_rejected_work(self):
        routes = dict(approved=True, source="approval",
                      roles={"implementer": dict(primary="astra", fallback="flash")})
        job = self.quick(routes=routes)
        target = job["launch"]["target"]
        host = settled("failed", taskId="native", clientRequestId=job["request_id"], childThreadId="thread",
                       childRunId="run", changedFiles=[], failureKind="provider", latestTerminalStatus="failed")
        event = self.report(job, "failed", host, settle=True, observed=dict(target, executedModel=target["model"]))
        self.assertIn("provider_failure_v1", event)
        self.assertNotIn("rejection_v1", event)
        self.assertFalse(active_slots(self.db, self.task))
        self.assertFalse(attempt_state(self.db.execute("SELECT * FROM agents").fetchone()).creditable)

    def test_native_partial_has_a_rejection_and_cannot_enable_fallback(self):
        routes = dict(approved=True, source="approval",
                      roles={"implementer": dict(primary="astra", fallback="flash")})
        job = self.quick(routes=routes)
        target = job["launch"]["target"]
        host = settled(taskId="native", clientRequestId=job["request_id"],
                       childThreadId="thread", childRunId="run", changedFiles=[],
                       startedAt="2026-12-01T00:00:00Z", completedAt="2026-12-01T00:00:09Z")
        event = self.report(job, "partial", host, settle=True, observed=dict(target, executedModel=target["model"]),
                            metrics={"inputTokens": 7})
        self.assertEqual(event["host_status"], "completed")
        self.assertEqual(event["rejection_v1"], ["partial"])
        self.assertEqual(tuple(self.db.execute("SELECT input_tokens,output_tokens,duration_s FROM usage").fetchone()),
                         (7, None, 9))
        self.assertNotIn("provider_failure_v1", event)
        self.assertFalse(active_slots(self.db, self.task))
        self.discard(job)
        with self.assertRaisesRegex(ValueError, "provider failure"):
            self.invoke(dispatch.reserve, role="implementer", capabilities=capabilities(), files=["source"],
                        item_id=job["item_id"], fallback_for=job["request_id"])

    def test_cancel_intent_then_late_success_and_replay(self):
        job = self.quick()
        ids = dict(taskId="native", clientRequestId=job["request_id"], childThreadId="thread", childRunId="run")
        self.report(job, "running", ids)
        intent = dict(taskId="native", status="cancel_requested")
        request = dict(request_id=job["request_id"])
        self.assertEqual(self.invoke(dispatch.record, host=intent, **request),
                         self.invoke(dispatch.record, host=intent, **request))
        self.assertEqual(self.db.execute("SELECT count(*) FROM events WHERE kind='cancel_requested'").fetchone()[0], 1)
        for host in (settled("cancelled", taskId="native"), dict(settled("cancelled", **ids), hasPendingChildRuns=True),
                     dict(settled(**ids), childRunId="another"), dict(intent, taskId="another")):
            with self.subTest(host=host), self.assertRaises(ValueError):
                self.invoke(dispatch.record, host=host, **request)
        self.assertEqual(len(active_slots(self.db, self.task)), 1)
        self.assertFalse(self.db.execute("SELECT 1 FROM usage").fetchone())
        route = job["launch"]["target"]
        result = dict(request, host=settled(**ids), summary="done", observed=dict(route, executedModel=route["model"]))
        event = self.invoke(dispatch.record, **result)
        self.assertEqual(event["status"], "completed")
        self.assertEqual(self.invoke(dispatch.record, **result), event)
        self.assertFalse(active_slots(self.db, self.task))
        self.assertIsNone(self.db.execute("SELECT accepted_at FROM work_items").fetchone()[0])
        with self.assertRaises(ValueError):
            self.invoke(dispatch.record, host=intent, **request)

    def test_cancelled_writer_keeps_partial_changes_blocked(self):
        job = self.quick()
        self.file.write_text("partial")
        host = settled("cancelled", taskId="native", clientRequestId=job["request_id"],
                       childThreadId="thread", childRunId="run", changedFiles=["source"])
        event = self.invoke(dispatch.record, host=host, request_id=job["request_id"], metrics={"outputTokens": 2})
        self.assertEqual(event["host_status"], "cancelled")
        self.assertFalse(active_slots(self.db, self.task))
        writer, = change_blockers(self.db, self.task)
        self.assertFalse(attempt_state(writer).creditable)
        self.assertEqual(json.loads(writer["details"])["changed_files"][0][0], "source")
        self.assertEqual(tuple(self.db.execute("SELECT input_tokens,output_tokens,duration_s FROM usage").fetchone()),
                         (None, 2, None))
        with self.assertRaises(ValueError):
            dispatch.require_idle(self.db, self.task)
        self.assertEqual(self.file.read_text(), "partial")

    def test_three_interrupted_reviews_have_no_live_slots_or_credit(self):
        self.run_task("review-only", budgets={"max_parallel": 3})
        self.file.write_text("patch")
        self.assertTrue(self.invoke(verification.verify)["green"])
        self.begin("5")
        self.invoke(verification.review_index)
        jobs = [self.reserve(role) for role in dispatch.REVIEW["5"][:3]]
        for index, job in enumerate(jobs):
            host = settled("interrupted", taskId=f"t{index}", childThreadId=f"c{index}",
                           childRunId=f"r{index}", clientRequestId=job["request_id"])
            result = self.invoke(dispatch.record, host=host, request_id=job["request_id"],
                                 observed=dict(job["launch"]["target"], executedModel="foreign"))
            self.assertEqual(result["host_status"], "interrupted")
            self.assertEqual(len(active_slots(self.db, self.task)), 2-index)
            self.assertNotIn("reviewer_v1", result)
        dispatch.require_idle(self.db, self.task)
        self.assertFalse(any(attempt_state(job).creditable for job in self.db.execute("SELECT * FROM agents")))
        self.assertEqual(self.db.execute("SELECT count(*) FROM usage").fetchone()[0], 3)
        with self.assertRaises(ValueError):
            self.end("5")

    def quick(self, **kwargs):
        self.run_task(**kwargs)
        self.begin("4")
        return self.reserve()

    def test_generated_quick_scan_counts_at_the_same_boundaries(self):
        for number in range(498):
            (self.root / f"file-{number}").write_text(str(number))
        self.git("add", ".")
        self.git("commit", "-qm", "500 files")
        self.run_task()
        self.begin("4")
        counts = []
        def measure(fn, *args, **kwargs):
            with (patch.object(workspace, "_git", wraps=workspace._git) as git,
                  patch.object(workspace, "_content", wraps=workspace._content) as reads):
                result = fn(*args, **kwargs)
                counts.append((git.call_count, reads.call_count))
                return result

        job = measure(self.reserve)
        self.file.write_text("fresh")
        self.assertEqual(measure(self.report, job)["status"], "completed")
        self.assertTrue(measure(self.invoke, verification.verify)["green"])
        measure(self.invoke, verification.accept, item_id=job["item_id"], reason="inspected")
        # Original checkout: (7,1000), (7,1000), (15,1500), (12,1500).
        # Verify still needs distinct before, start-guard and post-command scans.
        self.assertEqual(counts, [(3, 500), (5, 500), (11, 1500), (8, 1000)])

    def test_pending_survives_interruption_before_host_id(self):
        job = self.quick()
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(job["request_id"], job["launch"]["clientRequestId"])
        self.assertEqual(job["launch"]["runtimeMode"], "auto")
        self.assertEqual(recovery.unresolved(self.db, self.task).fetchone()["status"], "dispatch_pending")
        with self.assertRaises(ValueError):
            self.reserve()
        with self.assertRaises(ValueError):
            self.report(job, "timeout")
        with self.assertRaises(ValueError):
            self.discard(job)
        self.resume([dict(request_id=job["request_id"], status="not_dispatched", source="host")])
        with self.assertRaises(ValueError):
            self.reserve()
        self.discard(job)
        next_job = self.reserve()
        self.assertNotEqual(job["request_id"], next_job["request_id"])
        self.assertEqual(next_job["attempt"], 2)
        self.assertEqual(next_job["launch"]["runtimeMode"], "auto")
        self.assertEqual(next_job["launch"]["interactionMode"], "default")
        self.assertEqual(next_job["files"], ["source"])

    def test_cli_dispatch_requires_auto_before_reservation(self):
        self.run_task("full")
        self.begin("0")
        parser = cli.parser()
        catalog = capabilities()
        args = ["--home", str(self.product), "dispatch", *self.flags, "--host-workspace", str(self.root),
                "--role", "research", "--capabilities"]
        for flag in ("--no-auto", "--full-access"):
            with self.assertRaises(ValueError):
                parser.parse_args([*args, json.dumps(catalog), flag])
        catalog["providers"][1]["runtimeModes"] = []
        with self.assertRaisesRegex(ValueError, "auto runtime"):
            cli.execute(parser.parse_args([*args, json.dumps(catalog)]))
        self.assertFalse(self.db.execute("SELECT 1 FROM agents").fetchone())
        catalog["providers"][1]["runtimeModes"] = ["auto"]
        job = cli.execute(parser.parse_args([*args, json.dumps(catalog)]))
        self.assertEqual(job["attempt"], 1)
        self.assertEqual(job["launch"]["runtimeMode"], "auto")
        self.assertEqual(job["launch"]["interactionMode"], "plan")
        self.assertEqual(job["access"], "read-only")
        self.assertEqual(job["files"], [])

    def test_conflicting_or_unsettled_receipts_leave_reservation_live(self):
        job = self.quick()
        host = dict(taskId="native", status="completed", workState="result_available",
                    hasPendingChildRuns=False, hasPendingQuestion=False, pendingApproval=None,
                    waitTimedOut=False, latestTerminalStatus="completed")
        for conflict in (dict(status="running"), dict(status="failed"), dict(status="interrupted"),
                         dict(latestTerminalStatus="cancelled"), dict(workState="working"),
                         dict(workState="waiting_for_children"), dict(hasPendingChildRuns=True),
                         dict(pendingApproval={"requestId": "ask"}), dict(hasPendingQuestion=True),
                         dict(hasPendingApproval=True), dict(pendingQuestion={"requestId": "ask"}),
                         dict(waitTimedOut=True), dict(timedOut=True)):
            with self.subTest(conflict=conflict), self.assertRaisesRegex(ValueError, "T3 host"):
                self.invoke(dispatch.record, request_id=job["request_id"], status="completed",
                            host={**host, **conflict}, observed=job["launch"]["target"], summary="checked")
            self.assertEqual(tuple(self.db.execute("SELECT status,t3_task_id FROM agents").fetchone()),
                             ("dispatch_pending", None))
        self.report(job, "running", dict(taskId="native", status="waiting", hasPendingQuestion=True))
        for status in ("failed", "partial", "cancelled"):
            with self.subTest(status=status), self.assertRaises(ValueError):
                self.report(job, status, dict(taskId="native", status="running"))
            with self.assertRaises(ValueError):
                self.report(job, status, dict(taskId="native", waitTimedOut=True))
        with self.assertRaises(ValueError):
            self.discard(job)
        self.assertEqual(recovery.unresolved(self.db, self.task).fetchone()["status"], "running")
        self.assertFalse(self.db.execute("SELECT 1 FROM usage").fetchone())
        self.assertEqual(self.report(job, host=host)["status"], "completed")

    def test_legacy_host_route_conflict_cannot_record_or_replay(self):
        job = self.quick()
        target = job["launch"]["target"]
        host = dict(taskId="native")
        for replay in (False, True):
            for conflict in (dict(executedModel="foreign"), dict(target, model="other"),
                             dict(observed=dict(target, executedModel="foreign"))):
                with self.subTest(replay=replay, conflict=conflict), self.assertRaisesRegex(ValueError, "routes"):
                    self.report(job, host={**host, **conflict})
            result = self.report(job, host=host)
            self.assertEqual(result["status"], "completed")
        self.assertEqual(self.db.execute("SELECT count(*) FROM events WHERE kind='agent_result'").fetchone()[0], 1)

    def test_resume_and_adoption_check_original_writer_mode_even_on_saved_proof(self):
        job = self.quick()
        proof = settled(taskId="native", request_id=job["request_id"], source="T3", interactionMode="plan")
        with self.assertRaisesRegex(ValueError, "access mismatch"):
            self.report(job, host=dict(taskId="native", interactionMode="plan"))
        self.invoke(life.pause, reason="switch")
        with self.assertRaisesRegex(ValueError, "access mismatch"):
            recovery.resume(self.registry, self.task, "two", 1, jobs=[proof])
        self.assertEqual(self.db.execute("SELECT status FROM agents").fetchone()[0], "dispatch_pending")
        original = life._record

        def legacy(registry, db, row, kind, details, current=None):
            if kind == "resume":
                details = dict(details, jobs=[proof])
            original(registry, db, row, kind, details, current)

        with patch.object(life, "_record", legacy):
            recovery.resume(self.registry, self.task, "two", 1, jobs=[dict(proof, interactionMode="default")])
        self.identity = self.task, "two", 2
        self.assertFalse(dispatch._adoptable(self.registry, self.task, job["request_id"], None))
        with self.assertRaisesRegex(ValueError, "missing completed host"):
            self.report(job, host=dict(taskId="native"), adopt=True)

    def test_read_only_changed_files_cannot_record_resume_or_adopt(self):
        self.run_task("full")
        self.begin("-1")
        job = self.reserve("bootstrap")
        for adopt in (False, True):
            if adopt:
                proof = settled(taskId="native", request_id=job["request_id"], source="host")
                self.invoke(life.pause, reason="switch")
                with self.assertRaisesRegex(ValueError, "read-only"):
                    recovery.resume(self.registry, self.task, "two", 1, jobs=[dict(proof, changedFiles=["source"])])
                recovery.resume(self.registry, self.task, "two", 1, jobs=[dict(proof, changedFiles=[])])
                self.identity = self.task, "two", 2
            for files in (["source"], None, {}, ""):
                with self.subTest(adopt=adopt, files=files), self.assertRaisesRegex(ValueError, "read-only"):
                    self.report(job, host=dict(taskId="native", changedFiles=files), adopt=adopt)
        self.assertEqual(self.db.execute("SELECT status FROM agents").fetchone()[0], "stopped")

    def test_versioned_research_cannot_be_adopted_after_takeover(self):
        self.run_task("full", review_policy="standard")
        self.begin("0")
        job = self.reserve("research")
        proof = settled(taskId="native", request_id=job["request_id"], source="host")
        self.assertEqual(self.resume([proof])["next_action"], "discard")
        self.assertEqual(guidance.next_action(self.registry, self.task)["next_action"], "discard")
        with self.assertRaisesRegex(ValueError, "missing completed host"):
            self.report(job, host=dict(taskId="native"), adopt=True)
        self.assertEqual(self.db.execute("SELECT status FROM agents").fetchone()[0], "stopped")
        self.discard(job)
        self.assertEqual(self.report(self.reserve("research"))["status"], "completed")

    def test_legacy_research_with_unchanged_inputs_remains_adoptable(self):
        record = life._record

        def legacy(registry, db, row, kind, details, current=None):
            if kind == "new":
                details.pop("review_policy")
                details["routing_v1"].pop("review_packet_v1")
            record(registry, db, row, kind, details, current)

        with patch.object(life, "_record", legacy):
            self.run_task("full")
        self.begin("0")
        job = self.reserve("research")
        proof = settled(taskId="native", request_id=job["request_id"], source="host")
        self.assertEqual(self.resume([proof])["next_action"], "adopt_or_discard")
        self.assertEqual(self.report(job, host=dict(taskId="native"), adopt=True)["status"], "completed")

    def test_incomplete_receipts_cannot_record_or_adopt(self):
        job = self.quick()
        host = settled(taskId="native", latestTerminalStatus="completed")
        for adopt in (False, True):
            if adopt:
                self.resume([dict(host, request_id=job["request_id"], source="host")])
            incomplete = [{"taskId": "native"}, dict(host, hasPendingApproval=True)]
            for key in ("status", "workState", "hasPendingChildRuns"):
                incomplete.append({k: v for k, v in host.items() if k != key})
            for receipt in incomplete:
                with self.subTest(adopt=adopt, receipt=receipt), self.assertRaisesRegex(ValueError, "T3 host"):
                    self.invoke(dispatch.record, request_id=job["request_id"], status="completed",
                                host=receipt, adopt=adopt, observed=job["launch"]["target"], summary="inspected")
            self.assertEqual(self.db.execute("SELECT status FROM agents").fetchone()[0],
                             "stopped" if adopt else "dispatch_pending")
            self.assertFalse(self.db.execute("SELECT 1 FROM usage").fetchone())
        with self.assertRaisesRegex(ValueError, "access mismatch"):
            self.report(job, host=dict(host, interactionMode="plan"), adopt=True)
        self.assertEqual(self.report(job, host=host, adopt=True)["status"], "completed")

    def test_native_run_ids_bind_and_cannot_change_on_adoption(self):
        job = self.quick()
        host = dict(taskId="native", childRunId="run", latestTerminalRunId=None)
        self.report(job, "running", host)
        self.assertEqual(recovery.unresolved(self.db, self.task).fetchone()["t3_run_id"], "run")
        for conflicting in (dict(runId="wrong"), dict(childRunId="wrong"),
                            dict(latestTerminalRunId="wrong"), dict(childRunId="run", runId="other"),
                            dict(childRunId="run", latestTerminalRunId="other")):
            with self.subTest(conflicting=conflicting), self.assertRaisesRegex(ValueError, "identity"):
                self.report(job, host=dict(taskId="native", **conflicting))
        self.resume([settled(request_id=job["request_id"], taskId="native", source="T3",
                             latestTerminalRunId="run")])
        with self.assertRaisesRegex(ValueError, "identity"):
            self.report(job, host=dict(taskId="native", childRunId="different"), adopt=True)
        self.report(job, host=dict(taskId="native", runId="run", latestTerminalRunId="run"), adopt=True)
        self.assertEqual(self.db.execute("SELECT t3_run_id FROM agents").fetchone()[0], "run")

    def test_multirun_ordinal_latest_terminal_run_id_settles_and_rejects_foreign(self):
        job = self.quick()
        prefix = "run:thread:thread%3Adelegated-task%3Aabc:ordinal:"
        self.report(job, "running", dict(taskId="native", childThreadId="thread", childRunId=prefix + "1"))
        # Different thread prefix or regressed ordinal must still be rejected.
        for bad in (
            dict(childRunId=prefix + "1", latestTerminalRunId="run:thread:other:ordinal:2"),
            dict(childRunId=prefix + "2", latestTerminalRunId=prefix + "1"),
            dict(childRunId=prefix + "1", runId=prefix + "2", latestTerminalRunId=prefix + "2"),
        ):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "identity"):
                self.report(job, host=dict(taskId="native", childThreadId="thread", **bad))
        # Advancing :ordinal:N on the exact same child thread settles cleanly and preserves t3_run_id.
        event = self.report(job, host=dict(
            taskId="native", childThreadId="thread",
            childRunId=prefix + "1", latestTerminalRunId=prefix + "2",
        ))
        self.assertEqual(event["status"], "completed")
        self.assertEqual(self.db.execute("SELECT t3_run_id FROM agents").fetchone()[0], prefix + "1")

    def test_partial_delivery_and_interrupted_host_require_disposition(self):
        job = self.quick()
        for status, native in (("partial", "completed"), ("failed", "interrupted")):
            with self.subTest(status=status):
                receipt = dict(taskId=job["request_id"], status=native, workState="result_available")
                self.assertEqual(self.report(job, status, receipt)["status"], status)
                with self.assertRaises(ValueError):
                    self.reserve()
                self.discard(job)
                job = self.reserve()

    def test_dispatch_requires_actual_host_root_for_read_only_role(self):
        self.run_task("full")
        self.begin("-1")
        args = dict(role="bootstrap", capabilities=capabilities())
        with self.assertRaisesRegex(ValueError, "host workspace"):
            dispatch.reserve(self.registry, *self.identity, **args)
        for path in (None, ".", self.root / ".llm", self.home / "missing", self.linked()):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "host workspace"):
                self.invoke(dispatch.reserve, **args, host_workspace=path)
        self.assertFalse(self.db.execute("SELECT 1 FROM agents").fetchone())
        alias = self.home / "checkout"
        alias.symlink_to(self.root, target_is_directory=True)
        self.assertEqual(self.invoke(dispatch.reserve, **args, host_workspace=alias)["access"], "read-only")

    def test_interruption_after_id_explicit_adoption(self):
        job = self.quick()
        host = dict(taskId="native", childThreadId="child", environmentId="env", runId="host-run")
        self.report(job, "running", host)
        for key in host:
            with self.assertRaisesRegex(ValueError, "identity"):
                self.report(job, host={**host, key: "wrong"})
        self.resume([settled(request_id=job["request_id"], taskId="native", source="host")])
        with self.assertRaises(ValueError):
            self.report(job, host=host)
        with self.assertRaises(ValueError):
            self.reserve()
        self.report(job, host=host, adopt=True)
        self.assertEqual(self.db.execute("SELECT status FROM work_items").fetchone()[0], "completed")
        self.assertEqual(self.db.execute("SELECT generation FROM agents").fetchone()[0], 1)
        with self.assertRaises(ValueError):
            self.reserve()

    def test_stopped_is_not_completed(self):
        job = self.quick()
        self.resume([settled("failed", request_id=job["request_id"], taskId="native", source="host")])
        with self.assertRaises(ValueError):
            self.report(job, host={"taskId": "native"}, adopt=True)
        self.discard(job)

    def test_null_optional_host_ids_only_before_binding(self):
        job = self.quick()
        host = dict(taskId="native", childThreadId=None, runId=None, environmentId=None)
        self.report(job, "running", host)
        bound = dict(taskId="native", childThreadId="thread", runId="run", environmentId="env")
        self.report(job, "running", bound)
        for field in bound:
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.report(job, host={**bound, field: None})
        with self.assertRaisesRegex(ValueError, "taskId"):
            self.report(job, host={})
        self.assertEqual(self.report(job, host={"taskId": "native"})["status"], "completed")
        self.assertEqual(tuple(self.db.execute(
            "SELECT thread_id,t3_run_id,environment_id FROM agents").fetchone()), ("thread", "run", "env"))

    def test_completed_accepts_unbound_null_host_ids(self):
        job = self.quick()
        host = dict(taskId="native", childThreadId=None, runId=None, environmentId=None)
        self.assertEqual(self.report(job, host=host)["status"], "completed")

    def test_completion_requires_observed_route_even_after_running(self):
        job = self.quick()
        self.report(job, "running")
        result = self.report(job, observed=None)
        self.assertEqual(result["status"], "failed")
        self.assertIn("route mismatch", result["problems"])

    def test_adoption_requires_observed_route(self):
        job = self.quick()
        self.resume([settled(request_id=job["request_id"], taskId="native", source="host")])
        result = self.report(job, host={"taskId": "native"}, adopt=True, observed=None)
        self.assertEqual(result["status"], "failed")
        self.assertIn("route mismatch", result["problems"])

    def test_mismatch_partial_and_retry_cap(self):
        job = self.quick(budgets={"max_retries": 1})
        result = self.report(job, observed=dict(job["launch"]["target"], executedModel="other"))
        self.assertIn("route mismatch", result["problems"])
        with self.assertRaises(ValueError):
            self.reserve()
        self.discard(job)
        retry = self.reserve()
        self.report(retry, "partial")
        self.assertFalse(recovery.unresolved(self.db, self.task).fetchone())
        with self.assertRaises(ValueError):
            self.end("4")
        self.discard(retry)
        with self.assertRaisesRegex(ValueError, "retry budget"):
            self.reserve()

    def test_usage_counts_partial_known_tokens(self):
        job = self.quick(budgets={"max_tokens": 42})
        self.report(job, "failed", metrics={"inputTokens": 42})
        self.assertEqual(tuple(self.db.execute("SELECT input_tokens,output_tokens FROM usage").fetchone()),
                         (42, None))
        self.discard(job)
        with self.assertRaisesRegex(ValueError, "budget"):
            self.reserve()

    def test_elapsed_budget(self):
        self.run_task(budgets={"max_seconds": 0})
        self.begin("4")
        with self.assertRaisesRegex(ValueError, "budget"):
            self.reserve()

    def test_public_budget_names_and_equivalent_aliases(self):
        budgets = dict(max_agents=12, max_parallel_agents=3, max_retries_per_task=2,
                       max_tokens=2000000, max_duration_minutes=90)
        self.assertEqual(self.quick(budgets=budgets)["attempt"], 1)
        row = life.state(self.db, self.task)
        limits = dispatch._limits(self.db, row)
        self.assertEqual(limits, dict(max_agents=12, max_parallel=3, max_retries=2,
                                      max_tokens=2000000, max_seconds=5400))
        row["details"]["budgets"].update(limits)
        self.assertEqual(dispatch._limits(self.db, row), limits)

    def test_public_retry_budget_is_enforced(self):
        job = self.quick(budgets={"max_retries_per_task": 0})
        self.report(job, "failed")
        self.discard(job)
        with self.assertRaisesRegex(ValueError, "retry budget"):
            self.reserve()

    def test_agent_budget(self):
        job = self.quick(budgets={"max_agents": 1})
        self.report(job, "cancelled")
        self.discard(job)
        with self.assertRaisesRegex(ValueError, "budget"):
            self.reserve()

    def test_scope_and_fixer(self):
        job = self.quick()
        (self.root / "other").write_text("extra")
        result = self.report(job)
        self.assertIn("outside scope", result["problems"])
        self.discard(job)
        with self.assertRaises(ValueError):
            self.reserve("fixer", job["item_id"], ["../other"])
        fix = self.reserve("fixer", job["item_id"], ["source"])
        self.file.write_text("fix")
        self.assertEqual(self.report(fix)["status"], "completed")

    def test_discard_reconciles_only_inspected_fixer_delta_and_requires_retry(self):
        job = self.quick()
        self.file.write_text("implemented")
        self.report(job)
        fix = self.reserve("fixer", job["item_id"], ["source"])
        self.file.write_text("partial")
        self.report(fix, "partial")
        self.file.write_text("stale")
        with self.assertRaisesRegex(ValueError, "stale"):
            self.discard(fix)
        self.file.write_text("partial")
        with self.assertRaises(ValueError):
            self.invoke(dispatch.discard, request_id=fix["request_id"], reason=" ")
        inspect = dispatch._tree

        def changed_after_inspection(root):
            tree = inspect(root)
            self.file.write_text("raced")
            return tree

        with patch.object(dispatch, "_tree", changed_after_inspection):
            with self.assertRaisesRegex(ValueError, "fingerprint"):
                self.discard(fix)
        self.file.write_text("partial")
        event = self.discard(fix)
        self.assertEqual(event["reconciled"], [["source", dict(dispatch._tree(self.root))["source"]]])
        self.assertEqual(self.file.read_text(), "partial")
        self.assertEqual(dispatch.ready(self.registry, self.task)[0]["status"], "retry")
        self.assertEqual([tuple(r) for r in self.db.execute(
            "SELECT status,attempt FROM agents ORDER BY rowid")], [("completed", 1), ("failed", 2)])
        self.invoke(verification.verify)
        with self.assertRaisesRegex(ValueError, "completed"):
            self.invoke(verification.accept, item_id=job["item_id"], reason="old result")
        self.resume()
        self.file.write_text("late edit")
        with self.assertRaisesRegex(ValueError, "unattributed"):
            self.reserve("fixer", job["item_id"], ["source"])
        self.file.write_text("partial")
        retry = self.reserve("fixer", job["item_id"], ["source"])
        self.assertEqual(retry["attempt"], 3)
        self.file.write_text("finished")
        self.report(retry)
        self.assertTrue(self.invoke(verification.verify)["green"])
        self.invoke(verification.accept, item_id=job["item_id"], reason="checked retry")

    def test_discard_rejects_out_of_scope_fixer_edits_and_preserves_accepted_peer(self):
        self.writer_items()
        first_job, = self.launch_group()
        self.assertEqual(self.finish_writer(first_job)["status"], "completed")
        self.assertTrue(self.invoke(verification.verify)["green"])
        self.invoke(verification.accept, item_id=first_job["item_id"], reason="checked first")
        second_job, = self.launch_group()
        self.assertEqual(self.finish_writer(second_job)["status"], "completed")
        second = second_job["item_id"]
        fix = self.reserve("fixer", second, ["two"])
        (self.root / "two").write_text("partial")
        self.file.write_text("outside")
        self.assertIn("outside scope", self.finish_writer(fix, "partial")["problems"])
        with self.assertRaisesRegex(ValueError, "out-of-scope"):
            self.discard(fix)
        self.assertEqual(self.file.read_text(), "outside")
        self.assertEqual(len(dispatch.outstanding(self.db, self.task)), 1)
        self.file.write_text("base\n")
        self.discard(fix)
        self.assertEqual([tuple(r) for r in self.db.execute(
            "SELECT status,attempt FROM work_items ORDER BY position")], [("accepted", 1), ("retry", 2)])
        self.assertEqual(self.reserve("fixer", second, ["two"])["attempt"], 3)

    def test_direct_scope_rejects_markdown_path_injection(self):
        self.run_task()
        self.begin("4")
        with self.assertRaisesRegex(ValueError, "unsafe files"):
            self.reserve(files=["source`, `other"])

    def test_parallel_batch_dependencies_host_identity(self):
        start_legacy(self, "from-plan", plan=task(1, "source")+task(2, "two")+task(3, "three", "1, 2"),
                     budgets={"max_parallel": 1})
        self.decision("plan")
        self.begin("4")
        first, second = dispatch.ready(self.registry, self.task)
        with self.assertRaisesRegex(ValueError, "scope outside plan Files block"):
            self.reserve(item=first["item_id"], files=["three"])
        a = self.reserve(item=first["item_id"])
        with self.assertRaisesRegex(ValueError, "parallel"):
            self.reserve(item=second["item_id"])
        self.report(a, host=dict(taskId="a", childThreadId="child"))
        b = self.reserve(item=second["item_id"])
        for host in (dict(taskId="a"), dict(taskId="b", childThreadId="child")):
            with self.assertRaisesRegex(ValueError, "duplicate"):
                self.report(b, host=host)
        self.report(b, host=dict(taskId="b"))
        self.assertEqual(len(dispatch.ready(self.registry, self.task)), 2)

    def writer_items(self, *, legacy=False):
        plan = task(1, "source")+task(2, "two")
        if legacy:
            start_legacy(self, "from-plan", plan=plan)
        else:
            self.run_task("from-plan", plan=plan)
        self.decision("plan")
        self.begin("4")
        return [item["item_id"] for item in dispatch.ready(self.registry, self.task)]

    def parallel_writers(self):
        self.writer_items()
        return self.launch_group(attributed=True)

    def test_sequential_without_host_attribution(self):
        first, second = self.writer_items(legacy=True)
        a = self.reserve(item=first)
        for catalog in (capabilities(), dict(capabilities(), canAttributeChangedFiles=True)):
            with self.assertRaisesRegex(ValueError, "host file attribution"):
                self.invoke(dispatch.reserve, role="implementer", item_id=second, capabilities=catalog)
        self.assertEqual(self.report(a)["status"], "completed")
        b = self.reserve(item=second)
        self.file.write_text("changed a recently completed peer's file")
        self.assertIn("outside scope", self.report(b)["problems"])

    def test_direct_planned_writer_with_discarded_repair_stays_scoped(self):
        first, second = self.writer_items()
        # A direct writer already in flight when the policy began requiring groups.
        previous = life.requirements(self.registry, self.task)
        del previous["execution"]
        with patch.object(life, "requirements", return_value=previous):
            job = self.reserve(item=first)
        self.assertEqual(self.report(job)["status"], "completed")
        fix = self.reserve("fixer", first)
        self.file.write_text("unfinished")
        self.report(fix, "partial")
        self.discard(fix)
        self.assertEqual(guidance.next_action(self.registry, self.task)["brief"]["role"], "fixer")
        with self.assertRaisesRegex(ValueError, "parallel batch"):
            dispatch.preview_group(self.registry, self.task, capabilities=capabilities(), host_workspace=self.root)
        with self.assertRaisesRegex(ValueError, "parallel batch"):
            self.reserve(item=first)
        retry = self.reserve("fixer", first)
        self.file.write_text("finished")
        self.assertEqual(self.report(retry)["status"], "completed")
        self.invoke(verification.verify)
        self.invoke(verification.accept, item_id=first, reason="checked")
        next_job, = self.launch_group()
        self.assertEqual(next_job["item_id"], second)

    def test_serial_writer_chain_rejects_unattributed_edits_and_preserves_accepted_peer(self):
        first, second = self.writer_items(legacy=True)
        a = self.reserve(item=first)
        self.file.write_text("first")
        self.report(a)
        other = self.root / "two"
        other.write_text("unrelated edit")
        self.assertTrue(self.invoke(verification.verify)["green"])
        with self.assertRaisesRegex(ValueError, "unattributed"):
            self.reserve(item=second)
        with self.assertRaisesRegex(ValueError, "unattributed"):
            self.reserve("fixer", first, ["source"])
        self.assertEqual(other.read_text(), "unrelated edit")
        other.unlink()
        b = self.reserve(item=second)
        other.write_text("second")
        self.report(b)
        self.invoke(verification.verify)
        self.invoke(verification.accept, item_id=second, reason="checked")
        self.resume()
        self.assertTrue(self.invoke(verification.verify)["green"])
        other.write_text("late edit")
        self.assertTrue(self.invoke(verification.verify)["green"])
        with self.assertRaisesRegex(ValueError, "unattributed"):
            self.invoke(verification.accept, item_id=first, reason="cannot accept")
        other.write_text("second")
        self.invoke(verification.verify)
        self.invoke(verification.accept, item_id=first, reason="checked")

    def test_reservation_rechecks_exact_snapshot_after_selection(self):
        first, second = self.writer_items(legacy=True)
        self.report(self.reserve(item=first))
        select = dispatch.ready

        def edit_after_selection(*args):
            result = select(*args)
            self.file.write_text("late edit")
            return result

        with patch.object(dispatch, "ready", edit_after_selection), self.assertRaisesRegex(ValueError, "unattributed"):
            self.reserve(item=second)
        self.assertEqual(self.db.execute("SELECT count(*) FROM agents").fetchone()[0], 1)

    def test_parallel_scoped_changes(self):
        a, b = self.parallel_writers()
        self.file.write_text("one")
        (self.root / "two").write_text("second")
        for job, path in ((a, "source"), (b, "two")):
            self.assertEqual(self.finish_writer(job, changedFiles=[path])["status"], "completed")
        self.assertTrue(self.invoke(verification.verify)["green"])
        for job, complete in ((a, False), (b, True)):
            result = self.invoke(verification.accept, item_id=job["item_id"], reason="checked")
            self.assertIs(result["accepted"], complete)

    def test_unrelated_writer_waits_for_entire_parallel_batch_including_scoped_fixes(self):
        # Individual decisions used to survive a later verification of a peer.
        start_legacy(self, "from-plan", plan=task(1, "source")+task(2, "two")+task(3, "three"))
        self.decision("plan")
        self.begin("4")
        a, b, c = [i["item_id"] for i in dispatch.ready(self.registry, self.task)]
        catalog = dict(capabilities(), canAttributeChangedFiles=True)
        jobs = [self.invoke(dispatch.reserve, role="implementer", item_id=i, capabilities=catalog)
                for i in (a, b)]
        for path in ("source", "two"):
            (self.root / path).write_text("new")
        for job, path in zip(jobs, ("source", "two")):
            host = dict(taskId=job["request_id"], changedFiles=[path])
            self.assertEqual(self.report(job, host=host)["status"], "completed")
        with self.assertRaisesRegex(ValueError, "parallel batch"):
            self.reserve(item=c)
        fix = self.reserve("fixer", b, ["two"])
        (self.root / "two").write_text("fixed")
        self.assertEqual(self.report(fix)["status"], "completed")
        self.invoke(verification.verify)
        self.invoke(verification.accept, item_id=a, reason="checked")
        with self.assertRaisesRegex(ValueError, "parallel batch"):
            self.reserve(item=c)
        self.file.write_text("unattributed")
        self.invoke(verification.verify)
        with self.assertRaisesRegex(ValueError, "unattributed"):
            self.invoke(verification.accept, item_id=b, reason="cannot accept")
        self.file.write_text("new")
        self.invoke(verification.verify)
        self.invoke(verification.accept, item_id=b, reason="checked")
        self.assertEqual(self.reserve(item=c)["item_id"], c)

    def test_peer_write_without_host_evidence(self):
        a, _ = self.parallel_writers()
        (self.root / "two").write_text("change by wrong writer")
        target = a["launch"]["target"]
        result = self.report(a, host=self.writer_ids(a), summary="changedFiles: []", settle=True,
                             observed=dict(target, executedModel=target["model"]))
        self.assertEqual(result["status"], "failed")
        self.assertIn("invalid host file attribution", result["problems"])

    def test_host_attributes_write_to_wrong_writer(self):
        a, _ = self.parallel_writers()
        (self.root / "two").write_text("change by wrong writer")
        result = self.finish_writer(a, changedFiles=["two"])
        self.assertEqual(result["status"], "failed")
        self.assertIn("invalid host file attribution", result["problems"])

    def test_unattributed_peer_change_blocks_batch_even_after_discard(self):
        a, b = self.parallel_writers()
        self.file.write_text("one")
        (self.root / "two").write_text("unattributed")
        self.assertEqual(self.finish_writer(a, changedFiles=["source"])["status"], "completed")
        result = self.finish_writer(b, changedFiles=[])
        self.assertEqual(result["status"], "failed")
        self.assertIn("invalid host file attribution", result["problems"])
        self.assertIn(a["agent_id"], self.discard(b)["invalidated"])
        with self.assertRaisesRegex(ValueError, "outstanding"):
            self.invoke(verification.verify)
        self.discard(a)
        self.invoke(verification.verify)
        with self.assertRaisesRegex(ValueError, "completed"):
            self.invoke(verification.accept, item_id=a["item_id"], reason="cannot accept")

    def test_changed_peer_digest_rejected(self):
        a, b = self.parallel_writers()
        self.file.write_text("one")
        self.assertEqual(self.finish_writer(a, changedFiles=["source"])["status"], "completed")
        self.file.write_text("tampered")
        result = self.finish_writer(b, changedFiles=[])
        self.assertIn("changed peer evidence", result["problems"])

    def test_duplicate_file_attribution_rejected(self):
        a, _ = self.parallel_writers()
        self.file.write_text("one")
        result = self.finish_writer(a, changedFiles=["source", "source"])
        self.assertEqual(result["status"], "failed")
        self.assertIn("changed inputs", result["problems"])

    def test_unattributed_change_before_acceptance_despite_green_check(self):
        # Pre-policy verification could pass with edits outside the recorded deltas.
        catalog = dict(capabilities(), canAttributeChangedFiles=True)
        a, b = [self.invoke(dispatch.reserve, role="implementer", item_id=item, capabilities=catalog)
                for item in self.writer_items(legacy=True)]
        self.file.write_text("one")
        (self.root / "two").write_text("second")
        for job, path in ((b, "two"), (a, "source")):
            host = dict(taskId=job["request_id"], changedFiles=[path])
            self.assertEqual(self.report(job, host=host)["status"], "completed")
        self.file.write_text("late edit")
        self.assertTrue(self.invoke(verification.verify)["green"])
        with self.assertRaisesRegex(ValueError, "unattributed"):
            self.invoke(verification.accept, item_id=a["item_id"], reason="cannot accept")

    def test_bootstrap_only_tolerates_missing_mandatory_checks(self):
        self.run_task("full")
        self.begin("-1")
        row = life.state(self.db, self.task)
        self.rules.unlink()
        self.assertIsNone(dispatch.inputs(self.registry, row)["config"])
        error = ValueError("missing mandatory verification checks")
        with patch("pipeline.config.resolve_config", side_effect=error), self.assertRaises(ValueError) as caught:
            dispatch.inputs(self.registry, row)
        self.assertIs(caught.exception, error)

    def test_read_only_inputs(self):
        self.run_task("full")
        self.begin("-1")
        job = self.reserve("bootstrap")
        self.assertEqual(job["launch"]["interactionMode"], "plan")
        self.file.write_text("unexpected")
        self.assertIn("changed inputs", self.report(job)["problems"])
        with self.assertRaises(ValueError):
            self.end("-1")

    def test_route_mismatch_while_running_cannot_be_overwritten(self):
        job = self.quick()
        result = self.report(job, "running", observed=dict(job["launch"]["target"], model="wrong"))
        self.assertIn("route mismatch", result["problems"])
        with self.assertRaises(ValueError):
            self.discard(job)
        self.assertEqual(self.report(job)["status"], "failed")

    def test_no_retry_by_switching_role(self):
        job = self.quick(budgets={"max_retries": 0})
        self.report(job, "partial")
        self.discard(job)
        with self.assertRaisesRegex(ValueError, "retry budget"):
            self.reserve("fixer", job["item_id"], ["source"])

    def test_serial_barrier_keeps_exact_file_scope(self):
        plan = task(1, "source").replace("Depends on:", "Constraints: serial\nDepends on:")
        self.run_task("from-plan", plan=plan+task(2, "two"))
        self.decision("plan")
        self.begin("4")
        item, = dispatch.ready(self.registry, self.task)
        job, = self.launch_group()
        self.assertEqual((job["item_id"], job["files"]), (item["item_id"], ["source"]))

    def test_progress_and_retry_backoff_require_changed_evidence(self):
        job = self.quick(budgets={"max_retries": 4})
        self.assertEqual(self.report(job, "failed", metrics={"toolsWithoutEdits": 30})["progress"],
                         "check_progress")
        self.discard(job)
        again = self.reserve()
        self.assertEqual(self.report(again, "failed", metrics={"tools": 100})["progress"], "reassess")
        self.discard(again)
        options = dict(role="fixer", item_id=job["item_id"], files=["source"], capabilities=capabilities())
        with self.assertRaisesRegex(ValueError, "blocker"):
            self.invoke(dispatch.reserve, **options, retry_reason="just try again")
        self.file.write_text("new evidence")
        with self.assertRaisesRegex(ValueError, "blocker"):
            self.invoke(dispatch.reserve, **options)
        changed = self.invoke(dispatch.reserve, **options, retry_reason="corrected input")
        stopped = self.report(changed, metrics={"repeats": 5})
        self.assertEqual((stopped["progress"], stopped["status"]), ("stop", "failed"))
        self.discard(changed)
        with self.assertRaisesRegex(ValueError, "blocker"):
            self.reserve()

    def test_invalid_cache_cannot_create_or_release_usage(self):
        job = self.quick()
        for metrics in (dict(inputTokens=1, cachedInputTokens=2), dict(cachedInputTokens=1),
                        dict(outputTokens=True), dict(inputTokens=-1)):
            with self.assertRaisesRegex(ValueError, "measurements"):
                self.report(job, metrics=metrics)
        self.assertFalse(self.db.execute("SELECT 1 FROM usage").fetchone())
        self.assertEqual(self.db.execute("SELECT status FROM agents").fetchone()[0], "dispatch_pending")
