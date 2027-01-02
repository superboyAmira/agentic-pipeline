"""Opaque T3 IDs, crash recovery and independent synthetic projection evidence."""
from contextlib import closing
from copy import deepcopy
from io import StringIO
import json
import sqlite3
from unittest.mock import patch
from urllib.parse import unquote

from pipeline import (budgets, cli, dispatch, guidance, patches, receipts, recovery, review_commands,
                      review_transport, usage, verification)
from pipeline.registry import Registry, active_slots, attempt_state, change_blockers
from tests.test_dispatch import PipelineFixture
from tests.test_integration import IsolatedFixture
from tests.test_reviews import PacketFixture
from tests.test_t3 import settled, task


class ReviewTransportTests(PacketFixture):
    prefix = "Act as the review sub-agent for this task.\n\n"

    def reserve_transport(self, method, *, catalog=None, **options):
        from tests.test_t3 import capabilities

        return self.invoke(dispatch.reserve, role="quality", capabilities=catalog or capabilities(),
                           review_transport=method, **options)

    def record(self, job, payload, status=None):
        with patch("sys.stdin", StringIO(json.dumps(payload))):
            return self.invoke(receipts.submit, request_id=job["request_id"], status=status)

    def item(self, run, pos, kind, text, **extra):
        return dict(itemId=f"{run}.{pos}", position=pos, runId=run, type=kind, text=text, **extra)

    def prompt(self, run, pos, text):
        return self.item(run, pos, "user_message", text, messageId=run + ".message",
                         createdBy="agent", creationSource="mcp", senderThreadId="parent")

    def thread(self, ids, items, runs=1):
        return dict(threadId=ids["childThreadId"], latestRunId=ids["childRunId"], parentThreadId="parent",
                    relationshipToParent="subagent", status="completed", pendingRequestCount=0,
                    itemCount=len(items), runCount=runs, settled=True)

    def ingest_setup(self, job, setup):
        with patch("sys.stdin", StringIO(json.dumps(setup))):
            return self.invoke(review_commands.ingest, request_id=job["request_id"], phase="setup")["send"]

    def delivery(self, job, *, paging=False, ready=False, missing=None, prefix=""):
        launch = job["launch"]
        ids = self.native(job)
        thread, run = ids["childThreadId"], ids["childRunId"]
        observed = dict(launch["target"], executedModel=launch["target"]["model"])
        host = dict(runtimeMode="auto", interactionMode="plan", permissionWaits=[], changedFiles=[])
        metrics = dict(tools=0, toolsWithoutEdits=0, inputTokens=7, outputTokens=5, cachedInputTokens=2)
        binding = dict(submission=review_transport.submission(launch))
        items = []
        if ready:
            init = job["review_setup"]
            setup_run = run + ".setup"
            setup_ids = dict(ids, clientRequestId=init["clientRequestId"], childRunId=setup_run,
                             taskId=ids["taskId"] + ".setup")
            items.extend([self.prompt(setup_run, 0, prefix + init["task"]),
                          self.item(setup_run, 1, "assistant_message", "READY"),
                          self.item(setup_run, 2, "checkpoint", "[]")])
            sent = review_transport.send_request(launch, thread)
            setup = dict(receipt=dict(host=settled(**setup_ids, **host), observed=observed,
                                      metrics=metrics.copy(), summary="READY"),
                         arguments=init, thread=self.thread(setup_ids, items), items=items.copy(), truncated=False)
            binding = dict(submission=review_transport.submission(sent))
        incoming = self.prompt(run, len(items), launch["task"] if ready else prefix + launch["task"])
        items.append(incoming)
        if ready:
            binding["started"] = dict(delivery="started", threadId=thread, runId=run, taskId=ids["taskId"],
                                      **{k: incoming[k] for k in ("position", "itemId", "messageId")})
        if paging:
            items.append(self.item(run, len(items), "assistant_message", "I’ll read the packet."))
            content = incoming["text"].encode("utf-16-le")
            for offset in range(0, len(content) // 2, 20000):
                args = dict(threadId=thread, itemId=incoming["itemId"], maxCharsPerItem=20000)
                if offset:
                    args["textOffset"] = offset
                end = offset + 20000
                page = dict(incoming, text=content[2*offset:2*end].decode("utf-16-le", "surrogatepass"),
                            textTruncated=2*end < len(content),
                            nextTextOffset=end if 2*end < len(content) else None)
                output = dict(thread=dict(threadId=thread), hasMore=False, items=[page])
                item = self.item(run, len(items), "dynamic_tool",
                                 json.dumps(dict(toolName="t3-code.t3_thread_read", input=args, output=output)))
                items.append(item)
                metrics["tools"] += 1
                metrics["toolsWithoutEdits"] += 1
            items.append(self.item(run, len(items), "reasoning", "not retained"))
        reply = json.loads(launch["task"])["reply"]
        if missing is not None:
            reply["missing"] = missing
        summary = json.dumps(dict(reply, tools=["t3_thread_read"] if paging else [],
                                  summary="Reviewed the supplied comparison."))
        items.append(self.item(run, len(items), "assistant_message", summary))
        items.append(dict(self.item(run, len(items), "checkpoint", "[]"), itemId="checkpoint." + "x" * 270))
        proof = review_transport.activity(self.thread(ids, items, 2 if ready else 1), items, truncated=paging)
        running = dict(host=dict(ids, status="running", reviewDeliveryV2=binding))
        terminal = dict(host=settled(**ids, **host, reviewActivityV2=proof),
                        summary=summary, observed=observed, metrics=metrics)
        return (running, terminal, setup) if ready else (running, terminal)

    def ingest_direct(self, job, terminal, items):
        terminal = deepcopy(terminal)
        proof = terminal["host"].pop("reviewActivityV2")
        proof.pop("items")
        proof["itemCount"] = len(items)
        payload = dict(receipt=terminal, thread=proof, items=items, truncated=proof.pop("truncated"))
        with patch("sys.stdin", StringIO(json.dumps(payload))):
            return self.invoke(review_commands.ingest, request_id=job["request_id"], phase="terminal")

    def test_ingest_rejects_nonboolean_item_truncation_before_settlement(self):
        self.start(thread_id="parent")
        job = self.reserve_transport("direct")
        running, terminal = self.delivery(job)
        with self.assertRaisesRegex(ValueError, "review-ingest"):
            self.record(job, dict(host=dict(self.native(job), status="running")), "running")
        self.record(job, running, "running")
        run = self.native(job)["childRunId"]
        items = [self.prompt(run, 0, job["launch"]["task"]),
                 self.item(run, 1, "assistant_message", terminal["summary"])]
        for marker in (1, 0, "false", None):
            items[0]["textTruncated"] = marker
            with self.subTest(marker=marker), self.assertRaisesRegex(ValueError, "unexpected review activity"):
                self.ingest_direct(job, terminal, items)
        items[0]["textTruncated"] = False
        self.assertEqual(self.ingest_direct(job, terminal, items)["status"], "completed")

    def test_page_thread_cannot_contradict_the_frozen_route(self):
        target = dict(providerInstanceId="codex", model="fixture", options={})
        observed = dict(target, executedModel=target["model"])
        output = dict(thread=dict(threadId="child", model="other"), hasMore=False, items=[dict(text="page")])
        event = dict(toolName="t3-code.t3_thread_read", input={}, output=output)
        item = self.item("run", 0, "dynamic_tool", json.dumps(event))
        with self.assertRaisesRegex(ValueError, "thread model mismatch"):
            review_transport.activity(dict(threadId="child"), [item], truncated=True,
                                      target=target, observed=observed)

    def test_proven_empty_replies_preserve_retry_history_without_credit(self):
        self.start(thread_id="parent")
        for index, reply in enumerate((None, "")):
            job = self.reserve_transport("direct")
            running, terminal = self.delivery(job)
            self.record(job, running, "running")
            run = self.native(job)["childRunId"]
            items = [self.prompt(run, 0, job["launch"]["task"])]
            if reply is not None:
                items.append(self.item(run, 1, "assistant_message", reply))
            terminal["summary"] = reply
            result = self.ingest_direct(job, terminal, items)
            self.assertEqual(result["status"], "partial")
            self.assertEqual(result["review_transport_v2"]["reads"], 0)
            self.assertEqual(result["review_result_v1"], dict(complete=False, missing=[], violation="invalid reply"))
            self.discard(job)
            state = review_commands.next_review(self.registry, self.task)
            self.assertNotIn("quality", state["reviewed"])
            retry = state["retries"]["quality"]
            self.assertEqual(retry["cause"], "invalid_reply")
            self.assertEqual(retry["remaining"]["invalid_reply"], 2 - index)

    def test_direct_exact_packet_with_no_setup(self):
        self.start(thread_id="parent")
        job = self.reserve_transport("direct")
        self.assertNotIn("review_setup", job)
        self.assertEqual(budgets.agent_count(self.db, self.task), 1)
        running, terminal = self.delivery(job)
        terminal["host"]["reviewActivityV2"]["items"][0].update(
            messageId=None, createdBy=None, creationSource="server", senderThreadId=None)
        self.record(job, running, "running")
        result = self.record(job, terminal)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["review_transport_v2"]["reads"], 0)
        self.assertTrue(result["review_result_v1"]["complete"])
        self.assertNotIn("items", json.dumps(result))
        with self.assertRaisesRegex(ValueError, "replayed T3 review activity"):
            self.record(job, terminal)

    def test_wrapped_direct_proves_native_pages_and_origin_but_submits_original(self):
        self.start("".join(f"some changed line {i}\n" for i in range(1150)), thread_id="parent",
                   routes=dict(approved=True, source="fixture-codex", roles={"quality": {"primary": "astra"}}))
        job = self.reserve_transport("direct")
        launch = job["launch"]
        running, terminal = self.delivery(job, paging=True, prefix=self.prefix)
        bad = deepcopy(running)
        bad["host"]["reviewDeliveryV2"]["submission"] = review_transport.submission(
            dict(launch, task=self.prefix + launch["task"]))
        with self.assertRaisesRegex(ValueError, "review submission"):
            self.record(job, bad, "running")
        self.record(job, running, "running")
        row = self.db.execute("SELECT * FROM agents WHERE id=?", (job["agent_id"],)).fetchone()
        details = dict(json.loads(row["details"]), observed=terminal["observed"], summary=terminal["summary"])
        _, short = self.delivery(job, prefix=self.prefix)
        unpaged = dict(details, summary=short["summary"])
        self.assertIsNotNone(review_transport.settle(self.db, row, unpaged, short["host"], short["metrics"], native=True))
        for change in (dict(messageId=None), dict(messageId=""), dict(createdBy=None), dict(creationSource=None),
                       dict(creationSource="server"), dict(senderThreadId=None), dict(senderThreadId="other")):
            host = deepcopy(short["host"])
            host["reviewActivityV2"]["items"][0].update(change)
            with self.subTest(change=change):
                self.assertIsNone(review_transport.settle(self.db, row, unpaged, host, short["metrics"], native=True))
        for prefix in ("", self.prefix * 2, self.prefix[:-1], self.prefix + "extra"):
            _, altered = self.delivery(job, paging=True, prefix=prefix)
            host = altered["host"]
            if not prefix:  # Correct native prompt, but pages cover the bare packet.
                host["reviewActivityV2"]["items"][0] = terminal["host"]["reviewActivityV2"]["items"][0]
            with self.subTest(prefix=prefix):
                self.assertIsNone(review_transport.settle(self.db, row, details, host, altered["metrics"], native=True))
        result = self.record(job, terminal)
        self.assertEqual(result["status"], "completed")
        self.assertGreater(result["review_transport_v2"]["reads"], 1)
        self.assertEqual(result["review_transport_v2"]["activity"],
                         review_transport.layers_digest(terminal["host"]["reviewActivityV2"]))

    def test_other_provider_cannot_wrap_direct(self):
        self.start(thread_id="parent")
        job = self.reserve_transport("direct")
        self.assertNotEqual(job["launch"]["target"]["providerInstanceId"], "codex")
        running, terminal = self.delivery(job, prefix=self.prefix)
        self.record(job, running, "running")
        self.assertNotIn("review_transport_v2", self.record(job, terminal))

    def test_requested_context_retry_widens_verified_surroundings(self):
        source = b"// neighboring code\n" * 30 + b"func changed_behavior() {}\n" + b"// more code\n" * 50
        self.dependency(source)
        self.start("def changed_behavior():\n    return 42\n", thread_id="parent")
        first = self.reserve_transport("direct")
        running, terminal = self.delivery(first, missing=["context"])
        self.record(first, running, "running")
        self.assertEqual(self.record(first, terminal)["status"], "partial")
        self.discard(first)
        retry = self.reserve_transport("direct")
        bodies = [json.loads(job["launch"]["task"]) for job in (first, retry)]
        a, b = (body["sections"]["excerpts"][0] for body in bodies)
        self.assertEqual(a["path"], b["path"])
        self.assertLess(b["first"], a["first"])
        self.assertGreater(b["last"], a["last"])
        self.assertEqual(bodies[1]["requested"], ["context"])
        self.assertEqual(bodies[1]["gaps"], [])

    def test_ready_exact_role_with_paged_sol_packet_and_separate_setup(self):
        from tests.test_t3 import capabilities

        sol = dict(providerInstanceId="codex", model="gpt-6.2-sol",
                   options=dict(reasoningEffort="high", serviceTier="default"))
        catalog = capabilities()
        catalog["providers"][0]["models"].append(
            dict(id=sol["model"], options=[dict(id=k, values=[v]) for k, v in sol["options"].items()]))
        routes = dict(approved=True, source="fixture-sol", presets={"sol": sol}, roles={"quality": {"primary": "sol"}})
        self.start("".join(f"some changed line {i}\n" for i in range(1150)), thread_id="parent", routes=routes)
        job = self.reserve_transport("ready", catalog=catalog)
        self.assertIn("assigned quality reviewer", job["review_setup"]["task"])
        self.assertIn("arrival", json.loads(job["launch"]["task"]))
        self.assertNotIn("freshContext", review_transport.send_request(job["launch"], self.native(job)["childThreadId"]))
        self.assertEqual(budgets.agent_count(self.db, self.task), 2)
        running, terminal, setup = self.delivery(job, paging=True, ready=True, prefix=self.prefix)
        inline = deepcopy(running)
        setup["thread"].update(sol, runtimeMode="auto", interactionMode="plan")
        proof = review_commands._setup(setup, job["launch"]["target"])
        inline["host"]["reviewDeliveryV2"]["setup"] = proof
        with self.assertRaisesRegex(ValueError, "review submission"):
            self.record(job, inline, "running")
        with self.assertRaisesRegex(ValueError, "authorized READY setup"):
            self.record(job, running, "running")
        bad = deepcopy(running)
        args = review_transport.send_request(job["launch"], self.native(job)["childThreadId"])
        self.assertEqual(self.ingest_setup(job, setup), args)
        with self.assertRaisesRegex(ValueError, "review submission"):
            self.record(job, inline, "running")
        bad["host"]["reviewDeliveryV2"]["submission"] = review_transport.submission(dict(args, freshContext=True))
        with self.assertRaisesRegex(ValueError, "review submission"):
            self.record(job, bad, "running")
        for tamper in (
            lambda s: s["host"].update(childRunId=self.native(job)["childRunId"]),
            lambda s: s["activity"]["items"][0].update(creationSource="server"),
            lambda s: s["activity"]["items"][0].update(
                sha256=review_transport.sha(self.prefix * 2 + job["review_setup"]["task"])),
            lambda s: s["activity"]["items"][1].update(sha256=review_transport.sha("READY.")),
            lambda s: s["activity"].update(runCount=2),
            lambda s: s["activity"].update(readOnly=True),
            lambda s: s["activity"]["items"][1].update(type="dynamic_tool"),
            lambda s: s["metrics"].update(tools=1),
        ):
            bad = deepcopy(proof)
            tamper(bad)
            with self.subTest(line=tamper.__code__.co_firstlineno), self.assertRaises(ValueError):
                review_transport.verify_setup(bad, job["launch"], job["role"], None, "parent")
        bound = self.record(job, running, "running")
        self.assertEqual(bound["review_delivery_v2"]["setup"]["settlement"]["reported"]["inputTokens"], 7)
        result = self.record(job, terminal)
        self.assertEqual(result["status"], "completed")
        self.assertGreater(result["review_transport_v2"]["reads"], 1)
        self.assertEqual(result["settlement_v1"]["reported"]["inputTokens"], 7)
        self.assertEqual(self.db.execute("SELECT input_tokens,output_tokens FROM usage WHERE agent_id=?",
                                         (job["agent_id"],)).fetchone()[:], (14, 10))
        row = self.db.execute("SELECT * FROM agents WHERE id=?", (job["agent_id"],)).fetchone()
        details = json.loads(row["details"])
        setup = dict(thread=row["thread_id"], turn="setup-provider-turn", model=row["model"],
                     started=0, ended=1, inputTokens=7, outputTokens=5, cachedInputTokens=2)
        checks = dict(provider=row["provider"], details=details, job=row)
        pending = usage._merge([setup], row["model"], details["metrics"], **checks)
        self.assertEqual(pending["usageCoverage"], "incomplete")
        self.assertIsNone(pending["inputTokens"])
        review = dict(setup, turn="review-provider-turn", started=2, ended=3)
        complete = usage._merge([setup, review], row["model"], pending, **checks)
        self.assertEqual(complete["usageCoverage"], "complete")
        self.assertEqual(complete["inputTokens"], 14)

    def test_ready_setup_has_a_separate_agent_charge(self):
        self.start(thread_id="parent", budgets={"max_agents": 1})
        with self.assertRaisesRegex(ValueError, "dispatch budget exhausted"):
            self.reserve_transport("ready")
        self.reserve_transport("direct")
        self.assertEqual(budgets.agent_count(self.db, self.task), 1)

    def test_selected_transport_cannot_receive_legacy_credit(self):
        self.start(thread_id="parent")
        job = self.reserve_transport("direct")
        result = self.submit(job)
        self.assertEqual(result["status"], "partial")
        self.assertFalse(result["review_result_v1"]["complete"])

    def test_tampering_with_paged_activity_prevents_credit(self):
        self.start(thread_id="parent", routes=dict(
            approved=True, source="fixture-codex", roles={"quality": {"primary": "astra"}}))
        job = self.reserve_transport("ready")
        running, terminal, setup = self.delivery(job, ready=True, paging=True)
        self.ingest_setup(job, setup)
        self.record(job, running, "running")
        row = self.db.execute("SELECT * FROM agents WHERE id=?", (job["agent_id"],)).fetchone()
        details = dict(json.loads(row["details"]), observed=terminal["observed"], summary=terminal["summary"])
        _, second, _ = self.delivery(job, ready=True)
        second["host"]["reviewActivityV2"]["items"][3].update(
            sha256=review_transport.sha(self.prefix + job["launch"]["task"]))
        self.assertIsNone(review_transport.settle(self.db, row, dict(details, summary=second["summary"]),
                                                  second["host"], second["metrics"], native=True))
        for tamper in (
            lambda p: p.update(runCount=3),
            lambda p: p.update(truncated=False),
            lambda p: p["items"][0].update(sha256="0" * 64),
            lambda p: p["items"][3].update(sha256="0" * 64),
            lambda p: p["items"][3].update(senderThreadId="other"),
            lambda p: p["items"][4].update(size=2049),
            lambda p: p["items"][5].update(toolName="shell"),
            lambda p: p["items"][5]["page"].update(sha256le="0" * 64),
            lambda p: p["items"][5]["input"].update(textOffset=0),
            lambda p: p["items"][6].update(text="raw reasoning"),
            lambda p: p["items"][6].update(runId="other"),
            lambda p: p["items"][6].update(position=6.0),
            lambda p: p["items"][6].update(itemId=p["items"][3]["itemId"]),
            lambda p: p["items"][7].update(sha256=review_transport.sha("other")),
        ):
            bad = deepcopy(terminal["host"])
            tamper(bad["reviewActivityV2"])
            with self.subTest(line=tamper.__code__.co_firstlineno):
                self.assertIsNone(review_transport.settle(self.db, row, details, bad, terminal["metrics"], native=True))
        self.assertIsNone(review_transport.settle(self.db, row, details, terminal["host"],
                                                   {"tools": 1}, native=True))
        terminal["host"]["reviewActivityV2"]["items"][5]["toolName"] = "shell"
        result = self.record(job, terminal)
        self.assertEqual(result["status"], "partial")
        self.assertNotIn("review_transport_v2", result)


class IsolatedReceiptTests(IsolatedFixture):
    def setUp(self):
        super().setUp()
        self.start()
        self.launch()
        self.source = self.children[0] / "source"
        self.source.write_text("implemented\n")

    def assert_rejection(self, category):
        event = self.finish_child(0)
        self.assertEqual(event["status"], "failed")
        self.assertIn("isolated patch rejected", event["problems"])
        self.assertEqual(event["patch_rejection_v1"], category)
        self.assertNotIn("individual_patch_v1", event)
        self.assertNotIn("edit_v1", event)
        with patch.object(patches, "attest", side_effect=AssertionError):
            self.assertEqual(self.finish_child(0), event)
        row = self.db.execute("SELECT details FROM agents WHERE request_id=?",
                              (self.jobs[0]["request_id"],)).fetchone()
        self.assertNotIn("private-marker", row[0])
        self.assertNotIn("private-marker", json.dumps(event))

    def test_check_failure_does_not_record_output(self):
        result = dict(status="fail", failed=["test"], steps=[dict(name="test", output="private-marker")])
        with patch.object(patches.checks, "run_checks", return_value=result):
            self.assert_rejection("checks_failed")

    def test_workspace_drift_during_checks(self):
        def mutate(*args, **kwargs):
            self.source.write_text("private-marker\n")
            return dict(status="pass")

        with patch.object(patches.checks, "run_checks", mutate):
            self.assert_rejection("workspace_drift")

    def test_reverted_patch_during_checks_is_drift(self):
        def revert(*args, **kwargs):
            self.source.write_bytes(self.file.read_bytes())
            return dict(status="pass")

        with patch.object(patches.checks, "run_checks", revert):
            self.assert_rejection("workspace_drift")

    def test_invalid_evidence_does_not_classify_or_store_exception_text(self):
        error = OSError("individual patch checks failed /private-marker/" + "x" * 5000)
        with patch.object(patches, "attest", side_effect=error):
            self.assert_rejection("invalid_evidence")


class ReviewCancellationTests(PipelineFixture):
    def test_checkout_projection_binds_only_native_thread_and_run_fields(self):
        native = dict(thread=dict(threadId="child", branch="side", worktreePath="/work", title="private"),
                      recentRuns=[dict(runId="run", status="running", note="private")],
                      items=[dict(text="private")])
        host = receipts.project(dict(**self.ids, checkout=native))["host"]
        self.assertNotIn("private", json.dumps(host))
        self.assertEqual(host["checkout"]["thread"]["branch"], "side")
        digest = receipts.digest(host, "running", None, None, None, False)
        host["checkout"]["thread"]["worktreePath"] = "/other"
        self.assertNotEqual(receipts.digest(host, "running", None, None, None, False), digest)
        with self.assertRaises(ValueError):
            receipts.project(dict(**self.ids, checkout=dict(native, recentRuns=[])))

    def test_native_settlement_rejects_wrong_model_without_releasing_credit(self):
        raw = dict(host=settled(**self.ids), observed=self.foreign, summary="done", metrics={"inputTokens": 12})
        for _ in range(2):
            with patch("sys.stdin", StringIO(json.dumps(raw))):
                result = self.invoke(receipts.submit, request_id=self.request)
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["host_status"], "completed")
            self.assertIn("route mismatch", result["problems"])
            self.assertEqual(result["settlement_v1"]["reported"]["inputTokens"], 12)
            self.assertNotIn("provider_failure_v1", result)
            self.assertNotIn("reviewer_v1", result)
        job = self.db.execute("SELECT * FROM agents").fetchone()
        self.assertFalse(attempt_state(job).creditable)
        self.assertFalse(active_slots(self.db, self.task))
        self.assertFalse(change_blockers(self.db, self.task))
        self.assertEqual(self.db.execute("SELECT count(*) FROM events WHERE kind='agent_result'").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM usage").fetchone()[0], 1)
        with self.assertRaises(ValueError):
            self.submit("completed", raw["host"], self.route)

    def test_unexpected_reported_write_blocks_clean_discard_without_storing_path(self):
        host = settled("interrupted", **self.ids, changedFiles=["NEVER_STORE"])
        result = self.invoke(dispatch.record, request_id=self.request, host=host)
        self.assertIn("changed inputs", result["problems"])
        self.assertNotIn("disposition", result)
        self.assertFalse(active_slots(self.db, self.task))
        self.assertEqual(len(change_blockers(self.db, self.task)), 1)
        self.assertNotIn("NEVER_STORE", "\n".join(self.db.iterdump()))

    def stopped_with_changes(self, native, status):
        self.report(self.job, "running", self.ids, structured=True, summary=None)
        host = settled(native, **self.ids, changedFiles=["NEVER_STORE"])
        with self.assertRaises(ValueError):
            self.submit("failed" if native == "cancelled" else "cancelled", host, self.route)
        for invalid in (dict(host, childRunId="other"), dict(host, pendingApproval={}),
                        {k: v for k, v in host.items() if k != "childRunId"}):
            with self.assertRaises(ValueError):
                self.submit(status, invalid, self.route)
        self.assertEqual(len(active_slots(self.db, self.task)), 1)
        result = self.submit(status, host, self.route)
        self.assertEqual(result["host_status"], native)
        self.assertEqual(result["status"], "failed")
        self.assertIn("changed inputs", result["problems"])
        self.assertNotIn("disposition", result)
        self.assertNotIn("reviewer_v1", result)
        self.assertNotIn("provider_failure_v1", result)
        self.assertFalse(attempt_state(self.db.execute("SELECT * FROM agents").fetchone()).creditable)
        self.assertFalse(active_slots(self.db, self.task))
        self.assertEqual(len(change_blockers(self.db, self.task)), 1)
        self.assertEqual(self.submit(status, host, self.route), result)
        self.assertNotIn("NEVER_STORE", "\n".join(self.db.iterdump()))
        self.discard(self.job)
        self.assertFalse(change_blockers(self.db, self.task))

    def test_live_cancelled_review_with_changes(self):
        self.stopped_with_changes("cancelled", None)

    def test_live_explicit_cancelled_review_with_changes(self):
        self.stopped_with_changes("cancelled", "cancelled")

    def test_live_interrupted_review_with_changes(self):
        self.stopped_with_changes("interrupted", None)

    def test_live_explicit_interrupted_review_with_changes(self):
        self.stopped_with_changes("interrupted", "failed")

    def setUp(self):
        super().setUp()
        self.run_task("from-plan", plan=task(1, "source"))
        self.decision("plan")
        self.begin("4")
        # Use the supplied plan as the input to a real plan-review reservation.
        self.db.execute("UPDATE steps SET name='3' WHERE status='in_progress'")
        self.job = self.reserve("plan-review")
        self.request = self.job["request_id"]
        self.ids = dict(clientRequestId=self.request, taskId="task", childThreadId="child", childRunId="run")
        route = self.job["launch"]["target"]
        self.route = dict(route, executedModel=route["model"])
        self.foreign = dict(route, executedModel="foreign")

    def submit(self, status, host, observed):
        raw = dict(host=host, observed=observed, summary="stopped", metrics={"inputTokens": 12})
        with patch("sys.stdin", StringIO(json.dumps(raw))):
            return self.invoke(receipts.submit, request_id=self.request, status=status)

    def test_interrupted_foreign_execution_discard_is_replayable_without_credit(self):
        self.report(self.job, "running", self.ids, structured=True, summary=None)
        host = settled("interrupted", **self.ids)
        result = self.submit("failed", host, self.foreign)
        self.assertEqual(result["host_status"], "interrupted")
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["problems"], ["route mismatch"])
        self.assertNotIn("reviewer_v1", result)
        self.assertNotIn("provider_failure_v1", result)
        self.assertFalse(dispatch.outstanding(self.db, self.task))
        details = json.loads(self.db.execute("SELECT details FROM agents").fetchone()[0])
        self.assertEqual(details["disposition"], result["disposition"])
        self.assertTrue(details["metrics"]["conflict"])
        self.assertEqual(self.submit("failed", host, self.foreign), result)
        self.assertEqual(self.db.execute("SELECT count(*) FROM usage").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM events WHERE kind='agent_result'").fetchone()[0], 2)
        with self.assertRaises(ValueError):
            self.submit("failed", host, self.route)
        with self.assertRaises(ValueError):
            self.discard(self.job)

    def test_matching_cancelled_review_closes_without_success(self):
        host = settled("cancelled", **self.ids)
        result = self.submit("cancelled", host, self.route)
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(result["problems"], [])
        self.assertNotIn("reviewer_v1", result)
        self.assertFalse(dispatch.outstanding(self.db, self.task))
        self.assertEqual(self.submit("cancelled", host, self.route), result)

    def test_native_cancellation_preserves_status_despite_execution_drift(self):
        raw = settled("cancelled", **self.ids, **self.foreign, output="NEVER_STORE")
        with patch("sys.stdin", StringIO(json.dumps(raw))):
            result = self.invoke(receipts.submit, request_id=self.request, status="cancelled")
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(result["problems"], ["route mismatch"])
        self.assertFalse(dispatch.outstanding(self.db, self.task))
        self.assertNotIn("NEVER_STORE", "\n".join(self.db.iterdump()))

    def test_only_confirmed_review_stop_can_discard_foreign_execution(self):
        self.report(self.job, "running", self.ids)
        host = settled("cancelled", **self.ids)
        for key in self.ids:
            for modified in (dict(host, **{key: "wrong"}), {k: v for k, v in host.items() if k != key}):
                with self.subTest(key=key), self.assertRaises(ValueError):
                    self.submit("cancelled", modified, self.foreign)
        for extra in (dict(hasPendingChildRuns=True), dict(pendingApproval={}), dict(workState="working"),
                      dict(latestTerminalStatus="completed"), dict(changedFiles=["source"])):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                self.submit("cancelled", dict(host, **extra), self.foreign)
        for status, native in (("completed", "completed"), ("partial", "completed"), ("failed", "failed")):
            with self.subTest(status=status), self.assertRaises(ValueError):
                self.submit(status, settled(native, **self.ids), self.foreign)
        with self.assertRaises(ValueError):
            self.submit("cancelled", host, dict(self.foreign, model="other"))
        self.assertEqual(dispatch.outstanding(self.db, self.task)[0]["status"], "running")
        self.assertFalse(self.db.execute("SELECT 1 FROM usage").fetchone())

    def test_changed_inputs_still_require_manual_disposition(self):
        self.file.write_text("changed")
        host = settled("cancelled", **self.ids)
        result = self.submit("cancelled", host, self.foreign)
        self.assertIn("changed inputs", result["problems"])
        self.assertEqual(dispatch.outstanding(self.db, self.task)[0]["status"], "failed")
        self.discard(self.job)
        with self.assertRaises(ValueError):
            self.submit("cancelled", host, self.foreign)


class ReceiptTests(PipelineFixture):
    def test_missing_execution_evidence_rejects_work_but_keeps_reported_spend(self):
        raw = dict(host=self.host, summary="done", metrics={"inputTokens": 8})
        event = self.submit(raw, status=None)
        self.assertEqual(event["status"], "failed")
        self.assertIn("missing execution evidence", event["rejection_v1"])
        self.assertNotIn("provider_failure_v1", event)
        self.assertFalse(active_slots(self.db, self.task))
        self.assertEqual(tuple(self.db.execute("SELECT input_tokens,output_tokens,duration_s FROM usage").fetchone()),
                         (8, None, None))

    def test_native_confirmation_requires_exact_matching_identities_even_after_launch(self):
        self.submit(dict(self.ids, status="running"), "running")
        for key in ("clientRequestId", "taskId", "childThreadId", "childRunId"):
            for host in (dict(self.host, **{key: "foreign"}), {k: v for k, v in self.host.items() if k != key}):
                with self.subTest(key=key), self.assertRaises(ValueError):
                    self.submit(host, status=None)
                self.assertEqual(len(active_slots(self.db, self.task)), 1)
        event = self.submit(self.host, status=None)
        self.assertEqual(event["status"], "failed")
        self.assertIn("missing result", event["problems"])
        self.assertFalse(active_slots(self.db, self.task))
        self.assertEqual(len(change_blockers(self.db, self.task)), 1)
        self.assertEqual(self.submit(self.host, status=None), event)
        self.assertEqual(self.db.execute("SELECT attempt FROM work_items").fetchone()[0], 1)

    def test_invalid_result_data_cannot_enable_provider_fallback(self):
        host = settled("failed", **self.ids, failureKind="provider", latestTerminalStatus="failed", changedFiles=[])
        raw = dict(host=host, observed=dict(self.route, executedModel="foreign"),
                   metrics={"inputTokens": -1, "unexpected": "NEVER_STORE"})
        event = self.submit(raw, status=None)
        self.assertEqual(event["status"], "failed")
        self.assertNotIn("provider_failure_v1", event)
        self.assertIn("invalid measurements", event["problems"])
        self.assertNotIn("NEVER_STORE", "\n".join(self.db.iterdump()))
        self.assertFalse(active_slots(self.db, self.task))

    def setUp(self):
        super().setUp()
        self.first = self.run_task(thread_id="parent", environment_id="local")
        self.begin("4")
        self.job = self.reserve()
        self.request = self.job["request_id"]
        self.ids = dict(taskId="node:%252F%253A+%2F", childThreadId="thread:%252F+%25",
                        childRunId="run:%252525%2F", environmentId="local", clientRequestId=self.request)
        self.host = settled(**self.ids)
        self.route = self.job["launch"]["target"]
        self.path = self.home / ".t3/userdata/statev2.sqlite"
        mock = patch("pwd.getpwuid")
        mock.start().return_value.pw_dir = str(self.home)
        self.addCleanup(mock.stop)

    def submit(self, data, status="completed", **kwargs):
        with patch("sys.stdin", StringIO(json.dumps(data))):
            return self.invoke(receipts.submit, request_id=self.request, status=status, **kwargs)

    def test_legacy_launch_replay_cannot_switch_to_typed_and_revise_status(self):
        raw = dict(self.ids, status="running")

        def legacy(host):
            return self.invoke(dispatch.record, request_id=self.request, host=host, status="running")

        event = legacy(raw)
        self.assertEqual(legacy(raw), event)
        waiting = dict(raw, status="waiting")
        for host in (raw, waiting):
            with self.assertRaisesRegex(ValueError, "launch receipt format"):
                self.submit(host, "running")
        self.assertEqual(legacy(waiting), event)
        self.assertEqual(self.submit(dict(host=self.host, observed=self.route, summary="done"))["status"],
                         "completed")

    def test_typed_launch_rejects_identical_and_waiting_legacy_replays(self):
        raw = dict(self.ids, status="running")
        event = self.submit(raw, "running")
        saved = self.db.execute("SELECT details FROM agents").fetchone()[0]
        for host in (raw, dict(raw, status="waiting")):
            with self.subTest(status=host["status"]), self.assertRaisesRegex(ValueError, "launch receipt format"):
                self.invoke(dispatch.record, request_id=self.request, host=host, status="running")
            self.assertEqual(self.db.execute("SELECT details FROM agents").fetchone()[0], saved)
        self.assertEqual(self.submit(raw, "running"), event)

    def test_launch_settlement_replay_and_redaction(self):
        raw = dict(self.ids, status="running", result="NEVER_STORE", task="NEVER_STORE")
        self.assertNotEqual(unquote(raw["taskId"]), raw["taskId"])
        launch = self.submit(raw, "running")
        self.assertEqual(self.submit(raw, "running"), launch)
        with self.assertRaises(ValueError):
            self.submit(dict(raw, taskId=unquote(raw["taskId"])), "running")
        with self.assertRaises(ValueError):
            self.submit(dict(raw, status="waiting"), "running")
        for host in (dict(self.host, runId="other"), dict(self.host, hasPendingQuestion=True),
                     dict(self.host, latestTerminalRunId="other"), dict(self.host, threadId="alias"),
                     dict(self.host, pendingApproval={"body": "NEVER_STORE"})):
            with self.assertRaises(ValueError):
                self.submit(dict(host=host, observed=self.route, summary="checked"))
        for observed in (None, dict(self.route, options={}), dict(self.route, executedModel="other")):
            with self.assertRaises(ValueError):
                self.submit(dict(host=self.host, observed=observed, summary="checked"))
        final = dict(host=dict(self.host, output="NEVER_STORE"), observed=self.route,
                     summary="checked token=NEVER_STORE", metrics=dict(inputTokens=1, outputTokens=0))
        result = self.submit(final)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(self.submit(final), result)
        for key, value in (("summary", "other"), ("metrics", {"inputTokens": 0})):
            with self.assertRaises(ValueError):
                self.submit({**final, key: value})
        self.assertEqual(tuple(self.db.execute("SELECT t3_task_id,thread_id,t3_run_id FROM agents").fetchone()),
                         tuple(self.ids[k] for k in ("taskId", "childThreadId", "childRunId")))
        self.assertNotIn("NEVER_STORE", "\n".join(self.db.iterdump()))
        self.assertEqual(self.db.execute("SELECT count(*) FROM usage").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM events WHERE kind='agent_result'").fetchone()[0], 2)
        self.resume()
        with self.assertRaises(ValueError):
            self.submit(final)
        with self.assertRaises(ValueError):
            self.reserve()
        with self.assertRaises(ValueError):
            self.invoke(verification.accept, item_id=self.job["item_id"], reason="no verification")
        self.invoke(verification.verify)
        self.invoke(verification.accept, item_id=self.job["item_id"], reason="reverified")

    def legacy(self):
        # A pre-upgrade registry has no receipt digest and only sanitized dispatch events.
        self.db.execute("""UPDATE agents SET t3_task_id=?,thread_id=?,t3_run_id=?,environment_id='local',
                           status='running'""", tuple(unquote(self.ids[k]) for k in
                                                     ("taskId", "childThreadId", "childRunId")))
        self.path.parent.mkdir(parents=True)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("CREATE TABLE orchestration_v2_projection_turn_items(type,thread_id,payload_json)")
            db.execute("CREATE TABLE orchestration_v2_projection_nodes(kind,node_id,thread_id,run_id,status)")
            data = dict(toolName="t3-code-direct.delegate_task",
                        input=dict(clientRequestId=self.request, task="NEVER_STORE"), output=self.ids)
            db.execute("INSERT INTO orchestration_v2_projection_turn_items VALUES('dynamic_tool','parent',?)",
                       (json.dumps(data),))
            db.executemany("INSERT INTO orchestration_v2_projection_nodes VALUES(?,?,?,?,'completed')",
                           [("subagent", self.ids["taskId"], "parent", "parent-run"),
                            ("root_turn", "root", self.ids["childThreadId"], self.ids["childRunId"])])
            db.commit()
        self.registry.close()
        self.registry = Registry(self.product)
        self.db = self.registry.db

    def repair(self, host=None):
        with patch("sys.stdin", StringIO(json.dumps(host or self.host))):
            return self.invoke(receipts.repair, request_id=self.request, reason="native dispatch confirmed")

    def test_reconcile_preserves_active_registry_host_and_peer_wal_files(self):
        self.legacy()
        self.registry.projection_consent(True)
        args = cli.parser().parse_args(["--home", str(self.product), "reconcile", self.task,
                                       "--request-id", self.request])

        def files():
            return {p: p.read_bytes() for root in (self.product, self.path.parent)
                    for p in root.rglob("*") if p.is_file()}

        with closing(sqlite3.connect(self.path)) as host, closing(Registry(self.product, "WORK")) as peer:
            host.execute("PRAGMA journal_mode=WAL")
            host.execute("CREATE TABLE unrelated(value)")
            host.execute("INSERT INTO unrelated VALUES(1)")
            host.commit()
            peer.db.execute("INSERT INTO tasks(id) VALUES('AL-001')")
            before = files()
            for path in (self.registry.path, peer.path, self.path):
                for suffix in ("-wal", "-shm"):
                    self.assertTrue(before[path.with_name(path.name + suffix)])
            self.assertEqual(cli.execute(args)["proposed"]["thread_id"], self.ids["childThreadId"])
            self.assertEqual(files(), before)
            peer.db.execute("""INSERT INTO agents(id,task_id,request_id,thread_id)
                               VALUES('peer','AL-001','peer_request',?)""", (self.ids["childThreadId"],))
            before = files()
            with self.assertRaisesRegex(ValueError, "duplicate T3 identity"):
                cli.execute(args)
            self.assertEqual(files(), before)
        self.registry.close()
        before = files()
        with self.assertRaisesRegex(ValueError, "duplicate T3 identity"):
            cli.execute(args)
        self.assertEqual(files(), before)

    def test_repair_requires_current_local_projection_and_explicit_settlement(self):
        self.legacy()
        before = self.path.read_bytes()
        with self.assertRaises(ValueError):
            self.repair()
        self.registry.projection_consent(True)
        proposal = receipts.inspect(self.registry, self.task, request_id=self.request)
        for host in (dict(self.host, hasPendingChildRuns=True), dict(self.host, childRunId="foreign"),
                     dict(self.host, interactionMode="plan"),
                     dict(self.host, environmentId="foreign"), dict(self.host, clientRequestId="other")):
            with self.assertRaises(ValueError):
                self.repair(host)
        with patch("sys.stdin", StringIO(json.dumps(self.host))), self.assertRaisesRegex(ValueError, "stale"):
            receipts.repair(self.registry, self.task, "one", 2, request_id=self.request, reason="stale")
        event = self.repair()
        self.assertEqual(event["previous"], proposal["previous"])
        self.assertEqual(event["proposed"]["t3_task_id"], self.ids["taskId"])
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.db.execute("SELECT status FROM agents").fetchone()[0], "running")
        self.assertNotIn("NEVER_STORE", "\n".join(self.db.iterdump()))
        with self.assertRaises(ValueError):
            self.repair()
        self.assertEqual(self.submit(dict(host=self.host, observed=self.route, summary="checked"))["status"],
                         "completed")

    def test_ambiguous_foreign_reused_and_live_nodes_block(self):
        self.legacy()
        self.registry.projection_consent(True)
        items = "orchestration_v2_projection_turn_items"
        nodes = "orchestration_v2_projection_nodes"
        receipts.inspect(self.registry, self.task, request_id=self.request)
        before = self.path.read_bytes()
        for sql in (f"INSERT INTO {items} SELECT * FROM {items}", f"UPDATE {items} SET thread_id='foreign'",
                    f"INSERT INTO {nodes} SELECT * FROM {nodes}", f"UPDATE {nodes} SET status='running'",
                    f"UPDATE {nodes} SET run_id='other'", f"DELETE FROM {nodes}",
                    f"UPDATE {items} SET payload_json=json_set(payload_json,'$.input.clientRequestId','wrong')"):
            with closing(sqlite3.connect(self.path)) as db:
                db.execute(sql)
                db.commit()
            with self.subTest(sql=sql), self.assertRaises(ValueError):
                self.repair()
            self.path.write_bytes(before)
        self.db.execute("""INSERT INTO agents(id,task_id,request_id,status,t3_run_id)
                           VALUES('other','AL-001','other','completed',?)""", (self.ids["childRunId"],))
        with self.assertRaisesRegex(ValueError, "duplicate"):
            self.repair()
        self.assertFalse(self.db.execute("SELECT 1 FROM events WHERE kind='identity_repaired'").fetchone())

    def test_sibling_dispatch_cannot_reuse_run_under_any_native_alias(self):
        self.legacy()
        self.registry.projection_consent(True)
        for field in ("childRunId", "runId", "latestTerminalRunId"):
            sibling = dict(toolName="t3-code-direct.delegate_task", input=dict(clientRequestId="sibling"),
                           output={"taskId": "other", "childThreadId": "elsewhere", field: self.ids["childRunId"]})
            with closing(sqlite3.connect(self.path)) as db:
                db.execute("INSERT INTO orchestration_v2_projection_turn_items VALUES('dynamic_tool','peer',?)",
                           (json.dumps(sibling),))
                db.commit()
                with self.subTest(field=field), self.assertRaisesRegex(ValueError, "duplicate T3 dispatch"):
                    self.repair()
                db.execute("DELETE FROM orchestration_v2_projection_turn_items WHERE thread_id='peer'")
                db.commit()

    def test_repair_takes_one_peer_snapshot_per_inspection_or_binding(self):
        self.legacy()
        self.registry.projection_consent(True)
        self.db.execute("UPDATE agents SET environment_id=NULL")
        proof = dict(owner="one", run_id=self.first["run_id"], status="stopped", source="host stopped")
        job = dict(self.host, request_id=self.request, source="T3", repair_reason="escaped binding")
        with closing(Registry(self.product, "work")) as peer, patch.object(
                guidance, "_snapshot", wraps=guidance._snapshot) as snapshot:
            peer.db.execute("INSERT INTO tasks(id) VALUES('AL-001')")
            receipts.inspect(self.registry, self.task, request_id=self.request)
            self.assertEqual([c.args[0] for c in snapshot.call_args_list].count(peer.path), 1)
            snapshot.reset_mock()
            recovery.resume(self.registry, self.task, "two", 1, stopped=proof, jobs=[job])
            paths = [c.args[0] for c in snapshot.call_args_list]
            self.assertEqual(paths.count(peer.path), 1)
            self.assertEqual(paths.count(self.path), 1)
        self.assertEqual(self.db.execute("SELECT environment_id FROM agents").fetchone()[0], "local")

    def test_atomic_takeover_then_explicit_adoption(self):
        self.legacy()
        self.registry.projection_consent(True)
        proof = dict(owner="one", run_id=self.first["run_id"], status="stopped", source="host stopped")
        job = dict(self.host, request_id=self.request, source="T3", repair_reason="escaped binding")
        with self.assertRaises(ValueError):
            recovery.resume(self.registry, self.task, "two", 1, stopped=proof, jobs=[job, dict(job, request_id="x")])
        self.assertEqual(self.db.execute("SELECT t3_task_id FROM agents").fetchone()[0], unquote(job["taskId"]))
        with closing(sqlite3.connect(self.path)) as host, patch.object(
                guidance, "_wal_image", wraps=guidance._wal_image) as image:
            host.execute("PRAGMA journal_mode=WAL")
            host.execute("CREATE TABLE orchestration_v2_projection_provider_turns "
                         "(provider_turn_id, thread_id, started_at, completed_at, payload_json)")
            result = recovery.resume(self.registry, self.task, "two", 1, stopped=proof, jobs=[job])
            self.assertEqual(image.call_count, 1)
        self.assertEqual(result["next_action"], "adopt_or_discard")
        self.assertEqual(self.db.execute("SELECT generation FROM events WHERE kind='identity_repaired'").fetchone()[0], 2)
        self.assertEqual(self.db.execute("SELECT status FROM agents").fetchone()[0], "stopped")
        self.identity = self.task, "two", 2
        final = dict(host=self.host, observed=self.route, summary="checked")
        with self.assertRaises(ValueError):
            self.submit(final)
        self.assertEqual(self.submit(final, adopt=True), self.submit(final, adopt=True))
        self.assertEqual(self.db.execute("SELECT count(*) FROM agents").fetchone()[0], 1)
        self.assertIsNone(self.db.execute("SELECT accepted_at FROM work_items").fetchone()[0])

    def test_foreign_profile_binding_and_stale_generation_never_authorize_repair(self):
        self.legacy()
        self.registry.projection_consent(True)
        self.db.execute("UPDATE agents SET generation=2")
        with self.assertRaisesRegex(ValueError, "generation"):
            self.repair()
        self.db.execute("UPDATE agents SET generation=1")
        with closing(Registry(self.product, "WORK")) as peer:
            peer.db.execute("INSERT INTO tasks(id) VALUES('AL-001')")
            peer.db.execute("""INSERT INTO agents(id,task_id,request_id,thread_id)
                               VALUES('peer','AL-001','peer_request',?)""", (self.ids["childThreadId"],))
        with self.assertRaisesRegex(ValueError, "duplicate"):
            self.repair()
        self.assertNotIn("peer_request", "\n".join(self.db.iterdump()))

    def test_partial_identity_correction_keeps_unchanged_bindings(self):
        self.legacy()
        self.registry.projection_consent(True)
        self.db.execute("UPDATE agents SET t3_task_id=?", (self.ids["taskId"],))
        self.repair()
        self.assertEqual(self.submit(dict(host=self.host, observed=self.route, summary="checked"))["status"],
                         "completed")

    def test_conflicting_settlement_after_repair_and_foreign_observed_route(self):
        self.legacy()
        self.registry.projection_consent(True)
        with self.assertRaises(ValueError):
            self.repair(dict(host=self.host, observed=dict(self.route, model="other")))
        self.repair()
        with self.assertRaisesRegex(ValueError, "contradictory"):
            self.report(self.job, "failed", host=self.ids)
        self.assertFalse(self.db.execute("SELECT 1 FROM usage").fetchone())

    def test_racing_settlements_do_not_overwrite_the_first(self):
        from pipeline import dispatch
        original = dispatch._check_result

        def race(*args):
            with patch.object(dispatch, "_check_result", original):
                self.report(self.job, host=self.ids, metrics={"inputTokens": 2})
            return original(*args)

        with patch.object(dispatch, "_check_result", race), self.assertRaisesRegex(ValueError, "concurrent"):
            self.report(self.job, host=self.ids, metrics={"inputTokens": 1})
        self.assertEqual([r[0] for r in self.db.execute("SELECT input_tokens FROM usage")], [2])
