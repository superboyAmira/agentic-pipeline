"""Group policy, preflight and fenced reservation on disposable registries."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from threading import Barrier, Event
from unittest.mock import patch

from pipeline import batch, budgets, cli, dispatch, execution, guidance, lifecycle as life, recovery, routing, verification
from pipeline.registry import Registry
from tests.test_dispatch import PipelineFixture
from tests.test_integration import IsolatedFixture
from tests.test_t3 import capabilities, settled, task


GRAPH = task(1, "source") + task(2, "two") + task(3, "three", "1, 2")


def effects(number, path, lines):
    return task(number, path).replace("Depends on:", lines + "\nDepends on:")


class SubmissionTests(IsolatedFixture):
    def test_isolated_submission_resolves_config_once_and_rechecks_base(self):
        self.start()
        group = self.invoke(dispatch.reserve_group, preview=self.preview(), **self.options)
        with patch.object(dispatch.settings, "checked_config", wraps=dispatch.settings.checked_config) as config, \
                patch.object(life, "inspect_bound", wraps=life.inspect_bound) as inspect:
            self.invoke(dispatch.begin_submission, group_id=group["group_id"],
                        request_id=group["requests"][0]["request_id"])
        config.assert_called_once()
        inspect.assert_called_once()


class ExecutionTests(PipelineFixture):
    def start(self, plan=GRAPH, **kwargs):
        self.run_task("from-plan", plan=plan, **kwargs)
        self.decision("plan")
        self.begin("4")

    def options(self, **kwargs):
        return dict(dict(capabilities=capabilities(), host_workspace=self.root), **kwargs)

    def preview(self, **kwargs):
        return dispatch.preview_group(self.registry, self.task, **self.options(**kwargs))

    def claim(self, preview, **kwargs):
        return self.invoke(dispatch.reserve_group, preview=preview, **self.options(**kwargs))

    def collective(self, plan=GRAPH):
        self.start(plan, execution=dict(collective_acceptance=True))
        return self.claim(self.preview())

    def accept_group(self, group):
        return self.invoke(verification.accept_group, group_id=group["group_id"], reason="reviewed together")

    def submit(self, group):
        self.invoke(dispatch.submit_group, group_id=group["group_id"], submit=self.writer_ids)
        return group

    def test_fixer_cannot_start_planned_work_or_replace_aborted_group(self):
        self.start(execution=dict(strategy="shared", collective_acceptance=True))
        items = dispatch.ready(self.registry, self.task)
        for item in items:
            with self.assertRaisesRegex(ValueError, "prior implementation"):
                self.reserve("fixer", item["item_id"])
        group = self.submit(self.claim(self.preview()))
        first, second = group["requests"]
        self.assertEqual(self.finish_writer(first)["status"], "completed")
        self.assertEqual(self.finish_writer(second, "failed")["status"], "failed")
        self.discard(second)
        self.discard(first)
        for item in items:
            with self.assertRaisesRegex(ValueError, "prior implementation"):
                self.reserve("fixer", item["item_id"])
        self.assertEqual([m["attempt"] for m in self.preview()["members"]], [2, 2])

    def test_fixer_cannot_bypass_explicit_isolation(self):
        self.start(execution=dict(strategy="isolated"))
        with self.assertRaisesRegex(ValueError, "prior implementation"):
            self.reserve("fixer", dispatch.ready(self.registry, self.task)[0]["item_id"])
        self.assertFalse(self.db.execute("SELECT 1 FROM agents").fetchone())

    def test_auto_singleton_requires_group_through_cli_and_accepts_native_completion(self):
        self.start(task(1, "source"))
        item, = dispatch.ready(self.registry, self.task)
        args = cli.parser().parse_args(["--home", str(self.product), "dispatch", *self.flags,
                                        "--role", "implementer", "--item-id", item["item_id"],
                                        "--host-workspace", str(self.root), "--capabilities", json.dumps(capabilities())])
        with self.assertRaisesRegex(ValueError, "group reservation"):
            cli.execute(args)
        hint = guidance.next_action(self.registry, self.task)
        self.assertEqual(hint["next_action"], "preview-group")
        self.assertEqual(hint["brief"]["command"], "preview-group")
        group = self.submit(self.claim(self.preview()))
        writer, = group["requests"]
        self.assertEqual(writer["attempt"], 1)
        self.file.write_text("implemented\n")
        self.assertEqual(self.finish_writer(writer)["status"], "completed")
        self.assertTrue(self.invoke(verification.verify)["green"])
        self.assertTrue(self.accept_group(group)["accepted"])

    def test_auto_attribution_cannot_reserve_individual_peers(self):
        self.start()
        host = dict(capabilities(), canAttributeChangedFiles=True)
        for item in dispatch.ready(self.registry, self.task):
            with self.subTest(number=item["number"]), self.assertRaisesRegex(ValueError, "group reservation"):
                self.invoke(dispatch.reserve, role="implementer", item_id=item["item_id"], capabilities=host)
        self.assertFalse(self.db.execute("SELECT 1 FROM agents").fetchone())
        group = self.submit(self.claim(self.preview(capabilities=host), capabilities=host))
        self.assertEqual(group["mode"], "shared")
        for job in group["requests"]:
            with self.assertRaisesRegex(ValueError, "native"):
                self.report(job, host=dict(self.writer_ids(job), changedFiles=[]))
            self.assertEqual(self.finish_writer(job, changedFiles=[])["status"], "completed")
        self.assertTrue(self.invoke(verification.verify)["green"])
        first, second = group["requests"]
        self.assertFalse(self.invoke(verification.accept, item_id=first["item_id"], reason="first")["accepted"])
        self.assertFalse(self.db.execute("SELECT 1 FROM work_items WHERE accepted_at IS NOT NULL").fetchone())
        self.assertTrue(self.invoke(verification.accept, item_id=second["item_id"], reason="second")["accepted"])

    def test_existing_direct_reservation_can_settle_but_cannot_gain_new_peer(self):
        self.start()
        first, second = dispatch.ready(self.registry, self.task)
        host = dict(capabilities(), canAttributeChangedFiles=True)
        # Emulate a direct reservation from before the group requirement.
        previous = life.requirements(self.registry, self.task)
        del previous["execution"]
        with patch.object(life, "requirements", return_value=previous):
            job = self.invoke(dispatch.reserve, role="implementer", item_id=first["item_id"], capabilities=host)
        with self.assertRaisesRegex(ValueError, "group reservation"):
            self.invoke(dispatch.reserve, role="implementer", item_id=second["item_id"], capabilities=host)
        self.assertEqual(self.report(job)["status"], "completed")
        fix = self.reserve("fixer", job["item_id"])
        self.file.write_text("repaired\n")
        self.assertEqual(self.report(fix)["status"], "completed")
        self.assertTrue(self.invoke(verification.verify)["green"])
        self.invoke(verification.accept, item_id=job["item_id"], reason="reviewed")
        self.assertEqual([m["number"] for m in self.preview()["members"]], [2])

    def test_quick_implementer_still_uses_direct_dispatch(self):
        self.run_task("quick")
        self.begin("4")
        job = self.reserve()
        self.assertNotIn("execution_group_v1", job)
        self.assertEqual(self.report(job)["status"], "completed")

    def test_discarded_direct_implementation_is_not_a_repair(self):
        self.legacy_task("from-plan", plan=GRAPH)
        self.decision("plan")
        self.begin("4")
        self.assertEqual(guidance.next_action(self.registry, self.task)["next_action"], "dispatch")
        job = self.reserve()
        self.report(job, "partial")
        self.discard(job)
        with self.assertRaisesRegex(ValueError, "prior implementation"):
            self.reserve("fixer", job["item_id"])
        self.assertEqual(self.reserve()["attempt"], 2)

    def test_discarded_auto_singleton_requires_new_group(self):
        self.start(routes=dict(approved=True, source="approval",
                               roles={"implementer": dict(primary="astra", fallback="flash")}))
        job, = self.submit(self.claim(self.preview()))["requests"]
        self.finish_writer(job, "partial")
        self.discard(job)
        with self.assertRaisesRegex(ValueError, "prior implementation"):
            self.reserve("fixer", job["item_id"])
        with self.assertRaisesRegex(ValueError, "group reservation"):
            self.invoke(dispatch.reserve, role="implementer", item_id=job["item_id"], capabilities=capabilities(),
                        fallback_for=job["request_id"])
        self.assertEqual(self.claim(self.preview())["requests"][0]["attempt"], 2)

    def test_unsubmitted_or_incompletely_recovered_group_cannot_be_adopted(self):
        group = self.collective()
        first, second = group["requests"]
        self.invoke(dispatch.begin_submission, group_id=group["group_id"], request_id=first["request_id"])
        evidence = [settled(request_id=first["request_id"], source="native", taskId=self.writer_ids(first)["taskId"]),
                    settled(request_id=second["request_id"], source="native", **self.writer_ids(second))]
        self.assertEqual(self.resume(evidence)["next_action"], "discard")
        with self.assertRaisesRegex(ValueError, "missing completed"):
            self.finish_writer(first, adopt=True)
        with self.assertRaisesRegex(ValueError, "submission"):
            self.finish_writer(second, adopt=True)
        for job in group["requests"]:
            self.discard(job)
        self.assertEqual([m["attempt"] for m in self.preview()["members"]], [2, 2])

    def test_group_cancelled_after_typed_launch_needs_disposition_and_no_execution(self):
        self.start(execution=dict(strategy="sequential"))
        job, = self.submit(self.claim(self.preview()))["requests"]
        ids = self.writer_ids(job)
        request = job["request_id"]
        self.invoke(dispatch.record, request_id=request, host=dict(ids, status="cancel_requested"))
        event = self.invoke(dispatch.record, request_id=request, host=settled("cancelled", **ids))
        self.assertEqual(event["status"], "cancelled")
        with self.assertRaisesRegex(ValueError, "outstanding"):
            self.preview()
        self.discard(job)
        self.assertEqual(self.preview()["members"][0]["attempt"], 2)

    def test_group_requires_submission_and_native_completion_even_for_singleton(self):
        self.start(execution=dict(strategy="sequential"))
        group = self.claim(self.preview())
        job, = group["requests"]
        with self.assertRaisesRegex(ValueError, "submission"):
            self.finish_writer(job)
        with self.assertRaisesRegex(ValueError, "submission"):
            self.invoke(dispatch.record, request_id=job["request_id"], host=self.writer_ids(job),
                        structured=True, status="running")
        self.submit(group)
        with self.assertRaisesRegex(ValueError, "native"):
            self.report(job)
        with self.assertRaisesRegex(ValueError, "native"):
            self.report(job, host=self.writer_ids(job), structured=True)
        for field in self.writer_ids(job):
            host = self.writer_ids(job)
            del host[field]
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.report(job, host=host, settle=True)
        rejected = self.report(job, host=self.writer_ids(job), settle=True)
        self.assertIn("missing execution evidence", rejected["problems"])
        self.assertEqual(rejected["status"], "failed")
        self.discard(job)
        self.assertEqual(self.preview()["members"][0]["attempt"], 2)

    def test_shared_submission_cannot_be_borrowed_or_downgraded_to_direct_dispatch(self):
        group = self.collective()
        first, second = group["requests"]
        self.invoke(dispatch.begin_submission, group_id=group["group_id"], request_id=first["request_id"])
        with self.assertRaisesRegex(ValueError, "submission"):
            self.finish_writer(second)
        self.db.execute("""UPDATE agents SET details=json_remove(details,'$.execution_group_v1','$.writer_group')
            WHERE request_id=?""", (second["request_id"],))
        with self.assertRaisesRegex(ValueError, "group binding"):
            self.report(second)
        self.assertFalse(self.db.execute("SELECT 1 FROM events WHERE kind='agent_result'").fetchone())

    def test_shared_native_completion_after_lost_acknowledgement_still_checks_execution(self):
        group = self.collective()
        first, second = group["requests"]
        for job in (first, second):
            self.invoke(dispatch.begin_submission, group_id=group["group_id"], request_id=job["request_id"])
            if job == first:
                self.assertEqual(self.finish_writer(job)["status"], "completed")
        observed = dict(second["launch"]["target"], executedModel="foreign")
        result = self.report(second, host=self.writer_ids(second), settle=True, observed=observed)
        self.assertEqual(result["status"], "failed")
        self.assertIn("route mismatch", result["problems"])
        self.assertNotIn("executed_model", result)

    def test_shared_replay_and_acceptance_recheck_submission_and_settlement(self):
        group = self.submit(self.collective())
        first, second = group["requests"]
        with self.assertRaisesRegex(ValueError, "native"):
            self.report(first)
        result = self.finish_writer(first)
        self.assertEqual(self.finish_writer(first), result)
        self.assertEqual(self.finish_writer(second)["status"], "completed")
        self.assertTrue(self.invoke(verification.verify)["green"])
        request = first["request_id"]
        original = self.db.execute("SELECT details FROM agents WHERE request_id=?", (request,)).fetchone()[0]
        for path in ("$.settlement_v1", "$.observed.executedModel", "$.receipt_v1.settle"):
            with self.subTest(path=path):
                self.db.execute("UPDATE agents SET details=json_remove(details,?) WHERE request_id=?", (path, request))
                with self.assertRaises(ValueError):
                    self.finish_writer(first)
                with self.assertRaises(ValueError):
                    self.accept_group(group)
                self.db.execute("UPDATE agents SET details=? WHERE request_id=?", (original, request))
        self.db.execute("""INSERT INTO events(task_id,run_id,generation,kind,details)
            SELECT task_id,run_id,generation,kind,json_set(details,'$.group_id','other') FROM events
            WHERE kind='submission_started_v1' AND json_extract(details,'$.request_id')=?""", (request,))
        with self.assertRaisesRegex(ValueError, "submission"):
            self.finish_writer(first)
        with self.assertRaisesRegex(ValueError, "submission"):
            self.accept_group(group)

    def test_overlapping_writers_early_edit_reverse_results_and_atomic_acceptance(self):
        group = self.collective(task(1, "source") + task(2, "two") + task(3, "three") + task(4, "next", "1, 2, 3"))
        self.assertTrue(group["collective"])
        self.assertIn("unproven", group["attribution"])
        early, barrier = Event(), Barrier(4)
        finish = [Event() for _ in range(3)]
        futures = []

        def child(index, path):
            (self.root / path).write_text(f"writer {index}")
            if index == 0:
                early.set()
            barrier.wait(timeout=15)
            self.assertTrue(finish[index].wait(timeout=15))
            return index

        def submit(request):
            self.assertFalse(self.db.in_transaction)
            self.assertEqual(request["launch"]["mode"], "async")
            index = len(futures)
            if index:
                self.assertTrue(early.is_set())
            futures.append(pool.submit(child, index, request["files"][0]))
            if not index:
                self.assertTrue(early.wait(timeout=15))
            return dict(taskId=f"task-{index}", clientRequestId=request["request_id"])

        with ThreadPoolExecutor(max_workers=3) as pool:
            try:
                self.invoke(dispatch.submit_group, group_id=group["group_id"], submit=submit)
                self.assertEqual(len(futures), 3)
                barrier.wait(timeout=15)
                for index in (2, 1, 0):
                    with self.assertRaisesRegex(ValueError, "outstanding"):
                        self.invoke(verification.verify)
                    finish[index].set()
                    self.assertEqual(futures[index].result(timeout=15), index)
                    job = group["requests"][index]
                    target = job["launch"]["target"]
                    host = settled(taskId=f"task-{index}", clientRequestId=job["request_id"],
                                   childThreadId=f"thread-{index}", childRunId=f"run-{index}")
                    event = self.invoke(dispatch.record, request_id=job["request_id"], host=host,
                                        observed=dict(target, executedModel=target["model"]), summary="done")
                    self.assertEqual(event["status"], "completed")
                    self.assertEqual("group_result_v1" in event, index == 0)
                    self.assertNotIn("edit_v1", event)
            finally:
                for signal in finish:
                    signal.set()
        self.assertEqual([p for p, _ in event["group_result_v1"]["delta"]], ["source", "three", "two"])
        for agent in self.db.execute("SELECT details FROM agents"):
            self.assertNotIn("changed_files", json.loads(agent[0]))
        self.assertTrue(self.invoke(verification.verify)["green"])
        with self.assertRaisesRegex(ValueError, "parallel batch"):
            self.preview()
        accepted = self.accept_group(group)
        self.assertEqual(accepted["ready"], [4])
        items = self.db.execute("SELECT accepted_at,details FROM work_items WHERE status='accepted'").fetchall()
        self.assertEqual(len(items), 3)
        self.assertEqual(len({i[0] for i in items}), 1)
        self.assertEqual({json.loads(i[1])["verification_id"] for i in items}, {accepted["verification_id"]})
        self.assertEqual(self.preview()["members"][0]["number"], 4)

    def test_partial_submission_never_restarts_ambiguous_request(self):
        group = self.collective(task(1, "source") + task(2, "two") + task(3, "three"))
        sent = []

        def submit(request):
            sent.append(request["request_id"])
            if len(sent) == 2:
                raise ConnectionError("lost acknowledgement")
            return dict(taskId="one")

        with self.assertRaises(ConnectionError):
            self.invoke(dispatch.submit_group, group_id=group["group_id"], submit=submit)
        states = dispatch.submission_state(self.db, self.task, group["group_id"])
        self.assertEqual(list(states.values()), ["running", "ambiguous", "unsent"])
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            self.invoke(dispatch.submit_group, group_id=group["group_id"], submit=submit)
        for request_id in states:
            with self.assertRaisesRegex(ValueError, "ambiguous"):
                self.invoke(dispatch.begin_submission, group_id=group["group_id"], request_id=request_id)
        self.assertEqual(sent, list(states)[:2])
        self.resume([dict(request_id=request, source="host inspection",
                          **(dict(status="not_dispatched") if state == "unsent"
                             else dict(status="stopped", taskId="one" if state == "running" else "two")))
                     for request, state in states.items()])
        self.assertEqual(list(dispatch.submission_state(self.db, self.task, group["group_id"]).values()),
                         ["stopped", "stopped", "not_dispatched"])
        with self.assertRaisesRegex(ValueError, "outstanding"):
            self.invoke(verification.verify)

    def test_collective_scope_cannot_prove_neighbor_authorship(self):
        group = self.submit(self.collective())
        a, b = group["requests"]
        (self.root / "two").write_text("actually written by the first writer")
        self.assertEqual(self.finish_writer(a)["status"], "completed")
        result = self.finish_writer(b)
        self.assertIn("cannot be detected", result["attribution"])
        self.assertEqual(result["group_result_v1"]["delta"][0][0], "two")
        self.assertTrue(self.invoke(verification.verify)["green"])
        self.assertIn("unproven", self.accept_group(group)["attribution"])

    def test_collective_still_checks_native_neighbor_evidence(self):
        group = self.submit(self.collective())
        a, b = group["requests"]
        (self.root / "two").write_text("first writer")
        result = self.finish_writer(a, changedFiles=["two"])
        self.assertIn("invalid host file attribution", result["problems"])
        self.assertIn("incomplete writer batch", self.finish_writer(b)["problems"])
        with self.assertRaises(ValueError):
            self.accept_group(group)

    def test_attributed_group_rejects_peer_rewrite(self):
        self.start(execution=dict(collective_acceptance=True))
        host = dict(capabilities(), canAttributeChangedFiles=True)
        group = self.submit(self.claim(self.preview(capabilities=host), capabilities=host))
        self.assertFalse(group["collective"])
        a, b = group["requests"]
        self.file.write_text("one")
        self.assertEqual(self.finish_writer(a, changedFiles=["source"])["status"], "completed")
        self.file.write_text("overwritten by peer")
        self.assertIn("changed peer evidence", self.finish_writer(b, changedFiles=[])["problems"])
        self.assertEqual(self.file.read_text(), "overwritten by peer")
        with self.assertRaises(ValueError):
            self.invoke(verification.verify)

    def test_native_attribution_cannot_downgrade_to_collective_on_missing_receipt(self):
        self.start(execution=dict(collective_acceptance=True))
        host = dict(capabilities(), canAttributeChangedFiles=True)
        group = self.submit(self.claim(self.preview(capabilities=host), capabilities=host))
        first, second = group["requests"]
        self.assertIn("invalid host file attribution", self.finish_writer(first)["problems"])
        result = self.finish_writer(second, changedFiles=[])
        self.assertIn("incomplete writer batch", result["problems"])
        self.assertFalse(self.db.execute("SELECT 1 FROM events WHERE kind='accepted'").fetchone())

    def test_group_failure_and_outside_write_preserve_edits(self):
        group = self.submit(self.collective())
        first, second = group["requests"]
        self.file.write_text("partial")
        self.assertEqual(self.finish_writer(first, "partial")["status"], "partial")
        other = self.root / "foreign"
        other.write_text("unexplained")
        self.assertIn("outside scope", self.finish_writer(second)["problems"])
        with self.assertRaises(ValueError):
            self.invoke(verification.verify)
        with self.assertRaises(ValueError):
            self.accept_group(group)
        self.assertEqual((self.file.read_text(), other.read_text()), ("partial", "unexplained"))
        with self.assertRaisesRegex(ValueError, "outside group scope"):
            self.discard(first)
        self.assertFalse(self.db.execute("SELECT 1 FROM work_items WHERE accepted_at IS NOT NULL").fetchone())

    def test_disposition_only_retains_inspected_partial_work_and_retries_with_new_snapshot(self):
        group = self.submit(self.collective())
        first, second = group["requests"]
        self.file.write_text("inspected")
        self.finish_writer(first, "failed")
        with self.assertRaisesRegex(ValueError, "settle all"):
            self.discard(first)
        self.finish_writer(second)
        self.file.write_text("later")
        with self.assertRaisesRegex(ValueError, "after group settlement"):
            self.discard(first)
        self.file.write_text("inspected")
        for request in (first, second):
            self.assertIn("residual_v1", self.discard(request))
        retry = self.claim(self.preview())
        self.assertNotEqual(group["baseline"], retry["baseline"])
        self.assertNotEqual(group["group_id"], retry["group_id"])
        self.assertEqual(self.file.read_text(), "inspected")
        self.assertEqual([job["attempt"] for job in retry["requests"]], [2, 2])

    def test_takeover_of_collective_receipts_pins_recovered_tree_before_adoption(self):
        group = self.submit(self.collective())
        evidence = [settled(request_id=j["request_id"], source="native receipt", **self.writer_ids(j))
                    for j in group["requests"]]
        self.invoke(life.pause, reason="crash")
        self.file.write_text("recovered")
        current = life.inspect_bound(life.state(self.db, self.task))
        recovery.resume(self.registry, self.task, "two", 1, jobs=evidence,
                        changes=dict(fingerprint=current["fingerprint"], source="inspected working copy"))
        self.identity = (self.task, "two", 2)
        self.file.write_text("unexplained")
        with self.assertRaisesRegex(ValueError, "missing completed"):
            self.finish_writer(group["requests"][0], adopt=True)
        self.file.write_text("recovered")
        for job in group["requests"]:
            self.assertEqual(self.finish_writer(job, adopt=True)["status"], "completed")
        self.assertTrue(self.invoke(verification.verify)["green"])
        self.assertTrue(self.accept_group(group)["accepted"])

    def test_takeover_discard_pins_invalidated_peer_to_same_inspected_residual(self):
        group = self.submit(self.collective())
        first, second = group["requests"]
        self.file.write_text("first")
        self.assertEqual(self.finish_writer(first)["status"], "completed")
        self.invoke(life.pause, reason="crash")
        other = self.root / "two"
        other.write_text("unfinished")
        current = life.inspect_bound(life.state(self.db, self.task))
        proof = settled("failed", request_id=second["request_id"], source="inspected", **self.writer_ids(second))
        recovery.resume(self.registry, self.task, "two", 1, jobs=[proof],
                        changes=dict(fingerprint=current["fingerprint"], source="inspected working copy"))
        self.identity = (self.task, "two", 2)
        other.unlink()
        with self.assertRaisesRegex(ValueError, "after group settlement"):
            self.discard(second)
        other.write_text("unfinished")
        discarded = self.discard(second)
        self.assertEqual(discarded["invalidated"], [first["agent_id"]])
        other.write_text("drift")
        with self.assertRaisesRegex(ValueError, "after group settlement"):
            self.discard(first)
        other.unlink()  # Even the first writer's earlier settlement is stale now.
        with self.assertRaisesRegex(ValueError, "after group settlement"):
            self.discard(first)
        other.write_text("unfinished")
        self.assertEqual(self.discard(first)["residual_v1"], discarded["residual_v1"])
        self.assertEqual([m["attempt"] for m in self.preview()["members"]], [2, 2])

    def test_shared_takeover_discard_also_closes_peer_adoption(self):
        group = self.submit(self.collective())
        first, second = group["requests"]
        proofs = [settled(request_id=j["request_id"], source="native", **self.writer_ids(j))
                  for j in group["requests"]]
        self.assertEqual(self.resume(proofs)["next_action"], "adopt_or_discard")
        self.discard(second)
        self.assertEqual(guidance.next_action(self.registry, self.task)["next_action"], "discard")
        with self.assertRaisesRegex(ValueError, "missing completed"):
            self.finish_writer(first, adopt=True)
        self.discard(first)
        self.assertEqual([m["attempt"] for m in self.preview()["members"]], [2, 2])

    def takeover_last_writer(self, group, path="two"):
        last = group["requests"][-1]["request_id"]
        self.invoke(life.pause, reason="crash")
        other = self.root / path
        other.write_text("unfinished")
        current = life.inspect_bound(life.state(self.db, self.task))
        proof = settled("failed", request_id=last, source="inspected", **self.writer_ids(group["requests"][-1]))
        recovery.resume(self.registry, self.task, "two", 1, jobs=[proof],
                        changes=dict(fingerprint=current["fingerprint"], source="inspected working copy"))
        self.identity = (self.task, "two", 2)
        return other

    def test_takeover_discard_failed_peer_after_recovered_writer(self):
        group = self.submit(self.collective())
        first, second = group["requests"]
        self.file.write_text("first")
        self.finish_writer(first, "failed")
        other = self.takeover_last_writer(group)
        # Journal order remains authoritative even if the takeover clock went backwards.
        self.db.execute("UPDATE checkpoints SET created_at=0 WHERE status='resume'")
        other.unlink()
        with self.assertRaisesRegex(ValueError, "after group settlement"):
            self.discard(first)
        other.write_text("unfinished")
        pin = self.discard(second)["residual_v1"]
        other.unlink()
        with self.assertRaisesRegex(ValueError, "after group settlement"):
            self.discard(first)
        other.write_text("unfinished")
        self.assertEqual(self.discard(first)["residual_v1"], pin)
        self.assertEqual([m["attempt"] for m in self.preview()["members"]], [2, 2])

    def test_takeover_discard_partial_first_with_completed_and_recovered_peers(self):
        group = self.submit(self.collective(task(1, "source") + task(2, "two") + task(3, "three")))
        first, second, third = group["requests"]
        self.file.write_text("first")
        self.assertEqual(self.finish_writer(first, "partial")["status"], "partial")
        (self.root / "two").write_text("second")
        self.assertEqual(self.finish_writer(second)["status"], "completed")
        other = self.takeover_last_writer(group, "three")
        discarded = self.discard(first)
        self.assertEqual(discarded["invalidated"], [second["agent_id"]])
        for peer in (second, third):
            other.unlink()
            with self.assertRaisesRegex(ValueError, "after group settlement"):
                self.discard(peer)
            other.write_text("unfinished")
            self.assertEqual(self.discard(peer)["residual_v1"], discarded["residual_v1"])
        self.assertEqual([m["attempt"] for m in self.preview()["members"]], [2, 2, 2])

    def test_takeover_discard_pins_empty_residual_for_failed_peer(self):
        group = self.submit(self.collective())
        first, second = group["requests"]
        self.file.write_text("first")
        self.finish_writer(first, "failed")
        other = self.takeover_last_writer(group)
        other.unlink()
        self.file.write_text("base\n")
        pin = self.discard(second)["residual_v1"]
        self.assertEqual(pin["delta"], [])
        self.file.write_text("first")
        with self.assertRaisesRegex(ValueError, "after group settlement"):
            self.discard(first)
        other.write_text("unfinished")
        with self.assertRaisesRegex(ValueError, "after group settlement"):
            self.discard(first)
        other.unlink()
        self.file.write_text("base\n")
        self.assertEqual(self.discard(first)["residual_v1"], pin)

    def test_takeover_residual_requires_unambiguous_matching_checkpoint(self):
        group = self.submit(self.collective())
        first, _ = group["requests"]
        self.file.write_text("first")
        self.finish_writer(first, "failed")
        other = self.takeover_last_writer(group)
        other.unlink()
        stale = life.inspect_bound(life.state(self.db, self.task))["fingerprint"]
        self.db.execute("UPDATE checkpoints SET fingerprint=? WHERE status='resume'", (stale,))
        with self.assertRaisesRegex(ValueError, "after group settlement"):
            self.discard(first)
        other.write_text("unfinished")
        self.db.execute("""UPDATE checkpoints SET fingerprint=json_extract(details,'$.changes.fingerprint')
            WHERE status='resume'""")
        self.db.execute("""INSERT INTO checkpoints(id,task_id,run_id,generation,status,fingerprint,details)
            SELECT 'duplicate',task_id,run_id,generation,status,fingerprint,details
            FROM checkpoints WHERE status='resume'""")
        with self.assertRaisesRegex(ValueError, "after group settlement"):
            self.discard(first)
        self.db.execute("UPDATE checkpoints SET details='{}' WHERE status='resume'")
        with self.assertRaisesRegex(ValueError, "after group settlement"):
            self.discard(first)

    def sequential_repair(self):
        self.start(execution={"strategy": "sequential"})
        group = self.submit(self.claim(self.preview()))
        writer, = group["requests"]
        self.assertEqual(self.finish_writer(writer)["status"], "completed")
        return group, self.reserve("fixer", writer["item_id"])

    def test_group_repair_requires_native_terminal_evidence_and_rechecks_every_repair(self):
        group, fix = self.sequential_repair()
        self.file.write_text("first repair\n")
        with self.assertRaisesRegex(ValueError, "native"):
            self.report(fix, host=self.writer_ids(fix), structured=True)
        with self.assertRaisesRegex(ValueError, "identities"):
            self.report(fix, settle=True)
        request = fix["request_id"]
        self.db.execute("UPDATE agents SET details=json_remove(details,'$.fix_group') WHERE request_id=?", (request,))
        with self.assertRaisesRegex(ValueError, "group binding"):
            self.report(fix)
        self.db.execute("UPDATE agents SET details=json_set(details,'$.fix_group',?) WHERE request_id=?",
                        (group["group_id"], request))
        event = self.finish_writer(fix)
        self.assertEqual(event["status"], "completed")
        self.assertEqual(self.finish_writer(fix), event)
        later = self.reserve("fixer", fix["item_id"])
        self.file.write_text("second repair\n")
        self.assertEqual(self.finish_writer(later)["status"], "completed")
        self.assertTrue(self.invoke(verification.verify)["green"])
        original = self.db.execute("SELECT details FROM agents WHERE request_id=?", (request,)).fetchone()[0]
        for path in ("$.fix_group", "$.settlement_v1", "$.observed.executedModel", "$.receipt_v1.settle"):
            with self.subTest(path=path):
                self.db.execute("UPDATE agents SET details=json_remove(details,?) WHERE request_id=?", (path, request))
                with self.assertRaises(ValueError):
                    self.finish_writer(fix)
                with self.assertRaises(ValueError):
                    self.accept_group(group)
                self.db.execute("UPDATE agents SET details=? WHERE request_id=?", (original, request))
        self.db.execute("UPDATE agents SET attempt=1 WHERE request_id=?", (request,))
        with self.assertRaisesRegex(ValueError, "repair group binding"):
            self.accept_group(group)
        self.db.execute("UPDATE agents SET attempt=? WHERE request_id=?", (fix["attempt"], request))
        self.assertTrue(self.accept_group(group)["accepted"])

    def test_group_repair_rejection_and_cancellation_can_be_discarded(self):
        _, fix = self.sequential_repair()
        self.file.write_text("uncredited change\n")
        rejected = self.report(fix, host=self.writer_ids(fix), settle=True)
        self.assertEqual(rejected["status"], "failed")
        self.assertIn("missing execution evidence", rejected["rejection_v1"])
        self.assertIn("reconciled", self.discard(fix))
        retry = self.reserve("fixer", fix["item_id"])
        ids = self.writer_ids(retry)
        request = retry["request_id"]
        self.invoke(dispatch.record, request_id=request, host=dict(ids, status="cancel_requested"))
        result = self.invoke(dispatch.record, request_id=request, host=settled("cancelled", **ids))
        self.assertEqual(result["status"], "cancelled")
        self.discard(retry)
        with self.assertRaisesRegex(ValueError, "retry budget"):
            self.reserve("fixer", fix["item_id"])

    def test_group_repair_cannot_adopt_incomplete_recovery(self):
        _, fix = self.sequential_repair()
        proof = settled(request_id=fix["request_id"], source="native", taskId=self.writer_ids(fix)["taskId"])
        self.assertEqual(self.resume([proof])["next_action"], "discard")
        with self.assertRaisesRegex(ValueError, "missing completed"):
            self.finish_writer(fix, adopt=True)
        self.discard(fix)

    def test_group_repair_adoption_pins_recovered_tree_and_requires_native_credit(self):
        group, fix = self.sequential_repair()
        proof = settled(request_id=fix["request_id"], source="native", **self.writer_ids(fix))
        self.assertEqual(self.resume([proof])["next_action"], "adopt_or_discard")
        with self.assertRaisesRegex(ValueError, "native"):
            self.report(fix, adopt=True)
        self.file.write_text("unexplained")
        with self.assertRaisesRegex(ValueError, "missing completed"):
            self.finish_writer(fix, adopt=True)
        self.file.write_text("base\n")
        self.assertEqual(self.finish_writer(fix, adopt=True)["status"], "completed")
        self.assertTrue(self.invoke(verification.verify)["green"])
        self.assertTrue(self.accept_group(group)["accepted"])

    def test_group_failed_verification_separate_fix_and_late_drift(self):
        group = self.submit(self.collective())
        first, second = group["requests"]
        self.file.write_text("trailing whitespace  \n")
        for job in (second, first):
            self.assertEqual(self.finish_writer(job)["status"], "completed")
        self.assertFalse(self.invoke(verification.verify)["green"])
        with self.assertRaisesRegex(ValueError, "fresh full"):
            self.accept_group(group)
        fix = self.reserve("fixer", first["item_id"], ["source"])
        self.file.write_text("fixed\n")
        with self.assertRaisesRegex(ValueError, "native"):
            self.report(fix)
        self.assertEqual(self.finish_writer(fix)["status"], "completed")
        self.assertTrue(self.invoke(verification.verify)["green"])
        self.file.write_text("unexplained")
        with self.assertRaisesRegex(ValueError, "unattributed"):
            self.invoke(verification.verify)
        with self.assertRaisesRegex(ValueError, "unattributed"):
            self.accept_group(group)
        self.file.write_text("fixed\n")
        self.assertTrue(self.accept_group(group)["accepted"])

    def test_group_resume_requires_new_proof_and_acceptance_transaction_rolls_back(self):
        group = self.submit(self.collective())
        for job in group["requests"]:
            self.finish_writer(job)
        self.assertTrue(self.invoke(verification.verify)["green"])
        self.resume()
        with self.assertRaisesRegex(ValueError, "fresh full"):
            self.accept_group(group)
        self.assertTrue(self.invoke(verification.verify)["green"])
        original = verification._accept_item

        def crash(*args):
            if self.db.execute("SELECT 1 FROM work_items WHERE accepted_at IS NOT NULL").fetchone():
                raise KeyboardInterrupt
            original(*args)

        with patch.object(verification, "_accept_item", crash), self.assertRaises(KeyboardInterrupt):
            self.accept_group(group)
        self.assertFalse(self.db.in_transaction)
        self.assertFalse(self.db.execute("SELECT 1 FROM work_items WHERE accepted_at IS NOT NULL").fetchone())
        self.assertFalse(self.db.execute("SELECT 1 FROM events WHERE kind='accepted'").fetchone())
        self.assertTrue(self.accept_group(group)["accepted"])

    def test_sequential_reservation_excludes_all_concurrent_starts(self):
        self.start(execution={"strategy": "sequential"})
        host = dict(capabilities(), canAttributeChangedFiles=True)
        choice = self.preview(capabilities=host)
        request, = self.submit(self.claim(choice, capabilities=host))["requests"]
        with self.assertRaisesRegex(ValueError, "outstanding"):
            self.claim(choice, capabilities=host)
        second = dispatch.ready(self.registry, self.task)[1]
        with self.assertRaisesRegex(ValueError, "sequential policy"):
            self.invoke(dispatch.reserve, role="implementer", item_id=second["item_id"], capabilities=host)
        self.assertIn("invalid host file attribution", self.finish_writer(request)["problems"])

    def test_sequential_partial_repair_cannot_be_replaced_by_new_implementation(self):
        self.start(execution={"strategy": "sequential"})
        first, second = dispatch.ready(self.registry, self.task)
        group = self.submit(self.claim(self.preview()))
        writer, = group["requests"]
        self.file.write_text("initial")
        self.assertEqual(self.finish_writer(writer)["status"], "completed")
        fix = self.reserve("fixer", first["item_id"])
        self.file.write_text("partial")
        self.finish_writer(fix, "partial")
        self.discard(fix)
        hint = guidance.next_action(self.registry, self.task)
        self.assertEqual(hint["next_action"], "dispatch")
        brief = hint["brief"]
        self.assertEqual((brief["role"], brief["item_id"], brief["files"]), ("fixer", first["item_id"], ["source"]))
        with self.assertRaisesRegex(ValueError, "parallel batch"):
            self.preview()
        for item in (first, second):
            with self.assertRaisesRegex(ValueError, "parallel batch"):
                self.reserve(item=item["item_id"])
        retry = self.reserve("fixer", first["item_id"])
        self.assertEqual(retry["attempt"], 3)
        self.file.write_text("finished")
        self.assertEqual(self.finish_writer(retry)["status"], "completed")
        self.assertTrue(self.invoke(verification.verify)["green"])
        self.assertEqual(self.accept_group(group)["ready"], [2])
        self.assertEqual(self.preview()["members"][0]["item_id"], second["item_id"])

    def test_protected_paths_excluded_even_for_case_alias_or_build_resource(self):
        self.start(effects(1, "source", "- Resources: `generator:.llm`") + task(2, "two"),
                   execution={"collective_acceptance": True})
        with self.assertRaisesRegex(ValueError, "protected"):
            self.preview()
        first = dispatch.ready(self.registry, self.task)[0]
        for role in ("implementer", "fixer"):
            with self.subTest(role=role), self.assertRaisesRegex(ValueError, "protected"):
                self.reserve(role, first["item_id"], ["source"])
        self.assertFalse(self.db.execute("SELECT 1 FROM agents").fetchone())
        for strategy in ("auto", "shared", "sequential", "isolated"):
            plan = batch.planned(self.root, task(1, ".LLM/VERIFY.json") + task(2, "two"), set())
            items = [dict(id=n, position=n, attempt=0, status="pending", accepted_at=None) for n in (1, 2)]
            decision = execution.select(dict(strategy=strategy), plan, items, dict(capacity=2),
                                        attributed=True, isolated=True)
            with self.subTest(strategy=strategy), self.assertRaisesRegex(ValueError, "protected"):
                execution.protect(decision["members"], {".llm/verify.json"})

    def test_policy_validation_and_immutable_recovery(self):
        for value in ("auto", "shared", "isolated", "sequential"):
            self.assertEqual(execution.freeze({"strategy": value})["strategy"], value)
        for policy in ("auto", {"strategy": "other"}, {"strategy": None}, {"unknown": True},
                       {"version": True}, {"version": 2}, {"collective_acceptance": 1},
                       {"require_isolation": "false"}, {"strategy": "shared", "require_isolation": True}):
            with self.subTest(policy=policy), self.assertRaises(ValueError):
                self.run_task(execution=policy)
        self.assertFalse(self.db.execute("SELECT 1 FROM tasks").fetchone())
        self.start(execution=dict(strategy="isolated", require_isolation=True))
        policy = life.requirements(self.registry, self.task)["execution"]
        self.assertFalse(policy["collective_acceptance"])
        self.resume()
        self.assertEqual(life.requirements(self.registry, self.task)["execution"], policy)
        self.invoke(life.pause, reason="switch")
        self.db.execute("UPDATE tasks SET details=json_set(details,'$.execution.strategy','auto')")
        with self.assertRaisesRegex(ValueError, "digest"):
            recovery.resume(self.registry, self.task, "three", 2)

    def test_pre_digest_default_cannot_authorize_groups(self):
        original = life._record

        def legacy(registry, db, row, kind, details, current=None):
            if kind == "new":
                details = {"host_action": None}
            original(registry, db, row, kind, details, current)

        with patch.object(life, "_record", legacy):
            self.start()
        requirements = life.requirements(self.registry, self.task)
        self.assertFalse(requirements["verified"])
        self.assertIsNone(requirements["digest"])
        self.assertNotIn("execution", requirements)
        with self.assertRaisesRegex(ValueError, "strict single dispatch"):
            self.preview(capabilities=dict(capabilities(), canAttributeChangedFiles=True))
        for override in ({"strategy": "shared"}, {"collective_acceptance": True},
                         {"require_isolation": True}, {"version": True}):
            with self.subTest(override=override):
                policy = {**execution.freeze(), **override}
                self.db.execute("UPDATE tasks SET details=json_set(details,'$.execution',json(?)) WHERE id=?",
                                (json.dumps(policy), self.task))
                with self.assertRaises(ValueError):
                    life.requirements(self.registry, self.task)

    def legacy_task(self, mode="quick", **kwargs):
        original = life._record

        def old_creation(registry, db, row, kind, details, current=None):
            del row["details"]["execution"]
            db.execute("UPDATE tasks SET details=?", (json.dumps(row["details"]),))
            del details["execution"]
            details["requirements_digest"] = life._requirements(row["details"])[1]
            original(registry, db, row, kind, details, current)

        with patch.object(life, "_record", old_creation):
            self.run_task(mode, **kwargs)

    def test_legacy_profile_copy_remains_strict_and_resumable(self):
        self.legacy_task()
        self.begin("4")
        self.invoke(life.pause, reason="restart")
        with closing(Registry(self.home / "copy")) as copy:
            self.db.backup(copy.db)
            self.assertNotIn("execution", life.requirements(copy, self.task))
            recovery.resume(copy, self.task, "two", 1)
            item = dispatch.ready(copy, self.task)[0]
            result = dispatch.reserve(copy, self.task, "two", 2, role="implementer",
                                      item_id=item["item_id"], files=["source"], **self.options())
            self.assertEqual(result["launch"]["isolation"], "shared")
        self.assertEqual(life.state(self.db, self.task)["generation"], 1)
        self.assertFalse(self.db.execute("SELECT 1 FROM agents").fetchone())

    def historical_fixer(self):
        item = dispatch.ready(self.registry, self.task)[0]["item_id"]
        with self.assertRaisesRegex(ValueError, "prior implementation"):
            self.reserve("fixer", item)
        # Simulate the original reservation under the pre-upgrade rule only.
        with patch.object(dispatch, "require_implementation", return_value=1):
            fix = self.reserve("fixer", item)
        self.file.write_text("previously completed\n")
        self.assertEqual(self.report(fix)["status"], "completed")
        return item

    def test_verified_pre_policy_fixer_only_completion_requires_current_full_proof(self):
        self.legacy_task("from-plan", plan=GRAPH)
        self.decision("plan")
        self.begin("4")
        item = self.historical_fixer()
        self.assertTrue(self.invoke(verification.verify)["green"])
        self.resume()
        with self.assertRaisesRegex(ValueError, "prior implementation"):
            self.reserve("fixer", item)
        with self.assertRaisesRegex(ValueError, "fresh full"):
            self.invoke(verification.accept, item_id=item, reason="reviewed")
        self.assertTrue(self.invoke(verification.verify)["green"])
        self.assertEqual(guidance.next_action(self.registry, self.task)["next_action"], "accept")
        self.invoke(verification.accept, item_id=item, reason="reviewed")
        self.assertEqual([i["number"] for i in dispatch.ready(self.registry, self.task)], [2])

    def test_fixer_only_completion_cannot_bypass_new_or_stripped_policy(self):
        self.start()
        item = self.historical_fixer()
        self.assertTrue(self.invoke(verification.verify)["green"])
        with self.assertRaisesRegex(ValueError, "prior implementation"):
            self.invoke(verification.accept, item_id=item, reason="reviewed")
        self.db.execute("UPDATE tasks SET details=json_remove(details,'$.execution')")
        with self.assertRaisesRegex(ValueError, "digest"):
            self.invoke(verification.accept, item_id=item, reason="reviewed")

    def test_pre_digest_task_cannot_claim_historical_fixer_credit(self):
        original = life._record

        def legacy(registry, db, row, kind, details, current=None):
            original(registry, db, row, kind, {"host_action": None} if kind == "new" else details, current)

        with patch.object(life, "_record", legacy):
            self.start()
            item = self.historical_fixer()
            self.assertTrue(self.invoke(verification.verify)["green"])
        with self.assertRaisesRegex(ValueError, "prior implementation"):
            self.invoke(verification.accept, item_id=item, reason="reviewed")

    def test_graph_and_complete_group_intent(self):
        self.start(execution=dict(collective_acceptance=True), budgets={"max_tokens": 12})
        estimate = dict(inputTokens=4, outputTokens=2)
        preview = self.preview(estimate=estimate)
        self.assertEqual(preview["mode"], "shared")
        self.assertTrue(preview["collective"])
        self.assertEqual([i["number"] for i in preview["members"]], [1, 2])
        self.assertEqual(preview["deferred"], [dict(number=3, reason="dependency")])
        self.assertFalse(self.db.execute("SELECT 1 FROM agents").fetchone())
        group = self.claim(preview, estimate=estimate)
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(budgets.balance(self.db, self.task)["total"]["reserved"], 12)
        self.assertEqual(group["baseline"]["head"], self.git("rev-parse", "HEAD"))
        event = self.db.execute("SELECT * FROM events WHERE kind='execution_group_v1'").fetchone()
        self.assertEqual(json.loads(event["details"]), {k: v for k, v in group.items() if k != "requests"})
        self.assertEqual(event["generation"], 1)
        self.assertEqual(len({r["request_id"] for r in group["requests"]}), 2)
        jobs = self.db.execute("SELECT * FROM agents ORDER BY rowid").fetchall()
        routes = life.requirements(self.registry, self.task)["routing_v1"]
        for job, request in zip(jobs, group["requests"], strict=True):
            details = json.loads(job["details"])
            self.assertEqual(details["before"], dispatch._tree(self.root))
            self.assertEqual(details["execution_group_v1"], group["group_id"])
            self.assertEqual(job["request_id"], request["launch"]["clientRequestId"])
            self.assertEqual(job["status"], "dispatch_pending")
            routing.validate_job(self.db, job, details, routes)
        self.resume([dict(request_id=j["request_id"], status="not_dispatched", source="checked") for j in jobs])
        self.assertEqual(self.db.execute("SELECT details FROM events WHERE kind='execution_group_v1'").fetchone()[0],
                         event["details"])
        with self.assertRaisesRegex(ValueError, "outstanding"):
            self.preview(estimate=estimate)

    def test_default_conservative_and_explicit_attribution(self):
        self.start()
        choice = self.preview()
        self.assertEqual(choice["policy"], execution.freeze())
        self.assertEqual(choice["mode"], "sequential")
        self.assertIn("no safe", choice["reason"])
        self.assertEqual(self.preview(capabilities=dict(capabilities(), canAttributeChangedFiles=1)), choice)
        host = dict(capabilities(), canAttributeChangedFiles=True)
        self.assertEqual(self.preview(capabilities=host)["mode"], "shared")
        with self.assertRaisesRegex(ValueError, "stale"):
            self.claim(choice, capabilities=host)
        self.assertFalse(self.db.execute("SELECT 1 FROM agents").fetchone())

    def test_downstream_becomes_sequential_only_after_both_acceptances(self):
        self.start(execution=dict(strategy="shared"))
        host = dict(capabilities(), canAttributeChangedFiles=True)
        choice = self.preview(capabilities=host)
        jobs = self.submit(self.claim(choice, capabilities=host))["requests"]
        self.file.write_text("first")
        (self.root / "two").write_text("second")
        for job in jobs:
            self.assertEqual(self.finish_writer(job, changedFiles=job["files"])["status"], "completed")
        self.assertTrue(self.invoke(verification.verify)["green"])
        for job in jobs:
            with self.assertRaisesRegex(ValueError, "accept completed parallel batch"):
                self.preview()
            result = self.invoke(verification.accept, item_id=job["item_id"], reason="verified")
            if job == jobs[0]:
                self.assertFalse(result["accepted"])
                self.assertFalse(self.db.execute("SELECT 1 FROM work_items WHERE accepted_at IS NOT NULL").fetchone())
        choice = self.preview()
        self.assertEqual(choice["mode"], "sequential")
        self.assertEqual([m["number"] for m in choice["members"]], [3])
        self.assertTrue(choice["baseline"]["dirty"])

    def test_item_decisions_are_distinct_and_bound_to_one_verification(self):
        group = self.submit(self.collective())
        first, second = group["requests"]
        for job in (first, second):
            self.finish_writer(job)
        old = self.invoke(verification.verify)["verification_id"]
        for _ in range(2):
            decision = self.invoke(verification.accept, item_id=first["item_id"], reason="first")
            self.assertFalse(decision["accepted"])
            self.assertEqual(decision["verification_id"], old)
        current = self.invoke(verification.verify)["verification_id"]
        self.assertNotEqual(old, current)
        decision = self.invoke(verification.accept, item_id=second["item_id"], reason="second")
        self.assertFalse(decision["accepted"])
        self.assertFalse(self.db.execute("SELECT 1 FROM work_items WHERE accepted_at IS NOT NULL").fetchone())
        accepted = self.invoke(verification.accept, item_id=first["item_id"], reason="rechecked")
        self.assertTrue(accepted["accepted"])
        self.assertEqual(accepted["verification_id"], current)
        self.assertEqual(accepted["ready"], [3])

    def test_required_isolation_cannot_be_bypassed_by_host_attribution(self):
        self.start(execution=dict(require_isolation=True, collective_acceptance=True))
        host = dict(capabilities(), canAttributeChangedFiles=True)
        self.assertEqual(self.preview(capabilities=host)["mode"], "sequential")
        first, second = dispatch.ready(self.registry, self.task)
        with self.assertRaisesRegex(ValueError, "group reservation"):
            self.invoke(dispatch.reserve, item_id=first["item_id"], role="implementer", capabilities=host)
        self.claim(self.preview(capabilities=host), capabilities=host)
        with self.assertRaisesRegex(ValueError, "isolation requires group reservation"):
            self.invoke(dispatch.reserve, item_id=second["item_id"], role="implementer", capabilities=host)

    def test_explicit_shared_cannot_fall_back_or_bypass_reservation(self):
        self.start(execution={"strategy": "shared"})
        with self.assertRaisesRegex(ValueError, "shared unavailable"):
            self.preview()
        with self.assertRaisesRegex(ValueError, "group reservation"):
            self.reserve(item=dispatch.ready(self.registry, self.task)[0]["item_id"])
        self.assertFalse(self.db.execute("SELECT 1 FROM agents").fetchone())

    def test_isolated_requires_clean_confirmed_base(self):
        self.start(execution={"strategy": "isolated"})
        evidence = dict(source="native-probe", head=self.git("rev-parse", "HEAD"))
        with self.assertRaisesRegex(ValueError, "isolated unavailable"):
            self.preview()
        with self.assertRaisesRegex(ValueError, "stale worktree"):
            self.preview(worktree=dict(evidence, head="wrong"))
        self.file.write_text("dirty")
        with self.assertRaisesRegex(ValueError, "isolated unavailable"):
            self.preview(worktree=evidence)
        self.file.write_text("base\n")
        preview = self.preview(worktree=evidence)
        self.assertEqual(preview["mode"], "isolated")
        group = self.claim(preview, worktree=evidence)
        self.assertEqual([r["launch"]["isolation"] for r in group["requests"]], ["worktree"] * 2)
        with self.assertRaisesRegex(ValueError, "missing native support"):
            self.invoke(dispatch.begin_submission, group_id=group["group_id"],
                        request_id=group["requests"][0]["request_id"])
        self.assertFalse(self.db.execute("SELECT 1 FROM events WHERE kind='submission_started_v1'").fetchone())

    def test_begin_submission_rejects_shared_drift_before_first_send(self):
        group = self.collective()
        self.file.write_text("drift")
        with self.assertRaisesRegex(ValueError, "changed group baseline"):
            self.invoke(dispatch.begin_submission, group_id=group["group_id"],
                        request_id=group["requests"][0]["request_id"])
        self.assertEqual(set(dispatch.submission_state(self.db, self.task, group["group_id"]).values()), {"unsent"})

    def test_dependency_barrier_for_explicit_parallel(self):
        self.start(task(1, "source") + task(2, "two", "1"), execution={"strategy": "isolated"})
        preview = self.preview()
        self.assertEqual((preview["mode"], preview["reason"]), ("sequential", "dependency"))
        with self.assertRaisesRegex(ValueError, "group reservation"):
            self.invoke(dispatch.reserve, role="implementer", item_id=preview["members"][0]["item_id"],
                        capabilities=capabilities())
        group = self.claim(preview)
        self.assertEqual(len(group["requests"]), 1)
        self.assertEqual(group["requests"][0]["launch"]["isolation"], "shared")

    def test_checked_section_preserves_the_acceptance_boundary(self):
        self.start(task(1, "source") + task(2, "two", done=True) + task(3, "three"),
                   execution=dict(collective_acceptance=True))
        choice = self.preview()
        self.assertEqual([item["number"] for item in choice["members"]], [1])
        self.assertEqual(choice["deferred"], [dict(number=3, reason="serial or group boundary")])

    def test_explicit_singleton_after_uncommitted_integration(self):
        self.start(task(1, "source"), execution={"strategy": "shared"})
        self.file.write_text("integration")
        self.assertEqual(self.preview()["mode"], "sequential")
        with self.assertRaisesRegex(ValueError, "group reservation"):
            self.reserve()

    def test_explicit_sequential_keeps_one_even_with_attribution(self):
        self.start(execution={"strategy": "sequential"})
        host = dict(capabilities(), canAttributeChangedFiles=True)
        choice = self.preview(capabilities=host)
        self.assertEqual(len(choice["members"]), 1)
        self.assertEqual(choice["reason"], "sequential policy")
        with self.assertRaisesRegex(ValueError, "group reservation"):
            self.invoke(dispatch.reserve, role="implementer", item_id=choice["members"][0]["item_id"],
                        capabilities=host)
        second = dispatch.ready(self.registry, self.task)[1]
        with self.assertRaisesRegex(ValueError, "sequential policy"):
            self.reserve(item=second["item_id"])

    def test_effective_conflicts_and_common_reads(self):
        cases = [
            (task(1, "pkg/item"), task(2, "PKG/Item"), "write conflict"),
            (task(1, "pkg"), task(2, "pkg/sub"), "write conflict"),
            (effects(1, "a", "- Read: `pkg`"), task(2, "pkg/sub"), "read/write conflict"),
            (effects(1, "a", "- Resources: `build:dist`"), task(2, "dist/out"), "write conflict"),
            (effects(1, "a", "- Resources: `lock:pkg.lock`"), task(2, "pkg.lock"), "write conflict"),
            (effects(1, "a", "- Resources: `generator:gen`"), task(2, "gen/out"), "write conflict"),
        ]
        for resource in ("port:8888", "db:cache", "device"):
            line = f"- Resources: `{resource}`"
            cases.append((effects(1, "a", line), effects(2, "b", line.upper()), "exclusive resource"))
        for first, second, reason in cases:
            with self.subTest(reason=reason):
                plan = batch.planned(self.root, first + second, set())
                self.assertEqual(batch.overlap(*plan), reason)
                self.assertEqual(len(batch.select(self.root, first + second)), 1)
                items = [dict(id=n, position=n, attempt=0, status="pending", accepted_at=None) for n in (1, 2)]
                for strategy in ("auto", "shared", "sequential", "isolated"):
                    selected = execution.select(dict(strategy=strategy), plan, items, dict(capacity=2),
                                                attributed=True, isolated=True)
                    self.assertEqual(selected["mode"], "sequential")
                    self.assertEqual([m["number"] for m in selected["members"]], [1])
        self.start(effects(1, "a", "- Read: `source`") + effects(2, "b", "- Read: `source`"),
                   execution=dict(collective_acceptance=True))
        choice = self.preview()
        self.assertEqual(choice["mode"], "shared")
        self.assertEqual(choice["members"][0]["files"], ["a"])
        self.assertEqual(choice["members"][0]["reads"], ["source"])

    def test_invalid_later_effects_and_dependencies_fail_before_reservation(self):
        self.run_task("from-plan", plan=task(1, "a") + task(2, "b", "3"))
        self.decision("plan")
        (self.root / "link").symlink_to(self.file)
        os.link(self.file, self.root / "hard")
        for line in ("- Read: `link`", "- Read: `hard`", "- Read: `../x`", "- Read: unquoted",
                     "- Resources: `port:65536`", "- Resources: `build:../x`", "- Modify: `B`"):
            with self.subTest(line=line), self.assertRaises(ValueError):
                batch.planned(self.root, task(1, "a") + effects(2, "b", line), set())
        with self.assertRaisesRegex(ValueError, "dependencies"):
            self.begin("4")
        self.assertFalse(self.db.execute("SELECT 1 FROM agents").fetchone())

    def test_parallel_and_agent_capacity_and_no_late_join(self):
        plan = "".join(task(n, str(n)) for n in range(1, 5))
        self.start(plan, budgets={"max_agents": 5, "max_parallel": 5})
        host = dict(capabilities(), canAttributeChangedFiles=True)
        choice = self.preview(capabilities=host)
        self.assertEqual(choice["budget"]["capacity"], 3)
        self.assertEqual(len(choice["members"]), 3)
        self.assertEqual(choice["deferred"], [dict(number=4, reason="group capacity")])
        self.claim(choice, capabilities=host)
        with self.assertRaisesRegex(ValueError, "outstanding"):
            self.claim(choice, capabilities=host)

    def test_writer_limit_with_excess_capacity_and_isolated_integration(self):
        plan = batch.planned(self.root, "".join(task(n, str(n)) for n in range(1, 5)), set())
        items = [dict(id=n, position=n, attempt=0, status="pending", accepted_at=None) for n in range(1, 5)]
        choice = execution.select(None, plan, items, dict(capacity=4), isolated=True)
        self.assertEqual([m["number"] for m in choice["members"]], [1, 2, 3])
        execution.isolated_order(choice["members"])
        for invalid in (plan[:1], plan):
            with self.assertRaisesRegex(ValueError, "invalid integration order"):
                execution.isolated_order(invalid)

    def test_strict_writer_cannot_join_closed_group(self):
        self.start()
        choice = self.preview()
        self.claim(choice)
        second = dispatch.ready(self.registry, self.task)[1]
        with self.assertRaisesRegex(ValueError, "cannot join"):
            self.invoke(dispatch.reserve, item_id=second["item_id"], role="implementer",
                        capabilities=dict(capabilities(), canAttributeChangedFiles=True))

    def test_explicit_parallel_requires_funded_group(self):
        self.start(execution=dict(strategy="shared", collective_acceptance=True), budgets={"max_agents": 1})
        with self.assertRaisesRegex(ValueError, "budget"):
            self.preview()

    def test_slot_and_retry_limits(self):
        self.start(budgets=dict(max_parallel=1, max_retries=0), execution=dict(collective_acceptance=True))
        choice = self.preview()
        self.assertEqual(choice["mode"], "sequential")
        self.assertIn("budget", choice["reason"])
        job, = self.submit(self.claim(choice))["requests"]
        self.finish_writer(job, "failed")
        self.discard(job)
        with self.assertRaisesRegex(ValueError, "retry budget"):
            self.preview()

    def test_unavailable_route_and_unknown_budget(self):
        self.start(budgets={"max_tokens": 100}, thread_id="parent")
        with self.assertRaisesRegex(ValueError, "unknown total"):
            self.preview()
        with self.assertRaisesRegex(ValueError, "missing or ambiguous"):
            self.preview(capabilities=dict(capabilities(), providers=[]))
        self.assertFalse(self.db.execute("SELECT 1 FROM agents").fetchone())

    def test_stale_tree_index_and_attempts(self):
        self.start()
        choice = self.preview()
        self.file.write_text("new contents")
        with self.assertRaisesRegex(ValueError, "stale"):
            self.claim(choice)
        choice = self.preview()
        self.git("add", "source")
        with self.assertRaisesRegex(ValueError, "stale"):
            self.claim(choice)
        choice = self.preview()
        self.db.execute("UPDATE work_items SET attempt=1 WHERE position=1")
        with self.assertRaisesRegex(ValueError, "stale"):
            self.claim(choice)
        self.assertFalse(self.db.execute("SELECT 1 FROM agents").fetchone())

    def test_mid_group_failure_rolls_back_every_intent(self):
        self.start(execution=dict(collective_acceptance=True))
        choice = self.preview()
        original = dispatch._insert

        def fail_second(db, row, step, info, details, attempts):
            if db.execute("SELECT 1 FROM agents").fetchone():
                raise ValueError("interrupted reservation")
            original(db, row, step, info, details, attempts)

        with patch.object(dispatch, "_insert", fail_second), self.assertRaisesRegex(ValueError, "interrupted"):
            self.claim(choice)
        self.assertFalse(self.db.execute("SELECT 1 FROM agents").fetchone())
        self.assertFalse(self.db.execute("SELECT 1 FROM work_items WHERE attempt!=0").fetchone())
        self.assertFalse(self.db.execute("SELECT 1 FROM events WHERE kind IN ('dispatch_pending','execution_group_v1')").fetchone())
        self.assertEqual(choice, self.preview())

    def test_competing_parents_and_expired_preview(self):
        self.start(execution=dict(collective_acceptance=True))
        stale = self.preview()
        self.resume()
        with self.assertRaisesRegex(ValueError, "stale"):
            self.claim(stale)
        preview = self.preview()
        barrier = Barrier(2)

        def claim(_):
            with closing(Registry(self.product)) as registry:
                barrier.wait(timeout=15)
                try:
                    return dispatch.reserve_group(registry, *self.identity, preview=preview, **self.options())
                except ValueError:
                    return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(claim, range(2)))
        self.assertEqual(sum(r is not None for r in results), 1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM agents").fetchone()[0], 2)
        self.assertEqual(self.db.execute("SELECT count(*) FROM events WHERE kind='execution_group_v1'").fetchone()[0], 1)
