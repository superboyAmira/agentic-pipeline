"""Review operations through the local CLI against a live throwaway WAL."""
from contextlib import redirect_stdout, redirect_stderr
from copy import deepcopy
from io import StringIO
import json
from unittest.mock import patch

from pipeline import budgets, cli, dispatch, receipts, review_commands, t3, usage, verification, workflow
from pipeline.privacy import safe_json
from tests.test_reviews import PacketFixture
from tests.test_t3 import capabilities, settled, task


class ReviewCommands(PacketFixture):
    def command(self, name, *args, stdin=None, code=0):
        out, err = StringIO(), StringIO()
        raw = stdin if isinstance(stdin, str) else json.dumps(stdin)
        with redirect_stdout(out), redirect_stderr(err), patch("sys.stdin", StringIO(raw)):
            status = cli.main(["--home", str(self.product), name, self.task, *args])
        self.assertEqual(status, code, err.getvalue() or out.getvalue()[:400])
        return json.loads(err.getvalue() if status == 2 else out.getvalue())

    def launch(self, name="review-batch", *args, generation="1", code=0):
        return self.command(name, "--owner", "one", "--generation", generation, "--host-workspace", str(self.root),
                            "--capabilities", json.dumps(capabilities()), *args, code=code)

    def ingest(self, job, raw, phase="terminal", code=0):
        return self.command("review-ingest", *self.flags[1:], "--request-id", job["request_id"],
                            "--phase", phase, stdin=raw, code=code)

    def observations(self, job, *, invalid=False, setup_counts=None, setup_only=False):
        ids = self.native(job)
        target = job["launch"]["target"]
        observed = dict(target, executedModel=target["model"])
        thread = dict(threadId=ids["childThreadId"], parentThreadId="parent", relationshipToParent="subagent",
                      status="completed", pendingRequestCount=0, settled=True)
        items = []

        def result(identity, arguments, summary):
            run = identity["childRunId"]
            pos = len(items)
            items.extend([dict(runId=run, itemId=run + ".prompt", position=pos, type="user_message",
                               text=arguments.get("message", arguments.get("task")), createdBy="agent",
                               creationSource="mcp", senderThreadId="parent", messageId=run + ".message"),
                          dict(runId=run, itemId=run + ".reply", position=pos+1, type="assistant_message",
                               text=summary)])
            host = settled(**identity, runtimeMode="auto", interactionMode="plan", permissionWaits=[], changedFiles=[])
            receipt = dict(host=host, observed=observed, metrics=dict(tools=0, toolsWithoutEdits=0), summary=summary)
            return dict(receipt=receipt, truncated=False, items=items.copy(),
                        thread=dict(thread, latestRunId=run, itemCount=len(items), runCount=len(items)//2))

        arguments = job["launch"]
        running = dict(receipt=dict(ids, status="running"))
        if init := job.get("review_setup"):
            setup_ids = dict(ids, clientRequestId=init["clientRequestId"], taskId="setup", childRunId="setup-run")
            setup = dict(result(setup_ids, init, "READY"), arguments=init)
            setup["receipt"]["metrics"].update(setup_counts or {})
            if setup_only:
                return setup
            arguments = self.ingest(job, setup, "setup")["send"]
            self.assertEqual(arguments["message"], job["launch"]["task"])
            run = ids["childRunId"]
            running.update(started=dict(delivery="started", taskId=ids["taskId"], runId=run,
                           threadId=ids["childThreadId"], position=len(items), itemId=run + ".prompt",
                           messageId=run + ".message"))
        reply = json.loads(job["launch"]["task"])["reply"]
        summary = "malformed" if invalid else json.dumps(dict(reply, summary="Reviewed the comparison."))
        return dict(running, arguments=arguments), result(ids, arguments, summary)

    def complete(self, job, **options):
        running, terminal = self.observations(job, **options)
        self.ingest(job, running, "running")
        return self.ingest(job, terminal)

    def test_auto_compact_ready_then_direct_with_one_allowance_left(self):
        self.start(thread_id="parent", budgets=dict(max_agents=3))
        auto = ("--review-transport", "auto", "--compact")
        ready, = self.launch("review-batch", *auto)["requests"]
        self.assertNotIn("launch", ready)
        self.assertEqual(ready["review_packet_v1"]["transport_v2"], "ready")
        _, saved = dispatch._job(self.db, self.task, ready["request_id"])
        self.assertEqual(saved["review_packet_v1"], ready["review_packet_v1"])
        self.assertEqual(self.complete(dict(ready, launch=saved["launch"]))["status"], "completed")
        self.assertIn("budget", self.launch("review-prepare", *auto, code=2)["error"])
        direct, = self.launch("review-prepare", *auto, "--exact-delegation")["requests"]
        self.assertNotIn("review_setup", direct)
        self.assertEqual(direct["review_packet_v1"]["transport_v2"], "direct")
        _, saved = dispatch._job(self.db, self.task, direct["request_id"])
        self.assertEqual(saved["launch"], direct["launch"])
        self.assertEqual(self.complete(direct)["status"], "completed")

    def test_compact_summary_marks_abbreviated_reports_and_preserves_findings(self):
        self.start(thread_id="parent")
        job, = self.launch("review-prepare")["requests"]
        running, terminal = self.observations(job)
        report = "Review details. " * 100
        reply = dict(json.loads(terminal["receipt"]["summary"]), summary=report)
        terminal["receipt"]["summary"] = terminal["items"][-1]["text"] = json.dumps(reply)
        self.ingest(job, running, "running")
        self.assertEqual(self.ingest(job, terminal)["status"], "completed")
        self.invoke(workflow.finding, agent_id=job["agent_id"], severity="major",
                    path="source", line=1, summary="Check the boundary")
        compact = self.command("review-summary", "--compact")
        full = self.command("review-summary")
        self.assertEqual(full["reviews"][0]["summary"], report)
        self.assertEqual(compact["reviews"][0], dict(full["reviews"][0], summary=report[:512], truncated=True))
        for key in ("next_action", "finding_id", "finding_groups", "carried", "waiting", "retries"):
            self.assertEqual(compact[key], full[key])
        self.assertLess(len(safe_json(compact).encode()), len(safe_json(full).encode()))

    def test_compact_preparation_reduces_same_reservations(self):
        self.start(thread_id="parent")
        for method, submission in (("direct", "launch"), ("ready", "review_setup")):
            full = self.launch("review-prepare", "--review-transport", method)
            compact = review_commands._output(full, True)
            self.assertEqual(compact["requests"][0][submission], full["requests"][0][submission])
            packet = safe_json(full["requests"][0]["launch"]["task"])
            encoded = safe_json(compact)
            self.assertEqual(encoded.count(packet), 1 if method == "direct" else 0)
            self.assertLess(len(encoded.encode()), len(safe_json(full).encode()))

    def test_compact_redacts_before_shortening(self):
        report = "Details " + "x" * 493 + " sk-" + "y" * 20
        compact = review_commands._output(dict(reviews=[dict(summary=report)]), True)
        self.assertNotIn("sk-", compact["reviews"][0]["summary"])
        self.assertIn("[REDACTED]", compact["reviews"][0]["summary"])

    def test_compact_summary_stays_bounded_after_cli_redaction(self):
        report = "x" * 504 + " token=myfunc(123)"
        compact = review_commands._output(dict(reviews=[dict(summary=report)]), True)
        preview, = json.loads(safe_json(compact))["reviews"]
        self.assertTrue(preview["truncated"])
        self.assertLessEqual(len(preview["summary"]), 512)
        self.assertNotIn("token=m", preview["summary"])

    def test_plan_batch_and_busy_replay(self):
        self.run_task("full", plan=task(1, "source"), thread_id="parent", budgets=dict(max_parallel=2))
        for step in ("0", "1", "2"):
            self.begin(step)
            if step == "0":
                self.invoke(verification.verify)
            self.end(step)
        self.begin("3")
        state = self.launch()
        self.assertEqual([job["lens"] for job in state["requests"]], ["completeness", "scope"])
        self.assertEqual(self.launch()["requests"], [])
        for job in state["requests"]:
            self.assertEqual(self.complete(job)["status"], "completed")
        done = self.command("review-next")
        self.assertEqual(done["reviewed"], state["required"])
        self.assertEqual(done["next_action"], "approve_current_plan")
        self.decision("plan")
        with patch.object(workflow, "review_coverage", wraps=workflow.review_coverage) as coverage:
            self.assertEqual(self.command("review-next")["next_action"], "finish")
            coverage.assert_called_once()
        self.assertEqual(self.launch()["requests"], [])

    def test_adaptive_preview_shares_authenticated_coverage(self):
        self.start(thread_id="parent", review_policy="adaptive")
        job, = self.launch("review-prepare")["requests"]
        self.complete(job)
        with patch.object(workflow, "review_coverage", wraps=workflow.review_coverage) as coverage:
            result = self.command("review-summary")
            coverage.assert_called_once()
        self.assertEqual(result["reviews"][0]["agent_id"], job["agent_id"])
        self.assertEqual(result["fresh_required"], result["missing"])
        compact = self.command("review-summary", "--compact")
        for key in ("eligible_carries", "fresh_required", "carried"):
            self.assertEqual(compact[key], result[key])

    def test_adaptive_preview_defers_coverage_until_verification_and_index(self):
        self.run_task("review-only", thread_id="parent", review_policy="adaptive")
        self.file.write_text("patch\n")
        self.invoke(verification.verify)
        self.begin("5")
        with patch.object(workflow, "review_coverage", wraps=workflow.review_coverage) as coverage:
            for expected in ("review-index", "verify"):
                for args in (("review-next",), ("review-summary",), ("review-summary", "--compact")):
                    state = self.command(*args)
                    self.assertEqual(state["next_action"], expected)
                    self.assertEqual(state["waiting"], [])
                    self.assertNotIn("eligible_carries", state)
                    self.assertNotIn("fresh_required", state)
                verification.invalidate(self.db, self.task)
            coverage.assert_not_called()
        self.invoke(verification.verify)
        self.invoke(verification.review_index)
        self.assertIn("eligible_carries", self.command("review-next"))

    def test_adaptive_preview_preserves_disposition_before_reverification(self):
        self.start(thread_id="parent", review_policy="adaptive")
        job, = self.launch("review-prepare")["requests"]
        running, terminal = self.observations(job)
        self.ingest(job, running, "running")
        terminal["receipt"]["host"]["changedFiles"] = ["source"]
        self.assertEqual(self.ingest(job, terminal)["status"], "failed")
        with patch.object(workflow, "review_coverage", wraps=workflow.review_coverage) as coverage:
            for command in ("review-next", "review-summary"):
                state = self.command(command)
                self.assertEqual(state["next_action"], "discard")
                self.assertEqual(state["unresolved"][0]["request_id"], job["request_id"])
                self.assertEqual(state["waiting"], [])
                self.assertNotIn("eligible_carries", state)
            self.assertIn("discard", self.launch("review-prepare", code=2)["error"])
            coverage.assert_not_called()
        self.discard(job)
        self.assertEqual(self.command("review-next")["next_action"], "verify")

    def test_adaptive_preview_preserves_permission_and_recovery(self):
        self.start(thread_id="parent", review_policy="adaptive")
        job, = self.launch("review-prepare")["requests"]
        running, _ = self.observations(job)
        self.ingest(job, running, "running")
        verification.invalidate(self.db, self.task)
        for action in ("reconcile", "task_cancel"):
            if action == "task_cancel":
                self.ingest(job, dict(receipt=dict(self.native(job), status="waiting", hasPendingApproval=True)))
            state = self.command("review-next")
            self.assertEqual(state["next_action"], action)
            self.assertEqual(state["request_id"], job["request_id"])
            self.assertEqual(state["waiting"], [])
            if action == "task_cancel":
                self.assertEqual(state["taskId"], self.native(job)["taskId"])

    def test_wal_summary_duplicates_and_authentication(self):
        self.start(thread_id="parent", budgets=dict(max_parallel=2))
        first, other = self.launch()["requests"]
        self.assertEqual(self.complete(first)["status"], "completed")
        self.assertEqual(len(self.launch()["requests"]), 1)
        ids = [self.invoke(workflow.finding, agent_id=first["agent_id"], severity="major",
                           path="source", line=1, summary=s)["finding_id"] for s in ("Bug here", "bug  HERE")]
        self.invoke(workflow.verdict, finding_id=ids[0], verdict="rejected", reason="checked")
        files = lambda: {p.name: p.read_bytes() for p in self.registry.root.glob("registry.sqlite3*")}
        before = files()
        self.assertIn(other["request_id"], str(self.command("review-next")["active"]))
        result = self.command("review-summary")
        self.assertEqual(files(), before)
        self.assertEqual(result["possible_duplicates"], [ids])
        self.assertEqual(result["decisions"][-1]["verdict"], "rejected")
        self.assertEqual([g["members"][0]["status"] for g in result["finding_groups"]], ["rejected", "open"])
        self.assertEqual(result["reviews"][0]["summary"], "Reviewed the comparison.")
        compact = self.command("review-summary", "--compact")
        for key in ("reviews", "decisions", "possible_duplicates", "fix_groups", "finding_groups", "active"):
            self.assertEqual(compact[key], result[key])
        self.assertEqual(files(), before)
        self.db.execute("UPDATE agents SET details=json_set(details,'$.summary','forged') WHERE id=?",
                        (first["agent_id"],))
        self.assertEqual(self.command("review-summary")["reviews"], [])

    def test_running_replay_wrong_submission_and_terminal_replay(self):
        self.start(thread_id="parent")
        job = self.launch("review-prepare", "--role", "quality")["requests"][0]
        running, terminal = self.observations(job)
        self.ingest(job, '{"bad":true,"bad":false}', "running", code=2)
        self.ingest(job, dict(running, arguments=dict(running["arguments"], task="fake")), "running", code=2)
        self.assertEqual(self.ingest(job, running, "running"), self.ingest(job, running, "running"))
        self.ingest(job, dict(terminal, truncated=1), code=2)
        self.assertEqual(self.ingest(job, terminal)["status"], "completed")
        self.assertIn("replayed", self.ingest(job, terminal, code=2)["error"])

    def test_ready_and_retry_only_after_disposition(self):
        self.start(thread_id="parent")
        job = self.launch("review-prepare", "--review-transport", "ready")["requests"][0]
        self.assertEqual(self.complete(job, invalid=True)["status"], "partial")
        args = ("review-retry", "--request-id", job["request_id"])
        self.launch(*args, code=2)
        self.assertEqual(self.command("review-next")["next_action"], "discard")
        self.discard(job)
        self.launch("review-retry", "--request-id", "wrong", code=2)
        retry = self.launch(*args)["requests"][0]
        self.assertEqual(retry["review_retry"]["cause"], "invalid_reply")
        self.assertIn("reinforced reply", retry["review_retry"]["suggested_strategy"])
        self.assertEqual(retry["role"], job["role"])
        self.assertEqual(self.complete(retry, invalid=True)["status"], "partial")
        self.discard(retry)
        self.launch(*args, code=2)
        args = ("review-retry", "--request-id", retry["request_id"])
        self.launch(*args, code=2)
        compact = self.launch(*args, "--retry-reason", "Tighten reply shape", "--compact",
                              "--review-transport", "auto", "--exact-delegation")
        final, = compact["requests"]
        self.assertIn("reinforced reply", compact["retries"][job["role"]]["strategy"])
        self.assertTrue(final["review_packet_v1"]["reinforced_reply"])
        self.assertEqual(self.complete(final)["status"], "completed")

    def test_conflicting_ready_thread_is_charged_without_send(self):
        job = self.capped_ready(max_tokens=100)
        setup = self.observations(job, setup_only=True, setup_counts=dict(inputTokens=7, outputTokens=4))
        setup["thread"].update(runtimeMode="full-access", interactionMode="default",
                               providerInstanceId="other", model="other")
        self.assertIn("clean READY", self.ingest(job, setup, "setup", code=2)["error"])
        self.assertEqual(budgets.balance(self.db, self.task)["total"]["consumed"], 11)

    def test_terminal_thread_must_match_access_and_executed_route(self):
        self.start(thread_id="parent")
        job, = self.launch("review-prepare")["requests"]
        running, terminal = self.observations(job)
        self.ingest(job, running, "running")
        target = job["launch"]["target"]
        alias = t3.execution_alias(target)
        self.assertTrue(alias)
        terminal["receipt"]["observed"]["executedModel"] = alias
        thread = dict(terminal["thread"], **target, runtimeMode="auto", interactionMode="plan")
        for key, value in (("runtimeMode", "full-access"), ("interactionMode", "default"),
                           ("providerInstanceId", "other"), ("driverKind", "other"),
                           ("model", "other"), ("executedModel", target["model"]), ("options", {})):
            with self.subTest(key=key):
                self.ingest(job, dict(terminal, thread=dict(thread, **{key: value})), code=2)
        terminal["thread"] = dict(thread, model=alias, executedModel=alias)
        self.assertEqual(self.ingest(job, terminal)["status"], "completed")

    def test_ready_capacity_and_failed_native_receipt(self):
        self.start(thread_id="parent", budgets=dict(max_agents=3))
        job, = self.launch("review-batch", "--review-transport", "ready")["requests"]
        running, _ = self.observations(job)
        self.ingest(job, running, "running")
        failed = dict(receipt=settled("failed", **self.native(job), changedFiles=[]))
        self.assertEqual(self.ingest(job, failed)["status"], "failed")
        state = self.command("review-next")
        self.assertEqual(state["unresolved"][0]["request_id"], job["request_id"])
        self.assertEqual(state["retries"][job["role"]]["cause"], "delivery")
        compact = self.command("review-summary", "--compact")
        for key in ("unresolved", "retries", "next_action", "request_id"):
            self.assertEqual(compact[key], state[key])

    def test_setup_replay_identity_and_unsent_recovery(self):
        self.start(thread_id="parent")
        job, = self.launch("review-prepare", "--review-transport", "ready",
                           "--estimate", json.dumps(dict(inputTokens=20, outputTokens=10)))["requests"]
        counts = dict(inputTokens=7, outputTokens=4, cachedInputTokens=1)
        running, _ = self.observations(job, setup_counts=counts)
        setup = self.observations(job, setup_counts=counts, setup_only=True)
        self.assertEqual(self.ingest(job, setup, "setup")["send"], running["arguments"])
        self.assertEqual(self.db.execute("SELECT count(*) FROM events WHERE kind='review_setup'").fetchone()[0], 1)
        setup["receipt"]["metrics"]["inputTokens"] += 1
        self.ingest(job, setup, "setup", code=2)
        self.ingest(job, dict(running, setup=setup), "running", code=2)
        self.ingest(job, dict(running, started=dict(running["started"], position=0)), "running", code=2)
        for key, value in (("t3_task_id", "setup"), ("t3_run_id", "setup-run"),
                           ("thread_id", self.native(job)["childThreadId"])):
            with self.assertRaisesRegex(ValueError, "duplicate T3 identity"):
                receipts.unique(self.registry, dict(id="other"), {key: value})
        total = budgets.balance(self.db, self.task)["total"]
        self.assertEqual((total["consumed"], total["reserved"]), (11, 19))
        self.resume([dict(request_id=job["request_id"], status="not_dispatched", source="host confirmed no send")])
        total = budgets.balance(self.db, self.task)["total"]
        self.assertEqual((total["consumed"], total["reserved"]), (11, 0))
        row, = self.db.execute("SELECT * FROM agents")
        self.assertEqual(row["status"], "not_dispatched")
        details = json.loads(row["details"])
        turn = dict(thread=row["thread_id"], turn="setup", model=row["model"], started=0, ended=1,
                    inputTokens=7, outputTokens=4, cachedInputTokens=1)
        measured = usage._merge([turn], row["model"], details["metrics"], details=details, job=row)
        self.assertEqual(measured["inputTokens"], 7)

    def test_setup_and_interrupted_send_are_charged_once_without_running(self):
        self.start(thread_id="parent")
        job, = self.launch("review-prepare", "--review-transport", "ready")["requests"]
        self.observations(job, setup_counts=dict(inputTokens=7, outputTokens=4))
        proof = settled("interrupted", **self.native(job), request_id=job["request_id"], source="host",
                        metrics=dict(inputTokens=13, outputTokens=8))
        self.resume([proof])
        row, = self.db.execute("SELECT input_tokens,output_tokens FROM usage WHERE agent_id=?", (job["agent_id"],))
        self.assertEqual(tuple(row), (20, 12))
        self.assertEqual(budgets.balance(self.db, self.task)["total"]["consumed"], 32)

    def capped_ready(self, **limits):
        self.start(thread_id="parent", budgets=limits)
        self.db.execute("""INSERT INTO usage(task_id,run_id,input_tokens,output_tokens)
                            SELECT task_id,id,0,0 FROM runs""")
        job, = self.launch("review-prepare", "--review-transport", "ready")["requests"]
        return job

    def test_rejected_setup_survives_unsent_recovery(self):
        job = self.capped_ready(max_tokens=100)
        setup = self.observations(job, setup_only=True, setup_counts=dict(inputTokens=7, outputTokens=4))
        wrong = deepcopy(setup)
        wrong["receipt"]["host"]["clientRequestId"] = "unrelated"
        self.ingest(job, wrong, "setup", code=2)
        self.assertEqual(budgets.balance(self.db, self.task)["total"]["consumed"], 0)
        rejected = deepcopy(setup)
        rejected["receipt"]["summary"] = rejected["items"][-1]["text"] = "NOT READY"
        for _ in range(2):
            self.assertIn("clean READY", self.ingest(job, rejected, "setup", code=2)["error"])
        self.ingest(job, setup, "setup", code=2)
        self.assertEqual(self.db.execute("SELECT count(*) FROM events WHERE kind='review_setup'").fetchone()[0], 1)
        self.resume([dict(request_id=job["request_id"], status="not_dispatched", source="host confirmed no send")])
        self.assertEqual(budgets.balance(self.db, self.task)["total"]["consumed"], 11)

    def test_setup_exhausting_cap_keeps_charge_without_send(self):
        job = self.capped_ready(max_tokens=11)
        setup = self.observations(job, setup_only=True, setup_counts=dict(inputTokens=7, outputTokens=4))
        self.assertIn("total budget exhausted", self.ingest(job, setup, "setup", code=2)["error"])
        self.assertEqual(budgets.balance(self.db, self.task)["total"]["consumed"], 11)

    def test_setup_exhausting_its_own_reservation_cannot_use_unreserved_capacity(self):
        self.start(thread_id="parent", budgets=dict(max_tokens=30))
        self.db.execute("""INSERT INTO usage(task_id,run_id,input_tokens,output_tokens)
                            SELECT task_id,id,0,0 FROM runs""")
        estimate = dict(inputTokens=10, outputTokens=5)
        job, = self.launch("review-prepare", "--review-transport", "ready",
                           "--estimate", json.dumps(estimate))["requests"]
        setup = self.observations(job, setup_only=True, setup_counts=estimate)
        self.assertIn("total budget exhausted", self.ingest(job, setup, "setup", code=2)["error"])
        self.assertEqual(budgets.reserve(self.db, self.task, estimate)["total"], 15)
        self.assertIn("total budget exhausted", self.ingest(job, setup, "setup", code=2)["error"])

    def test_metering_recovery_requires_authorized_replay_before_binding(self):
        job = self.capped_ready(max_tokens=30)
        counts = dict(inputTokens=7, outputTokens=4)
        setup = self.observations(job, setup_only=True, setup_counts=counts)
        self.db.execute("UPDATE usage SET input_tokens=NULL WHERE agent_id IS NULL")
        self.assertIn("unknown total", self.ingest(job, setup, "setup", code=2)["error"])
        self.db.execute("UPDATE usage SET input_tokens=1 WHERE agent_id IS NULL")
        ids = self.native(job)
        raw = dict(receipt=dict(ids, status="running"),
                   arguments=dict(threadId=ids["childThreadId"], clientRequestId=job["request_id"],
                                  mode="auto", message=job["launch"]["task"]), started={})
        self.assertIn("authorized READY setup", self.ingest(job, raw, "running", code=2)["error"])
        running, terminal = self.observations(job, setup_counts=counts)
        self.assertEqual(self.ingest(job, setup, "setup")["send"], running["arguments"])
        for kind in ("review_setup", "review_send_authorized"):
            self.assertEqual(self.db.execute("SELECT count(*) FROM events WHERE kind=?", (kind,)).fetchone()[0], 1)
        self.assertEqual(budgets.balance(self.db, self.task)["total"]["consumed"], 12)
        self.ingest(job, running, "running")
        terminal["receipt"]["metrics"].update(inputTokens=5, outputTokens=2)
        self.assertEqual(self.ingest(job, terminal)["status"], "completed")
        self.assertEqual(budgets.balance(self.db, self.task)["total"]["consumed"], 19)

    def test_setup_without_activity_is_charged_but_cannot_be_upgraded(self):
        job = self.capped_ready(max_tokens=30)
        setup = self.observations(job, setup_only=True, setup_counts=dict(inputTokens=7, outputTokens=4))
        evidence = dict(receipt=setup["receipt"], arguments=setup["arguments"])
        self.assertIn("clean READY", self.ingest(job, evidence, "setup", code=2)["error"])
        self.assertIn("conflicting READY", self.ingest(job, setup, "setup", code=2)["error"])
        self.assertEqual(budgets.balance(self.db, self.task)["total"]["consumed"], 11)

    def test_send_does_not_spend_another_reviews_reservation(self):
        self.start(thread_id="parent", budgets=dict(max_tokens=30))
        self.db.execute("""INSERT INTO usage(task_id,run_id,input_tokens,output_tokens)
                            SELECT task_id,id,0,0 FROM runs""")
        job, _ = self.launch("review-batch", "--review-transport", "ready", "--estimate",
                             json.dumps(dict(inputTokens=10, outputTokens=5)))["requests"]
        setup = self.observations(job, setup_only=True, setup_counts=dict(inputTokens=10, outputTokens=5))
        self.assertIn("total budget exhausted", self.ingest(job, setup, "setup", code=2)["error"])
        total = budgets.balance(self.db, self.task)["total"]
        self.assertEqual((total["consumed"], total["reserved"]), (15, 15))

    def test_truncated_setup_is_metered_and_cannot_bind_a_send(self):
        job = self.capped_ready(max_tokens=12)
        setup = self.observations(job, setup_only=True, setup_counts=dict(inputTokens=7, outputTokens=4))
        self.ingest(job, dict(setup, truncated=True), "setup", code=2)
        self.assertEqual(budgets.balance(self.db, self.task)["total"]["consumed"], 11)
        self.ingest(job, setup, "setup", code=2)
        ids = self.native(job)
        raw = dict(receipt=dict(ids, status="running"),
                   arguments=dict(threadId=ids["childThreadId"], clientRequestId=job["request_id"],
                                  mode="auto", message=job["launch"]["task"]), started={})
        self.assertIn("authorized READY setup", self.ingest(job, raw, "running", code=2)["error"])

    def test_setup_uses_own_reservation_but_rechecks_time_on_replay(self):
        job = self.capped_ready(max_tokens=12, max_seconds=3600)
        counts = dict(inputTokens=7, outputTokens=4)
        setup = self.observations(job, setup_only=True, setup_counts=counts)
        self.assertIn("send", self.ingest(job, setup, "setup"))
        self.db.execute("UPDATE tasks SET created_at=created_at-3601")
        self.assertIn("time budget", self.ingest(job, setup, "setup", code=2)["error"])
        self.assertEqual(budgets.balance(self.db, self.task)["total"]["consumed"], 11)

    def test_expired_initial_setup_keeps_charge_without_send(self):
        job = self.capped_ready(max_seconds=3600)
        setup = self.observations(job, setup_only=True, setup_counts=dict(inputTokens=7, outputTokens=4))
        self.db.execute("UPDATE tasks SET created_at=created_at-3601")
        self.assertIn("time budget", self.ingest(job, setup, "setup", code=2)["error"])
        self.assertEqual(budgets.balance(self.db, self.task)["total"]["consumed"], 11)

    def test_unknown_counts_block_capped_send(self):
        job = self.capped_ready(max_tokens=100)
        setup = self.observations(job, setup_only=True)
        self.assertIn("unknown total", self.ingest(job, setup, "setup", code=2)["error"])
        with self.assertRaisesRegex(ValueError, "unknown total"):
            budgets.reserve(self.db, self.task, dict(inputTokens=1, outputTokens=1))

    def test_missing_setup_evidence_fails_closed(self):
        self.start(thread_id="parent")
        job, = self.launch("review-prepare", "--review-transport", "ready")["requests"]
        running, _ = self.observations(job)
        self.db.execute("UPDATE agents SET details=json_remove(details,'$.review_setup_v2')")
        self.ingest(job, self.observations(job, setup_only=True), "setup", code=2)
        self.ingest(job, running, "running", code=2)
        with self.assertRaisesRegex(ValueError, "inconsistent READY setup"):
            self.resume([dict(request_id=job["request_id"], status="not_dispatched", source="host")])

    def test_setup_then_send_settlement_combines_only_known_counts(self):
        self.start(thread_id="parent")
        job, = self.launch("review-prepare", "--review-transport", "ready")["requests"]
        running, terminal = self.observations(job, setup_counts=dict(inputTokens=7))
        self.ingest(job, running, "running")
        terminal["receipt"]["metrics"].update(inputTokens=13, outputTokens=8)
        self.assertEqual(self.ingest(job, terminal)["status"], "completed")
        row, = self.db.execute("SELECT input_tokens,output_tokens FROM usage WHERE agent_id=?", (job["agent_id"],))
        self.assertEqual(tuple(row), (20, None))

    def test_staged_failure_recovery_and_expired_owner(self):
        self.start(thread_id="parent")
        self.launch(generation="2", code=2)
        self.assertEqual(self.command("review-next")["active"], [])
        reserve = dispatch.reserve

        def fail_second(*args, **kwargs):
            if kwargs["role"] == "implementation":
                raise ValueError("second failed")
            return reserve(*args, **kwargs)

        with patch.object(dispatch, "reserve", side_effect=fail_second):
            result = self.launch("review-batch", "--compact", code=1)
        self.assertEqual(result["failed"], "implementation")
        self.assertEqual(result["error"], "second failed")
        self.assertEqual(result["recovery"], "review-next")
        self.assertIn("implementation", result["waiting"])
        self.assertEqual(len(result["requests"]), 1)
        self.assertEqual(result["active"], self.command("review-next")["active"])
        next_batch = self.launch()
        self.assertEqual([job["role"] for job in next_batch["requests"]], ["implementation", "quality"])
        self.assertEqual(self.launch()["requests"], [])
