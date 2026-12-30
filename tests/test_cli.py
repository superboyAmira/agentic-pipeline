from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
from unittest.mock import patch

from pipeline import cli, dispatch
from tests.test_dispatch import PipelineFixture
from tests.test_t3 import capabilities, settled, task


class CliTests(PipelineFixture):
    def command(self, *argv, code=0, profile="personal", home=None):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            result = cli.main(["--home", str(home or self.product), "--profile", profile, *map(str, argv)])
        self.assertEqual(result, code, (argv, out.getvalue(), err.getvalue()))
        self.assertEqual((out if code == 2 else err).getvalue(), "")
        return json.loads((err if code == 2 else out).getvalue())

    def test_typed_routes_and_isolated_suite_cli(self):
        with patch("sys.stdin", StringIO(json.dumps(capabilities()))):
            self.assertTrue(self.command("providers", "--capabilities", "-")["parent"]["available"])
        self.command("providers", "--capabilities", '{"providers":[],"providers":[]}', code=2)
        self.command("evals", "record", "smoke", self.root, "--acceptance", "true")
        result = self.command("evals", "suite", "--case", "smoke", "--label", "v1", "--repetitions", 1)
        self.assertTrue(result["success"])
        self.assertEqual(self.command("evals", "unresolved"), [])
        self.command("evals", "recover", result["id"], "--stopped", "{}", code=2)
        routes = json.dumps(dict(approved=True, source="grant-1", roles={"research": {"primary": "astra"}}))
        new = ("new", self.root, "--owner", "one", "--goal", "pin")
        self.command(*new, "--routes", routes, "--benchmark", code=2)
        self.command(*new, "--routes", routes)
        self.assertEqual(self.command("requirements", self.task)["routing_v1"]["approval"]["source"], "grant-1")

    def test_route_file_freezes_builtin_preset_and_separate_task_approval(self):
        path = self.home / "routes.json"
        path.write_bytes(b'{"roles":{"research":{"primary":"astra"}}}'.ljust(64 * 1024))
        new = ("new", self.root, "--owner", "one", "--goal", "pin",
               "--routes-file", path, "--route-source", "grant-2")
        for fixed in (("--benchmark",), ("--mode", "eval")):
            self.command(*new, *fixed, code=2)
        self.assertFalse(self.command("tasks"))
        self.command(*new)
        stored = self.command("requirements", self.task)["routing_v1"]
        self.assertEqual(stored["approval"]["source"], "grant-2")
        self.assertEqual(stored["roles"]["research"]["primary"], stored["parent"])
        self.assertEqual(stored["roles"]["research"]["access"], "read-only")
        path.write_text('{"roles":{"research":{"primary":"flash"}}}')
        self.assertEqual(self.command("requirements", self.task)["routing_v1"], stored)

    def test_route_file_requires_unambiguous_approval(self):
        path = self.home / "routes.json"
        profile = dict(roles={"research": {"primary": "astra"}})
        path.write_text(json.dumps(profile))
        inline = json.dumps(dict(profile, approved=True, source="inline"))
        new = ("new", self.root, "--owner", "one", "--goal", "pin")
        for options in (("--routes-file", path), ("--route-source", "grant"),
                        ("--routes-file", path, "--route-source", ""),
                        ("--routes", inline, "--route-source", "grant"),
                        ("--routes", inline, "--routes-file", path, "--route-source", "grant")):
            with self.subTest(options=options):
                self.command(*new, *options, code=2)
        for extra in ({"approved": False}, {"source": "file"}, {"access": "scoped-write"}):
            with self.subTest(extra=extra):
                path.write_text(json.dumps({**profile, **extra}))
                self.command(*new, "--routes-file", path, "--route-source", "grant", code=2)
        path.write_text('{"roles":{"research":{"primary":"astra","access":"scoped-write"}}}')
        self.command(*new, "--routes-file", path, "--route-source", "grant", code=2)
        self.assertFalse(self.command("tasks"))

    def test_provider_preview_forwards_only_explicit_profile(self):
        path = self.home / "routes.json"
        profile = dict(presets={}, roles={"research": {"primary": "astra"}})
        path.write_text(json.dumps(profile))
        catalog = capabilities()
        providers = ("providers", "--capabilities", json.dumps(catalog))
        with patch("pipeline.routing.diagnostics", return_value={"preview": True}) as diagnostics:
            self.command(*providers)
            diagnostics.assert_called_once_with(catalog)
            diagnostics.reset_mock()
            self.assertTrue(self.command(*providers, "--routes-file", path)["preview"])
            diagnostics.assert_called_once_with(catalog, profile)
        self.command(*providers, "--routes-file", path, "--route-source", "grant", code=2)

    @patch("pipeline.routing.diagnostics", return_value={})
    def test_route_file_rejects_nonregular_oversize_and_invalid_input(self, diagnostics):
        path = self.home / "routes.json"
        valid = b'{"roles":{"research":{"primary":"astra"}}}'
        providers = ("providers", "--capabilities", json.dumps(capabilities()), "--routes-file")
        path.write_bytes(valid)
        link = self.home / "link.json"
        link.symlink_to(path)
        for invalid in (link, self.home, self.home / "missing", ""):
            with self.subTest(path=invalid):
                self.command(*providers, invalid, code=2)
        for data in (b"", b"null", b"[]", b"{}", b'{"roles":{}}', b'{"roles":null}',
                     b'{"roles":{"research":{"primary":"astra","primary":"flash"}}}',
                     valid[:-1] + b',"presets":null}', valid[:-1] + b',"extra":true}',
                     valid[:-1] + b',"approved":true}', valid[:-1] + b',"source":"file"}',
                     valid[:-1], valid + b"\\xff", valid.ljust(64 * 1024 + 1)):
            with self.subTest(prefix=data[:80], size=len(data)):
                path.write_bytes(data)
                self.command(*providers, path, code=2)
        diagnostics.assert_not_called()

    def setup_task(self, mode="quick"):
        return self.command("new", self.root, "--goal", "Test discovery", "--owner", "one", "--mode", mode)

    def test_default_home_discovery_validates_profile_without_creating_directories(self):
        parser = cli.parser()
        for command in ("resume", "recover", "tasks", "imports"):
            self.assertEqual(cli.execute(parser.parse_args(["--profile", "WORK", command])), [])
            with self.assertRaisesRegex(ValueError, "invalid profile"):
                cli.execute(parser.parse_args(["--profile", "x" * 65, command]))
        self.assertFalse((self.home / "Library").exists())

    def test_next_missing_registry_does_not_initialize_or_accept_ownership(self):
        home = self.home / "absent"
        for options in ([], ["--owner", "one"], ["--view", "invalid"]):
            self.command("next", self.task, *options, home=home, code=2)
            self.assertFalse(home.exists())
        self.command("next", self.task, profile="WORK", code=2)
        self.assertFalse((self.product / "WORK").exists())

    def test_discovery_maintenance_and_profiles(self):
        empty = self.home / "empty"
        self.assertEqual(self.command("resume", home=empty), [])
        self.assertEqual(self.command("resume", "--search", "missing", home=empty), [])
        self.assertFalse(empty.exists())
        self.setup_task()
        before = self.db.execute("SELECT count(*) FROM events").fetchone()[0]
        for args in (("tasks",), ("recover",), ("resume",), ("resume", "--search", "DISCOVERY"),
                     ("tasks", "--search", "repo"), ("worktrees",)):
            self.assertEqual(self.command(*args)[0]["task_id"], self.task)
        for args in (("status", self.task), ("recover", self.task), ("resume", self.task)):
            self.assertEqual(self.command(*args)["generation"], 1)
        self.assertEqual(self.command("resume", "--search", "missing"), [])
        self.assertEqual(self.command("tasks", profile="WORK"), [])
        self.assertEqual(self.command("agents", self.task), [])
        self.assertEqual(self.command("history", self.task)[0]["kind"], "new")
        self.assertEqual(self.command("stats")["summary"]["tasks"], 1)
        self.assertTrue(self.command("doctor")["ok"])
        self.assertTrue(self.command("cleanup", "--dry-run")["dry_run"])
        for action in ("dashboard", "backup"):
            self.assertTrue(Path(self.command(action)["path"]).is_file())
        self.assertEqual(self.db.execute("SELECT count(*) FROM events").fetchone()[0], before)
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_errors_are_json_and_never_take_over_implicitly(self):
        self.setup_task()
        for args in (("cleanup",), ("resume", "--owner", "two"), ("resume", self.task, "--jobs", "[]"),
                     ("resume", self.task, "--checks", "[]"),
                     ("resume", "--search", "Test", *self.flags), ("resume", *self.flags),
                     ("resume", "--ttl", "2"), ("status", "AL-500"), ("status",),
                     ("verify", self.task), ("new", self.root, "--goal", "bad", "--owner", "one",
                                             "--mode", "invalid")):
            self.assertTrue(self.command(*args, code=2)["error"])
        self.assertEqual(self.command("status", self.task)["owner"], "one")
        for profile in ("../path", "x/y"):
            self.assertTrue(self.command("tasks", profile=profile, code=2)["error"])
        self.assertTrue(self.command("tasks", home=self.root / "bad", code=2)["error"])
        self.assertFalse((self.root / "bad").exists())

    def test_resume_requires_identity_for_every_takeover_option(self):
        for option, value in (("--owner", "two"), ("--generation", "1"), ("--ttl", "60"),
                              ("--thread-id", "t"), ("--environment-id", "env"), ("--jobs", "[]"),
                              ("--checks", "[]"), ("--stopped", "null"), ("--changes", "null")):
            with self.subTest(option=option):
                error = self.command("resume", option, value, code=2)
                self.assertIn("takeover requires", error["error"])
        self.setup_task()
        self.command("pause", *self.flags, "--reason", "switch")
        resumed = self.command("resume", self.task, "--owner", "two", "--generation", "1")
        self.assertEqual(resumed["generation"], 2)

    def test_workflow_queries_use_a_readonly_transaction(self):
        self.setup_task()
        self.step("4")
        parser = cli.parser()
        for command in ("batch", "stage-report"):
            with self.subTest(command=command):
                args = parser.parse_args(["--home", str(self.product), command, self.task])
                handler = args.handler

                def inspect(registry, args):
                    self.assertTrue(registry.db.in_transaction)
                    self.assertEqual(registry.db.execute("PRAGMA query_only").fetchone()[0], 1)
                    return handler(registry, args)

                args.handler = inspect
                self.assertTrue(cli.execute(args))

    def test_operator_import_and_evals(self):
        (self.root / ".llm/loop-state.json").write_text('{"session":"legacy","run_id":"old"}')
        self.assertEqual(self.command("import", self.root)["added"], 1)
        self.assertEqual(self.command("tasks"), [])
        case = self.command("evals", "record", "case1", self.root, "--acceptance", "grep -qx base source")
        self.assertEqual(self.command("evals", "list"), [case])
        self.assertTrue(self.command("evals", "run", "case1", "--label", "a")["success"])
        self.assertEqual(self.command("evals", "report")["runs"], 1)
        self.assertIsNone(self.command("evals", "compare", "a", "b")["comparisons"][0]["delta"])

    def test_readonly_import_inspection_requires_valid_checksum(self):
        empty = self.home / "unused"
        self.assertEqual(self.command("imports", home=empty), [])
        self.assertFalse(empty.exists())
        (self.root / ".llm/loop-state.json").write_text('{"run_id":"old","prompt":"private"}')
        key = self.command("import", self.root)["records"][0]["id"]
        entries = self.command("imports", "list")
        self.assertEqual(entries[0]["id"], key)
        self.assertEqual(entries[0]["path"], ".llm/loop-state.json")
        self.assertNotIn("evidence", entries[0])
        record = self.command("imports", "show", key)
        self.assertEqual(record["status"], "quarantined")
        self.assertTrue(record["requires_reconciliation"])
        self.assertEqual(record["evidence"], {"run_id": "old"})
        self.assertEqual(record, self.command("imports", key))
        self.assertEqual(self.command("tasks"), [])
        self.command("imports", "show", "missing", code=2)
        self.db.execute("UPDATE imports SET details='{}'")
        self.assertIn("checksum", self.command("imports", "show", key, code=2)["error"])

    def step(self, name):
        self.command("start", *self.flags, name)

    def finish(self, name):
        return self.command("finish", *self.flags, name, "--note", "Inspected")

    def test_quick_path(self):
        self.setup_task()
        self.step("4")
        for verdict in ("deferred", "approved"):
            self.command("decision", *self.flags, "--scope", "test", "--verdict", verdict,
                         "--reason", f"{verdict} after review")
        self.assertTrue(self.command("verify", *self.flags)["green"])
        self.finish("4")
        self.step("4.5")
        self.assertIsNone(self.finish("4.5")["next_step"])
        self.assertEqual(self.command("status", self.task)["status"], "completed")
        self.assertEqual(self.command("resume"), [])
        self.assertEqual(self.command("tasks"), [])
        self.assertEqual(self.command("tasks", "--all", "--search", "discovery")[0]["task_id"], self.task)
        decisions = [e["details"] for e in self.command("history", self.task) if e["kind"] == "decision"]
        self.assertEqual(decisions, [dict(scope="test", verdict=v, reason=f"{v} after review")
                                     for v in ("deferred", "approved")])
        self.assertEqual(self.command("stats")["summary"]["success_rate"], 1)
        stats = self.command("stats", self.task)["summary"]
        self.assertEqual(stats["first_pass_rate"], 1)
        self.assertIsNone(stats["usage_per_completed_task"]["mean"])
        self.assertEqual(stats["verifications"]["full"], {"pass": 1})

    def test_paused_discovery_resumes_zero_expiry_reservation(self):
        self.setup_task()
        self.command("pause", *self.flags, "--reason", "break")
        self.assertEqual(self.command("resume", "--search", "discovery")[0]["next_action"], "resume")

    def test_dispatch_requires_bound_host_workspace_before_reservation(self):
        self.setup_task()
        self.step("4")
        item = self.command("batch", self.task)[0]["item_id"]
        args = ("dispatch", *self.flags, "--role", "implementer", "--item-id", item,
                "--file", "source", "--capabilities", json.dumps(capabilities()))
        self.assertIn("--host-workspace", self.command(*args, code=2)["error"])
        self.assertIn("host workspace", self.command(*args, "--host-workspace", self.home, code=2)["error"])
        self.assertFalse(self.command("agents", self.task))
        self.assertEqual(self.command(*args, "--host-workspace", self.root)["attempt"], 1)

    def child(self, role, *options):
        job = self.command("dispatch", *self.flags, "--host-workspace", self.root, "--role", role, "--capabilities",
                           json.dumps(capabilities()), *options)
        observed = job["launch"]["target"]
        self.assertEqual(job["launch"]["runtimeMode"], "auto")
        self.command("record", *self.flags, "--request-id", job["request_id"], "--status", "completed",
                     "--host", json.dumps(settled(taskId="host:" + job["request_id"])),
                     "--observed", json.dumps(observed), "--summary", "Checked")

    def test_full_path_and_local_draft(self):
        self.setup_task("full")
        self.step("0")
        self.command("verify", *self.flags)
        self.finish("0")
        self.step("1")
        self.finish("1")
        self.step("2")
        self.command("plan", *self.flags, "--plan", task(1, "source"))
        self.command("verify", *self.flags)
        self.finish("2")
        self.step("3")
        for lens in dispatch.PLAN_LENSES:
            self.child("plan-review", "--lens", lens)
        reviews = self.command("agents", self.task)
        self.assertEqual([r["lens"] for r in reviews], list(dispatch.PLAN_LENSES))
        self.assertTrue(all(r["observed_effort"] == "high" and r["accepted"] is None for r in reviews))
        self.command("decision", *self.flags, "--scope", "plan", "--verdict", "approved", "--reason", "ready")
        self.finish("3")
        self.step("4")
        item = self.command("batch", self.task)[0]["item_id"]
        self.child("implementer", "--item-id", item, "--file", "source")
        self.command("verify", *self.flags)
        self.command("accept", *self.flags, "--item-id", item, "--reason", "checked")
        self.finish("4")
        self.step("4.5")
        self.finish("4.5")
        for stage in ("5", "6", "7", "8"):
            self.step(stage)
            self.command("review-index", *self.flags)
            for role in dispatch.REVIEW[stage]:
                self.child(role)
            self.finish(stage)
        self.command("decision", *self.flags, "--scope", "handoff", "--verdict", "approved", "--reason", "ready")
        self.step("9")
        self.finish("9")
        self.step("10")
        self.assertTrue(self.command("verify", *self.flags)["green"])
        self.command("draft", *self.flags, "--name", "draft.md", "--content", "Local summary")
        self.assertIsNone(self.finish("10")["next_step"])
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_structured_receipt_and_metering_commands(self):
        self.setup_task()
        self.step("4")
        item = self.command("batch", self.task)[0]["item_id"]
        job = self.command("dispatch", *self.flags, "--role", "implementer", "--item-id", item,
                           "--file", "source", "--capabilities", json.dumps(capabilities()),
                           "--host-workspace", self.root, "--estimate", '{"inputTokens":9,"outputTokens":3}')
        self.assertEqual(job["reservation"]["total"], 12)
        args = ("receipt", *self.flags, "--request-id", job["request_id"], "--status")
        with patch("sys.stdin", StringIO('{"taskId":"private","taskId":"other"}')):
            self.assertNotIn("private", self.command(*args, "running", code=2)["error"])
        host = dict(taskId="node:%252F", childRunId="run:%2525", childThreadId="thread:%252B")
        with patch("sys.stdin", StringIO(json.dumps(host))):
            self.command(*args, "running")
        final = dict(host=settled(**host), observed=job["launch"]["target"], summary="checked")
        with patch("sys.stdin", StringIO(json.dumps(final))):
            self.assertEqual(self.command(*args, "completed")["status"], "completed")
        self.assertEqual(self.command("agents", self.task)[0]["thread_id"], host["childThreadId"])
        self.assertFalse(self.command("metering", "status")["enabled"])
        with patch("pwd.getpwuid") as account:
            account.return_value.pw_dir = str(self.home)
            self.assertTrue(self.command("metering", "enable")["enabled"])
            self.assertFalse(self.command("metering", "status", profile="WORK")["enabled"])
            self.assertIn("unavailable", self.command("refresh-usage", *self.flags, code=2)["error"])
            self.assertFalse(self.command("metering", "disable")["enabled"])

    def test_resume_accepts_stdin_job_evidence_after_launch_crash(self):
        self.setup_task()
        self.step("4")
        job = self.reserve()
        self.command("pause", *self.flags, "--reason", "handoff")
        evidence = [settled(taskId="node:%252F", request_id=job["request_id"], source="host")]
        with patch("sys.stdin", StringIO(json.dumps(evidence))):
            result = self.command("resume", self.task, "--owner", "two", "--generation", 1, "--jobs", "-")
        self.assertEqual(result["next_action"], "adopt_or_discard")
        self.assertEqual(self.command("agents", self.task)[0]["t3_task_id"], "node:%252F")

    def test_duplicate_quota_and_receipt_fields_fail_before_reservation_or_binding(self):
        self.command("new", self.root, "--goal", "test", "--owner", "one", "--budgets",
                     '{"max_tokens":1,"max_tokens":2}', code=2)
        self.assertFalse(self.command("tasks"))
        self.setup_task()
        self.step("4")
        job = self.reserve()
        self.command("record", *self.flags, "--request-id", job["request_id"], "--status", "running",
                     "--host", '{"taskId":"a","taskId":"b"}', code=2)
        self.assertIsNone(self.command("agents", self.task)[0]["t3_task_id"])
