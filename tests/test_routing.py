"""Only synthetic host evidence. No access to service settings or catalogs."""
from contextlib import closing
import json
import sqlite3
from io import StringIO
from unittest.mock import patch

from pipeline import cli, dispatch, lifecycle, receipts, routing
from tests.test_dispatch import PipelineFixture
from tests.test_t3 import capabilities, settled, task


def consent(role="implementer", primary="astra", fallback="flash"):
    return dict(approved=True, source="approval-41", roles={role: dict(primary=primary, fallback=fallback)})


class RouteTests(PipelineFixture):
    def start(self):
        self.run_task(routes=consent())
        self.begin("4")
        self.job = self.reserve()

    def submit(self, job, name="original", status="failed", changes=None, **host):
        receipt = settled(status, clientRequestId=job["request_id"], taskId=name,
                          childThreadId=name+"-thread", childRunId=name+"-run", changedFiles=[],
                          latestTerminalStatus=status)
        if status == "failed":
            receipt["failureKind"] = "provider"
        target = job["launch"]["target"]
        observed = dict(target, executedModel=target["model"])
        raw = dict(host={**receipt, **host}, observed={**observed, **(changes or {})}, summary="reviewed")
        with patch("sys.stdin", StringIO(json.dumps(raw))):
            return self.invoke(receipts.submit, request_id=job["request_id"], status=status)

    def retry(self, job=None, **extra):
        return self.invoke(dispatch.reserve, role="implementer", item_id=self.job["item_id"],
                           files=["source"], capabilities=capabilities(),
                           fallback_for=(job or self.job)["request_id"], **extra)

    def test_catalog_and_profiles_are_private_read_only(self):
        def command(*args):
            return cli.execute(cli.parser().parse_args(["--home", str(self.product), *args]))
        catalog = capabilities()
        catalog["providers"].append(dict(catalog["providers"][1], private="hidden"))
        report = command("providers", "--capabilities", json.dumps(catalog))
        self.assertFalse(report["providers"]["flash"]["available"])
        self.assertTrue(report["parent"]["available"])
        self.assertNotIn("hidden", json.dumps(report))
        (self.product / "foreign").symlink_to(self.product / "personal")
        result = command("--profile", "empty", "profiles")
        self.assertEqual(result, dict(selected="empty", profiles=["personal"]))
        self.assertFalse((self.product / "empty").exists())

    def test_closed_authority_and_fixed_modes(self):
        for value in (dict(consent(), approved=1), dict(consent(), source=""), consent("parent"),
                      consent(primary="arbitrary"), consent(fallback="astra"),
                      consent("quality", "flash", "astra"), dict(consent(), runtimeMode="full-access"),
                      dict(consent(), roles={"research": dict(primary="flash", options={})})):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.run_task(routes=value)
        for args in (dict(mode="eval"), dict(benchmark=True)):
            with self.assertRaises(ValueError):
                self.run_task(routes=consent(), **args)
        self.assertFalse(self.db.execute("SELECT 1 FROM tasks").fetchone())

    def test_pinned_primary_and_no_catalog_substitution(self):
        self.run_task(routes=dict(consent(), roles={"implementer": {"primary": "flash"}}))
        self.begin("4")
        broken = capabilities()
        broken["providers"].pop()
        with self.assertRaises(ValueError):
            self.invoke(dispatch.reserve, role="implementer", files=["source"], capabilities=broken,
                        item_id=dispatch.ready(self.registry, self.task)[0]["item_id"])
        job = self.reserve()
        self.assertEqual(job["launch"]["target"]["providerInstanceId"], "opencode")
        self.assertEqual(job["launch"]["runtimeMode"], "auto")
        self.assertEqual(job["launch"]["interactionMode"], "default")
        self.assertEqual(job["files"], ["source"])
        with self.assertRaises(ValueError):
            self.report(job)
        self.assertEqual(self.submit(job, status="completed")["status"], "completed")

    def test_once_after_disposition_distinct_exact_child_and_both_routes(self):
        self.start()
        self.submit(self.job)
        with self.assertRaises(ValueError):
            self.retry()
        self.discard(self.job)
        broken = capabilities()
        broken["providers"][1]["runtimeModes"] = ["other"]
        with self.assertRaisesRegex(ValueError, "auto runtime"):
            self.invoke(dispatch.reserve, role="implementer", files=["source"], capabilities=broken,
                        item_id=self.job["item_id"], fallback_for=self.job["request_id"])
        route = self.retry()
        self.assertEqual(route["route_v1"]["primary"], self.job["launch"]["target"])
        self.assertEqual(route["launch"]["target"]["providerInstanceId"], "opencode")
        for job in (self.job, route):
            self.assertEqual(job["launch"]["runtimeMode"], "auto")
            self.assertEqual(job["launch"]["interactionMode"], "default")
            self.assertEqual(job["files"], ["source"])
        for changes in (dict(model="other"), dict(executedModel=None), dict(options={})):
            with self.assertRaises(ValueError):
                self.submit(route, "fresh", "completed", changes)
        with self.assertRaises(ValueError):
            self.submit(route, status="completed")
        self.assertEqual(self.submit(route, "fresh", "completed")["status"], "completed")
        self.assertEqual(self.db.execute("""SELECT count(*) FROM events WHERE kind='dispatch_pending'
                          AND json_extract(details,'$.route_v1.target') IS NOT NULL""").fetchone()[0], 2)

    def test_late_primary_mismatch_blocks_uncapped_fallback_inside_authorization(self):
        self.start()
        self.submit(self.job)
        self.discard(self.job)
        path = self.home / ".t3/userdata/statev2.sqlite"
        path.parent.mkdir(parents=True)
        self.registry.projection_consent(True)
        with patch("pwd.getpwuid") as account, closing(sqlite3.connect(path)) as host:
            account.return_value.pw_dir = str(self.home)
            host.execute("CREATE TABLE orchestration_v2_projection_provider_turns "
                         "(provider_turn_id, thread_id, started_at, completed_at, payload_json)")
            host.execute("""INSERT INTO orchestration_v2_projection_provider_turns
                            VALUES('late','original-thread','2026-01-01','2026-01-02',?)""",
                         (json.dumps(dict(model="foreign")),))
            host.commit()
            writes = self.db.total_changes
            with self.assertRaisesRegex(ValueError, "provider failure evidence"):
                self.retry()
            self.assertEqual(self.db.total_changes, writes)
            host.execute("UPDATE orchestration_v2_projection_provider_turns SET payload_json='{}'")
            host.commit()
            self.assertEqual(self.retry()["route_v1"]["fallback_for"], self.job["request_id"])

    def test_failure_and_takeover_do_not_reset_fallback_or_approval(self):
        self.start()
        self.submit(self.job)
        self.discard(self.job)
        self.resume()
        req = lifecycle.requirements(self.registry, self.task)
        self.assertEqual(req["routing_v1"]["approval"]["source"], "approval-41")
        self.assertIn("protocol:routing-v1", [r[0] for r in self.db.execute("SELECT resource FROM leases")])
        retry = self.retry()
        self.submit(retry, "second")
        self.discard(retry)
        for job in (self.job, retry):
            with self.assertRaises(ValueError):
                self.retry(job)
        self.db.execute("""UPDATE tasks SET details=json_set(details,'$.routing_v1.fixed',1)""")
        with self.assertRaisesRegex(ValueError, "requirements"):
            self.reserve()

    def test_missing_terminal_proof_or_ambiguous_error(self):
        self.start()
        with self.assertRaises(ValueError):
            self.submit(self.job, hasPendingChildRuns=True)
        self.submit(self.job, latestTerminalStatus=None)
        self.discard(self.job)
        with self.assertRaises(ValueError):
            self.retry()

    def test_index_change_at_failure_cannot_be_repaired_into_authority(self):
        self.start()
        self.file.write_text("staged")
        self.git("add", "source")
        self.file.write_text("base\n")
        self.submit(self.job)
        self.discard(self.job)
        self.git("restore", "--staged", "source")
        with self.assertRaises(ValueError):
            self.retry()

    def test_modified_access_and_mutable_approval_never_authorize_execution(self):
        self.start()
        self.db.execute("""UPDATE agents SET details=json_set(details,'$.launch.interactionMode','plan')""")
        with self.assertRaisesRegex(ValueError, "route"):
            self.submit(self.job)
        self.db.execute("UPDATE tasks SET details=json_remove(details,'$.routing_v1')")
        with self.assertRaisesRegex(ValueError, "requirements"):
            self.submit(self.job)

    def test_read_only_fallback_rejects_identity_reuse(self):
        self.run_task("full", routes=consent("research", "flash", "astra"))
        self.begin("0")
        self.job = self.reserve("research")
        self.submit(self.job)
        self.discard(self.job)
        fallback = self.invoke(dispatch.reserve, role="research", capabilities=capabilities(),
                               fallback_for=self.job["request_id"])
        for job in (self.job, fallback):
            self.assertEqual(job["launch"]["runtimeMode"], "auto")
            self.assertEqual(job["launch"]["interactionMode"], "plan")
            self.assertEqual(job["files"], [])
        for invalid in (dict(runtimeMode="full-access"), dict(interactionMode="default")):
            with self.assertRaisesRegex(ValueError, "access"):
                self.submit(fallback, "next", "completed", **invalid)
        for duplicate in (dict(childThreadId="original-thread"), dict(childRunId="original-run")):
            with self.assertRaises(ValueError):
                self.submit(fallback, "next", "completed", **duplicate)
        self.submit(fallback, "next", "completed")

    def test_provider_failure_while_peer_pending_never_authorizes_fallback(self):
        self.run_task("from-plan", plan=task(1, "source") + task(2, "peer"), routes=consent())
        self.decision("plan")
        self.begin("4")
        catalog = dict(capabilities(), canAttributeChangedFiles=True)
        self.job, peer = [self.invoke(dispatch.reserve, role="implementer", capabilities=catalog,
                                      item_id=item["item_id"]) for item in dispatch.ready(self.registry, self.task)]
        result = self.submit(self.job)
        self.assertEqual(result["problems"], [])
        self.assertNotIn("provider_failure_v1", result)
        settled_peer = self.submit(peer, "peer", "completed")
        if settled_peer["status"] == "failed":
            self.discard(peer)
        self.discard(self.job)
        self.assertFalse(dispatch.outstanding(self.db, self.task))
        self.assertFalse(self.db.execute("""SELECT 1 FROM events WHERE
                         json_extract(details,'$.provider_failure_v1') IS NOT NULL""").fetchone())
        with self.assertRaisesRegex(ValueError, "provider failure evidence"):
            self.retry()

    def test_pending_child_and_changed_scope_cannot_consume_permission(self):
        self.start()
        self.submit(self.job)
        self.discard(self.job)
        with self.assertRaises(ValueError):
            self.invoke(dispatch.reserve, role="implementer", files=["different"], capabilities=capabilities(),
                        item_id=self.job["item_id"], fallback_for=self.job["request_id"])
        self.db.execute("""INSERT INTO agents(id,task_id,status,role,request_id)
                           VALUES('pending','AL-001','running','research','live')""")
        with self.assertRaises(ValueError):
            self.retry()
        self.assertFalse(self.db.execute("""SELECT 1 FROM events WHERE
                         json_extract(details,'$.route_v1.fallback_for') IS NOT NULL""").fetchone())

    def test_disposition_without_native_provider_kind_does_not_allow_switch(self):
        self.start()
        target = self.job["launch"]["target"]
        host = settled("failed", latestTerminalStatus="failed", changedFiles=[], taskId="failed",
                       childThreadId="thread", childRunId="run", clientRequestId=self.job["request_id"])
        raw = dict(host=host, observed=dict(target, executedModel=target["model"]), summary="provider failed")
        with patch("sys.stdin", StringIO(json.dumps(raw))):
            self.invoke(receipts.submit, request_id=self.job["request_id"], status="failed")
        self.discard(self.job)
        with self.assertRaises(ValueError):
            self.retry()
