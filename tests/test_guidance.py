"""No host, registry or source mutations while asking for continuation hints."""
from contextlib import closing
import json
import sqlite3
import struct
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from pipeline import budgets, cli, dispatch, guidance, lifecycle as life, t3, verification
from tests.legacy_execution import start_legacy
from tests.test_dispatch import PipelineFixture
from tests.test_t3 import capabilities, settled, task


class ContextTests(unittest.TestCase):
    def test_boundaries_and_untrusted_data(self):
        sample = dict(consent=True, source="t3", model=t3._ASTRA[1], window=1000,
                      used=900, session="parent", at=999)
        for used, message in ((599, "continue"), (600, "summarize_progress"),
                              (750, "prepare_checkpoint"), (850, "checkpoint_now"),
                              (900, "checkpoint_before_compaction")):
            result = guidance.occupancy(dict(sample, used=used), "parent", 1000, 1000)
            self.assertEqual(result, dict(percent=used//10, guidance=message))
        for changes in (dict(consent=1), dict(source="spend"), dict(model="other"), dict(window=10),
                        dict(used=True), dict(used=-1), dict(used=1001), dict(at=939), dict(at=1001),
                        dict(session="old"), dict(at=float("nan")), dict(extra="data")):
            with self.subTest(changes=changes):
                self.assertIsNone(guidance.occupancy({**sample, **changes}, "parent", 1000, 1000)["percent"])
        self.assertIsNone(guidance.occupancy(sample, None, 1000, 1000)["percent"])
        self.assertIsNone(guidance.occupancy(sample, "parent", None, 1000)["percent"])


class GuidanceTests(PipelineFixture):
    def test_review_permission_requires_cancel_ack_and_native_termination(self):
        self.run_task("review-only")
        self.file.write_text("private review target")
        self.invoke(verification.verify)
        self.begin("5")
        self.invoke(verification.review_index)
        hint = self.query()
        self.assertEqual(hint["brief"]["review_packet_v1"]["tools"], [])
        self.assertNotIn("private review target", json.dumps(hint))
        for status in ("cancelled", "completed"):
            job = self.reserve("testing")
            request_id = job["request_id"]
            ids = dict(taskId=status, childThreadId="child-" + status, childRunId="run-" + status,
                       clientRequestId=request_id)
            self.report(job, "running", ids, structured=True, summary=None)
            waiting = dict(ids, status="waiting", pendingApproval={"command": "git diff NEVER_STORE"})
            for _ in range(2):
                event = self.invoke(dispatch.record, request_id=request_id, host=waiting)
                self.assertEqual(event["next_action"], "task_cancel")
                self.assertEqual(self.query()["next_action"], "task_cancel")
            self.assertNotIn("NEVER_STORE", "\n".join(self.db.iterdump()))
            self.assertEqual(self.db.execute("SELECT count(*) FROM events WHERE kind='review_permission_v1'"
                                             " AND json_extract(details,'$.request_id')=?", (request_id,)).fetchone()[0], 1)
            self.invoke(dispatch.record, request_id=request_id, host=dict(taskId=status, status="cancel_requested"))
            self.assertEqual(self.query()["next_action"], "reconcile")
            self.assertEqual(len(dispatch.outstanding(self.db, self.task)), 1)
            with self.assertRaisesRegex(ValueError, "unsettled"):
                self.invoke(dispatch.record, request_id=request_id, host=settled(status, **ids, hasPendingApproval=True))
            target = job["launch"]["target"]
            result = self.invoke(dispatch.record, request_id=request_id, host=settled(status, **ids),
                                 observed=dict(target, executedModel=target["model"]), metrics={"inputTokens": 7},
                                 summary=json.dumps(dict(json.loads(job["launch"]["task"])["reply"], summary="OK")))
            self.assertNotIn("reviewer_v1", result)
            if status == "completed":
                self.assertEqual(result["status"], "partial")
                self.assertIn("incomplete_review", self.query()["coverage"])
                self.discard(job)
            else:
                self.assertEqual(result["status"], "cancelled")
                self.assertIn("disposition", result)
            self.assertFalse(dispatch.outstanding(self.db, self.task))
            self.assertEqual(self.query()["coverage"]["reviewed"], [])
        self.assertEqual(self.db.execute("SELECT sum(input_tokens) FROM usage").fetchone()[0], 14)

    def settled_legacy_nonprefix(self):
        start_legacy(self, "from-plan", plan=task(1, "source")+task(2, "two")+task(3, "three"))
        self.decision("plan")
        self.begin("4")
        first, second, third = [i["item_id"] for i in dispatch.ready(self.registry, self.task)]
        catalog = dict(capabilities(), canAttributeChangedFiles=True)
        jobs = [self.invoke(dispatch.reserve, role="implementer", item_id=item, capabilities=catalog)
                for item in (second, third)]
        for job, path in zip(jobs, ("two", "three")):
            (self.root / path).write_text("new")
            self.report(job, host=dict(taskId=job["request_id"], changedFiles=[path]))
        self.assertEqual(self.query()["next_action"], "verify")
        self.invoke(verification.verify)
        return first, second, third

    def test_settled_nonprefix_parallel_members_are_accepted_before_first_pending_item(self):
        first, second, third = self.settled_legacy_nonprefix()
        for item in (second, third):
            hint = self.query()
            self.assertEqual((hint["next_action"], hint["item_id"]), ("accept", item))
            with self.assertRaisesRegex(ValueError, "parallel batch"):
                self.reserve(item=first)
            self.invoke(verification.accept, item_id=item, reason="checked")
        self.assertEqual(self.query()["brief"]["item_id"], first)
        self.assertEqual(self.reserve(item=first)["item_id"], first)

    def test_discarded_legacy_parallel_fix_after_peer_acceptance(self):
        _, second, third = self.settled_legacy_nonprefix()
        self.invoke(verification.accept, item_id=second, reason="checked")
        self.check_discarded_fix(third, self.report)

    def test_discarded_parallel_fix_recommends_reservable_fixer_with_shared_retry_count(self):
        self.run_task("from-plan", plan=task(1, "two") + task(2, "three"))
        self.decision("plan")
        self.begin("4")
        first, second = self.launch_group(attributed=True)
        for job, path in ((first, "two"), (second, "three")):
            (self.root / path).write_text("new")
            self.assertEqual(self.finish_writer(job, changedFiles=[path])["status"], "completed")
        self.assertEqual(self.query()["next_action"], "verify")
        self.assertTrue(self.invoke(verification.verify)["green"])
        self.assertEqual(self.query()["next_action"], "accept-group")
        self.check_discarded_fix(second["item_id"], self.finish_writer)
        with self.assertRaisesRegex(ValueError, "parallel batch"):
            dispatch.preview_group(self.registry, self.task, capabilities=capabilities(), host_workspace=self.root)

    def check_discarded_fix(self, item, finish):
        fix = self.reserve("fixer", item)
        (self.root / "three").write_text("partial repair")
        finish(fix, "partial")
        self.discard(fix)
        with self.assertRaisesRegex(ValueError, "parallel batch"):
            self.reserve(item=item)
        hint = self.query()
        self.assertEqual(hint["next_action"], "dispatch")
        brief = hint["brief"]
        self.assertEqual((brief["role"], brief["item_id"], brief["files"]), ("fixer", item, ["three"]))
        self.assertEqual((hint["remaining"]["retries"], brief["attempt"]), (1, 3))
        job = self.reserve(brief["role"], brief["item_id"], brief["files"])
        self.assertEqual(job["attempt"], 3)
        finish(job, "partial")
        self.discard(job)
        self.assertEqual(self.query()["next_action"], "checkpoint_budget_exhausted")
        with self.assertRaisesRegex(ValueError, "retry budget"):
            self.reserve("fixer", item)

    def query(self, *args):
        parser = cli.parser()
        return cli.execute(parser.parse_args(["--home", str(self.product), "next", self.task, *args]))

    def inventory(self):
        return {p: (p.stat().st_mode, p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
                for root in (self.product, self.root) for p in root.rglob("*")}

    def test_wal_snapshot_preserves_process_writer_lock(self):
        self.run_task()
        probe = """
import sqlite3, sys
db = sqlite3.connect(sys.argv[1], timeout=0)
try:
    db.execute("BEGIN IMMEDIATE")
except sqlite3.OperationalError as exc:
    if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY:
        raise
    print("busy")
else:
    db.rollback()
    print("available")
finally:
    db.close()
"""

        def writer():
            return subprocess.check_output([sys.executable, "-I", "-S", "-B", "-c", probe,
                                            str(self.registry.path)], text=True).strip()

        self.db.execute("BEGIN IMMEDIATE")
        try:
            self.assertEqual(writer(), "busy")
            with patch.object(guidance, "_wal_image", wraps=guidance._wal_image) as image:
                with guidance._snapshot(self.registry.path, private=True) as db:
                    self.assertEqual(db.execute("SELECT id FROM tasks").fetchone()[0], self.task)
                self.assertEqual(image.call_count, 1)
            self.assertEqual(writer(), "busy")
        finally:
            self.db.rollback()
        self.assertEqual(writer(), "available")

    def test_approved_plan_missing_acceptance_item_blocks_start_and_guidance(self):
        self.run_task("from-plan", plan=task(1, "source"),
                      acceptance=dict(obligations=[dict(id="required", step="test", item=2)]))
        self.decision("plan")
        hint = self.query("--view", "diagnostic")
        self.assertEqual(hint["next_action"], "inspect_blocker")
        self.assertTrue(hint["stalled"])
        self.assertIn("acceptance item missing", hint["blocker"])
        with self.assertRaisesRegex(ValueError, "acceptance item missing"):
            self.begin("4")
        self.assertIsNone(self.db.execute("SELECT 1 FROM steps").fetchone())

    def test_next_never_writes_even_with_live_wal_or_closed_registry(self):
        self.run_task(thread_id="parent")
        self.begin("4")
        self.invoke(life.checkpoint, note="saved", next_action="obsolete")
        sample = dict(consent=True, source="t3", model=t3._ASTRA[1], window=1000, used=850,
                      session="parent", at=time.time())
        before = self.inventory()
        compact = self.query("--view", "compact", "--window", "1000", "--context", json.dumps(sample))
        self.assertEqual(compact["context"]["percent"], 85)
        self.assertNotIn("items", compact)
        self.assertEqual(compact["continuation"]["checkpoint"], "saved")
        self.assertNotEqual(compact["next_action"], "obsolete")
        self.assertNotIn("owner", compact)
        normal = self.query()
        self.assertEqual(normal, self.query())
        self.assertIsNone(normal["context"]["percent"])
        self.assertEqual(normal, self.query("--context", "{invalid", "--window", "1000"))
        self.assertEqual(normal["items"][0]["position"], 1)
        self.assertIn("checkpoint", self.query("--view", "diagnostic")["journal"])
        with guidance.readonly(self.product, "personal") as view:
            with self.assertRaises(sqlite3.OperationalError):
                view.db.execute("DELETE FROM tasks")
        self.assertEqual(before, self.inventory())
        self.registry.close()
        closed = self.inventory()
        self.assertEqual(normal, self.query())
        self.assertEqual(closed, self.inventory())

    def test_safe_action_stops_before_takeover_or_replaying_accepted_work(self):
        self.run_task("from-plan", plan=task(1, "source")+task(2, "next.py"), budgets={"max_agents": 2},
                      execution={"strategy": "sequential"})
        self.assertEqual(self.query()["next_action"], "approve_current_plan")
        self.decision("plan")
        self.begin("4")
        hint = self.query()
        self.assertEqual(hint["next_action"], "preview-group")
        first = hint["brief"]
        self.assertEqual(first["command"], "preview-group")
        with self.assertRaisesRegex(ValueError, "sequential policy requires group reservation"):
            self.reserve(item=first["item_id"])
        job, = self.launch_group()
        self.assertEqual(job["item_id"], first["item_id"])
        self.assertEqual(self.query()["request_id"], job["request_id"])
        self.file.write_text("changed")
        self.assertEqual(self.finish_writer(job)["status"], "completed")
        self.assertEqual(self.query()["next_action"], "verify")
        self.invoke(verification.verify)
        hint = self.query()
        self.assertEqual((hint["next_action"], hint["group_id"]), ("accept-group", job["execution_group_v1"]))
        self.invoke(verification.accept_group, group_id=hint["group_id"], reason="ok")
        result = self.query()
        self.assertEqual(result["next_action"], "preview-group")
        self.assertEqual(result["remaining"]["agents"], 1)
        self.assertEqual(result["brief"]["files"], ["next.py"])
        self.assertNotIn(first["item_id"], json.dumps(result))
        self.db.execute("UPDATE leases SET expires_at=0")
        result = self.query()
        self.assertTrue(result["stalled"])
        self.assertEqual(result["next_action"], "confirm_owner_stopped")

    def test_inconsistent_acceptance_is_never_dispatched(self):
        self.run_task("from-plan", plan=task(1, "source")+task(2, "next.py"))
        self.decision("plan")
        self.begin("4")
        self.db.execute("UPDATE work_items SET status='accepted' WHERE position=1")
        result = self.query()
        self.assertTrue(result["stalled"])
        self.assertIsNone(result["brief"])
        self.assertEqual(result["next_action"], "inspect_blocker")

    def start_writer(self, **budgets):
        self.run_task("from-plan", plan=task(1, "source"), budgets=budgets, thread_id="parent")
        self.decision("plan")
        self.begin("4")

    def test_interrupted_writer_releases_slot_before_change_disposition(self):
        self.run_task("from-plan", plan=task(1, "source") + task(2, "two"), budgets={"max_parallel": 3})
        self.decision("plan")
        self.begin("4")
        other = dispatch.ready(self.registry, self.task)[1]["item_id"]
        job, = self.launch_group()
        request = job["request_id"]
        ids = self.writer_ids(job)
        self.invoke(dispatch.record, request_id=request, host=dict(taskId=ids["taskId"], status="cancel_requested"))
        waiting = self.query()
        self.assertEqual((waiting["remaining"]["parallel"], waiting["next_action"]), (2, "reconcile"))

        self.file.write_text("partial\n")
        target = job["launch"]["target"]
        self.invoke(dispatch.record, request_id=request, host=settled("interrupted", **ids, changedFiles=["source"]),
                    observed=dict(target, executedModel=target["model"]), settle=True)
        blocked = self.query()
        self.assertEqual((blocked["remaining"]["parallel"], blocked["next_action"]), (3, "discard"))
        self.assertEqual(blocked["execution"]["unresolved_changes"], [request])
        self.assertIsNone(blocked["brief"])
        with self.assertRaisesRegex(ValueError, "disposition required"):
            self.reserve(item=other)
        with self.assertRaisesRegex(ValueError, "reconcile outstanding"):
            dispatch.preview_group(self.registry, self.task, capabilities=capabilities(), host_workspace=self.root)

        self.discard(job)
        ready = self.query()
        self.assertEqual((ready["remaining"]["parallel"], ready["next_action"]), (3, "preview-group"))
        self.assertEqual(ready["execution"]["unresolved_changes"], [])
        self.assertEqual(self.file.read_text(), "partial\n")

    def assert_blocked(self, error, action="checkpoint_budget_exhausted"):
        result = self.query()
        self.assertEqual(result["next_action"], action)
        self.assertIsNone(result["brief"])
        with self.assertRaisesRegex(ValueError, error):
            dispatch.preview_group(self.registry, self.task, capabilities=capabilities(), host_workspace=self.root)

    def test_retry_bound_and_backoff_match_writer_reservations(self):
        self.start_writer(max_retries=2)
        for attempt in (1, 2):
            hint = self.query()
            self.assertEqual(hint["next_action"], "preview-group")
            self.assertEqual(hint["brief"]["attempt"], attempt)
            job, = self.launch_group()
            self.assertEqual(job["attempt"], attempt)
            self.finish_writer(job, "failed")
            self.discard(job)
        self.assert_blocked("repeated blocker", "inspect_retry_inputs")

    def test_zero_retries_still_permits_first_writer(self):
        self.start_writer(max_retries=0)
        self.assertEqual(self.query()["brief"]["attempt"], 1)
        job, = self.launch_group()
        self.finish_writer(job, "failed")
        self.discard(job)
        self.assert_blocked("retry budget")

    def test_token_guidance_matches_unknown_exhausted_and_last_available_unit(self):
        self.start_writer(max_tokens=4)
        self.assert_blocked("unknown total", "refresh-usage")
        self.db.execute("""INSERT INTO usage(task_id,run_id,input_tokens,output_tokens)
                           SELECT task_id,id,3,1 FROM runs""")
        self.assert_blocked("total budget exhausted")
        self.db.execute("UPDATE usage SET input_tokens=2")
        hint = self.query()
        self.assertEqual(hint["next_action"], "preview-group")
        self.assertEqual(hint["remaining"]["usage"]["total"], 1)
        job, = self.launch_group()
        self.assertEqual(job["reservation"]["total"], 1)

    def test_live_parent_and_child_share_one_read_only_balance_with_diagnostics(self):
        self.start_writer(max_input_tokens=10)
        self.db.execute("UPDATE runs SET started_at=10")
        path = self.home / ".t3/userdata/statev2.sqlite"
        path.parent.mkdir(parents=True)
        self.registry.projection_consent(True)
        with patch("pwd.getpwuid") as account, closing(sqlite3.connect(path)) as host:
            account.return_value.pw_dir = str(self.home)
            host.execute("PRAGMA journal_mode=WAL")
            host.execute("CREATE TABLE orchestration_v2_projection_provider_turns "
                         "(provider_turn_id, thread_id, started_at, completed_at, payload_json)")

            def add(thread, turn, count):
                usage = dict(usageScope="main_agent", usageStatus="complete", inputTokens=count)
                host.execute("""INSERT INTO orchestration_v2_projection_provider_turns
                                VALUES(?,?,'1970-01-01T00:00:11Z','1970-01-01T00:00:12Z',?)""",
                             (turn, thread, json.dumps(dict(turnTokenUsage=usage))))
                host.commit()

            add("parent", "first", 0)
            self.assertEqual(self.query()["remaining"]["usage"]["input"], 10)
            job, = self.launch_group()
            child = self.writer_ids(job)["childThreadId"]
            add(child, "one", 5)
            self.finish_writer(job, "failed")
            self.discard(job)
            self.assertEqual(self.query()["remaining"]["usage"]["input"], 5)
            add("parent", "late", 2)
            self.assertEqual(self.query()["remaining"]["usage"]["input"], 3)
            add(child, "two", 3)
            before = self.inventory()
            with patch.object(budgets, "balance", wraps=budgets.balance) as balance, patch.object(
                    guidance._View, "_other_registries", side_effect=AssertionError("foreign profile")):
                result = self.query("--view", "diagnostic")
                self.assertEqual(balance.call_count, 1)
            self.assertEqual(self.inventory(), before)
            self.assertEqual(result["next_action"], "checkpoint_budget_exhausted")
            self.assertIsNone(result["brief"])
            self.assertEqual(result["balance"]["input"]["consumed"], 10)
            self.assertEqual(result["remaining"]["usage"]["input"], 0)
            self.assertEqual(budgets.balance(self.db, self.task)["input"]["remaining"], 5)
            self.assert_blocked("input budget exhausted")
            self.registry.projection_consent(False)
            with patch("pwd.getpwuid", side_effect=AssertionError("no consent")):
                self.assertEqual(self.query()["remaining"]["usage"]["input"], 5)

    def test_zero_parallel_budget_blocks_both(self):
        self.start_writer(max_parallel=0)
        self.assert_blocked("parallel budget")

    def test_elapsed_budget_blocks_both(self):
        self.start_writer(max_seconds=0)
        self.assert_blocked("task dispatch budget")

    def test_drift_budget_and_terminal(self):
        self.run_task("from-plan", plan=task(1, "source"), budgets={"max_agents": 0})
        self.decision("plan")
        self.begin("4")
        self.assert_blocked("task dispatch budget")
        self.file.write_text("drift")
        self.assertEqual(self.query()["next_action"], "reconcile_changes")
        self.invoke(life.abandon, reason="done", confirm_stopped=True)
        self.assertIsNone(self.query()["next_action"])

    def test_restart_with_rolled_back_spill_reads_only_the_checkpoint(self):
        self.run_task()
        self.begin("4")
        expected = self.query()
        self.assertEqual(self.db.execute("PRAGMA wal_checkpoint(RESTART)").fetchone()[0], 0)
        self.db.execute("PRAGMA cache_size=5")
        self.db.execute("BEGIN IMMEDIATE")
        self.db.execute("CREATE TABLE spill_as_test(data blob)")
        self.db.execute("INSERT INTO spill_as_test VALUES(zeroblob(300000))")
        self.db.rollback()
        path = self.registry.path
        data, wal, shm = [path.with_name(path.name + suffix).read_bytes() for suffix in ("", "-wal", "-shm")]
        self.assertGreater(len(wal), 32)
        self.assertEqual(struct.unpack_from("=I", shm, 16)[0], 0)
        self.assertEqual(wal[16:24], wal[40:48])
        before = self.inventory()
        self.assertEqual(guidance._wal_image(data, wal, shm), data)
        self.assertEqual(self.query(), expected)
        self.assertEqual(self.inventory(), before)

        def flip(blob, offset):
            return blob[:offset] + bytes([blob[offset] ^ 1]) + blob[offset+1:]

        # Even agreeing copies can contain a corrupt checksum or stale header.
        for offset in (0, 13, 14, 20, 32, 40):
            with self.subTest(offset=offset), self.assertRaises(ValueError):
                guidance._wal_image(data, wal, flip(flip(shm, offset), offset + 48))
        for base, log, index in ((data[:-1], wal, shm), (flip(data, 16), wal, shm),
                                 (flip(data, 18), wal, shm), (data, wal[:-1], shm),
                                 (flip(data, 28), wal, shm), (flip(data, 92), wal, shm),
                                 (data, flip(wal, 24), shm), (data, wal, shm[:-1]),
                                 (data, wal, flip(shm, 88)), (data, wal, flip(shm, 96))):
            with self.assertRaises(ValueError):
                guidance._wal_image(base, log, index)

    def test_corrupt_live_wal_and_unsafe_sidecars_fail_closed(self):
        self.run_task()
        path = self.registry.path
        data, wal, shm = [path.with_name(path.name + suffix).read_bytes() for suffix in ("", "-wal", "-shm")]
        for log, index in ((wal[:-1], shm), (wal, shm[1:]), (wal[:100]+b"bad"+wal[103:], shm)):
            with self.assertRaises(ValueError):
                guidance._wal_image(data, log, index)
        self.registry.close()
        path.with_name(path.name + "-wal").symlink_to(self.file)
        with self.assertRaisesRegex(ValueError, "unsafe"):
            self.query()
