"""Opaque T3 IDs, crash recovery and independent synthetic projection evidence."""
from contextlib import closing
from io import StringIO
import json
import sqlite3
from unittest.mock import patch
from urllib.parse import unquote

from pipeline import cli, dispatch, guidance, receipts, recovery, verification
from pipeline.registry import Registry
from tests.test_dispatch import PipelineFixture
from tests.test_t3 import settled


class ReceiptTests(PipelineFixture):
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
