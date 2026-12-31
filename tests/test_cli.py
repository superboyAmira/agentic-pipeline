from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
from unittest.mock import patch

from pipeline import cli, dispatch
from tests.test_dispatch import PipelineFixture
from tests.test_integration import IsolatedFixture
from tests.test_t3 import capabilities, settled, task


class CommandFixture(PipelineFixture):
    def command(self, *argv, code=0, profile="personal", home=None):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            result = cli.main(["--home", str(home or self.product), "--profile", profile, *map(str, argv)])
        self.assertEqual(result, code, (argv, out.getvalue(), err.getvalue()))
        self.assertEqual((out if code == 2 else err).getvalue(), "")
        return json.loads((err if code == 2 else out).getvalue())

    def receipt(self, request, host, *options, **fields):
        with patch("sys.stdin", StringIO(json.dumps(dict(host=host, **fields)))):
            return self.command("receipt", *self.flags, "--request-id", request, *options)


class GroupCliTests(CommandFixture, IsolatedFixture):
    def test_isolated_native_launch_capture_integration_and_gate(self):
        self.start(environment_id="local")
        self.evidence["probe"]["status"]["environmentId"] = "local"
        options = ("--host-workspace", self.root, "--capabilities", json.dumps(self.catalog),
                   "--worktree", json.dumps(self.evidence))
        preview = self.command("preview-group", self.task, *options)
        self.assertEqual(preview["mode"], "isolated")
        with patch("sys.stdin", StringIO(json.dumps(preview))):
            group = self.command("reserve-group", *self.flags, *options, "--preview", "-")
        key = ("--group-id", group["group_id"])
        hosts = []
        for i, job in enumerate(group["requests"]):
            request = job["request_id"]
            name = f"writer-{i}"
            start = self.command("begin-submission", *self.flags, *key, "--request-id", request)
            self.assertEqual(start["launch"]["isolation"], "worktree")
            child = self.checkout(name)
            host = dict(taskId=name, childThreadId=name, childRunId=name + "-run", status="running",
                        environmentId="local", clientRequestId=request, checkout=self.native(name, child, "running"))
            self.assertIn("patch_start_v1", self.receipt(request, host, "--status", "running"))
            (child / start["files"][0]).write_text(name)
            hosts.append(host)
        for job, host in zip(group["requests"], hosts):
            host.update(settled())
            host["checkout"]["recentRuns"][0]["status"] = "completed"
            target = job["launch"]["target"]
            result = self.receipt(job["request_id"], host, summary="implemented",
                                  observed=dict(target, executedModel=target["model"]))
            self.assertIn("individual_patch_v1", result)
        self.assertEqual(self.command("next", self.task)["next_action"], "integrate")
        self.assertTrue(self.command("integrate", *self.flags, *key)["green"])
        self.assertEqual(self.command("next", self.task)["next_action"], "accept-group")
        self.assertEqual(self.command("accept-group", *self.flags, *key, "--reason", "checked")["ready"], [3])
        phases = self.command("stats", self.task)["tasks"][0]["operations"]["phases"]
        for phase, count in (("integration", 1), ("preparation", 2), ("verification", 1)):
            self.assertEqual(phases[phase]["measured"], count)
            self.assertGreaterEqual(phases[phase]["seconds"], 0)
            self.assertEqual({r["group_id"] for r in phases[phase]["intervals"]}, {group["group_id"]})


class CliTests(CommandFixture):
    def test_explicit_review_context_cli_with_exact_json_and_retry(self):
        self.run_task("review-only")
        (self.root / "change").write_text("new\n")
        self.command("verify", *self.flags)
        self.step("5")
        self.command("review-index", *self.flags)
        args = ("dispatch", *self.flags, "--host-workspace", self.root,
                "--capabilities", json.dumps(capabilities()), "--role", "testing", "--review-context")
        ranges = '[{"path":"source","first":1,"last":1}]'
        for raw in ("null", "[]", "{}", "not-json", ranges.replace('"last"', '"first":2,"last"'),
                    ranges.replace('"last":1', '"last":false'), ranges.replace("source", ".llm/verify.json")):
            self.command(*args, raw, code=2)
        self.command(*args, ranges, "--review-context", ranges, code=2)
        self.assertEqual(self.command("agents", self.task), [])
        first = self.command(*args, ranges)
        body = json.loads(first["launch"]["task"])
        self.assertEqual(body["sections"]["excerpts"], [dict(path="source", first=1, last=1, text="base\n")])
        self.assertEqual(first["files"], [])
        self.assertEqual(first["launch"]["interactionMode"], "plan")
        self.assertEqual(body["reply"]["tools"], [])
        request = first["request_id"]
        host = settled(taskId="host", clientRequestId=request, childThreadId="child", childRunId="run")
        target = first["launch"]["target"]
        reply = dict(body["reply"], missing=["context"], summary="Need the original loader definition.")
        result = self.receipt(request, host, summary=json.dumps(reply), observed=dict(target, executedModel=target["model"]))
        self.assertEqual(result["status"], "partial")
        self.command("discard", *self.flags, "--request-id", request, "--reason", "inspect dependency")
        retry = self.command(*args, ranges)
        self.assertEqual(retry["attempt"], 2)
        self.assertEqual(json.loads(retry["launch"]["task"])["requested"], ["context"])

    def test_shared_strategy_typed_settlement_and_sequential_barrier(self):
        plan = task(1, "source") + task(2, "two") + task(3, "next", "1, 2")
        new = ("new", self.root, "--owner", "one", "--goal", "group", "--plan", plan,
               "--mode", "from-plan", "--strategy", "shared")
        self.command(*new, "--require-isolation", code=2)
        self.command(*new, "--collective-acceptance")
        self.decision("plan")
        self.step("4")
        self.assertEqual(self.command("next", self.task)["next_action"], "preview-group")
        args = ("--host-workspace", self.root, "--capabilities", json.dumps(capabilities()))
        preview = self.command("preview-group", self.task, *args)
        self.assertEqual(preview["mode"], "shared")
        self.command("reserve-group", *self.flags, *args, "--preview", "{}", code=2)
        self.assertEqual(self.command("agents", self.task), [])
        group = self.command("reserve-group", *self.flags, *args, "--preview", json.dumps(preview))
        key = ("--group-id", group["group_id"])
        jobs = group["requests"]
        for i, job in enumerate(jobs):
            request = job["request_id"]
            hint = self.command("next", self.task)
            self.assertEqual((hint["next_action"], hint["request_id"]), ("begin-submission", request))
            launch = self.command("begin-submission", *self.flags, *key, "--request-id", request)["launch"]
            self.assertEqual(launch["runtimeMode"], "auto")
            self.assertEqual(self.command("recovery", self.task)["execution"]["group"]["state"], "ambiguous")
            self.assertEqual(self.command("next", self.task)["request_id"], request)
            self.command("begin-submission", *self.flags, *key, "--request-id", request, code=2)
            self.receipt(request, dict(taskId=f"host-{i}", clientRequestId=request), "--status", "running")
            (self.root / job["files"][0]).write_text(f"edited {i}")
        self.assertEqual(self.command("execution", self.task)["required_checks"], ["test"])
        for i, job in enumerate(jobs):
            target = job["launch"]["target"]
            host = settled(taskId=f"host-{i}", clientRequestId=job["request_id"],
                           childThreadId=f"thread-{i}", childRunId=f"run-{i}")
            self.assertEqual(self.receipt(job["request_id"], host, summary="inspected",
                             observed=dict(target, executedModel=target["model"]))["status"], "completed")
        self.assertEqual(self.command("status", self.task)["execution"]["group"]["attribution"], "collective")
        self.command("accept-group", *self.flags, *key, "--reason", "too soon", code=2)
        self.assertTrue(self.command("verify", *self.flags)["green"])
        self.assertEqual(self.command("accept-group", *self.flags, *key, "--reason", "green")["ready"], [3])
        decision = self.command("preview-group", self.task, *args)
        self.assertEqual((decision["mode"], decision["reason"]), ("sequential", "one ready item"))

    def test_review_permission_and_cancellation_never_credit_a_review(self):
        self.run_task("full")
        for name in ("0", "1", "2"):
            self.step(name)
            if name == "2":
                self.command("plan", *self.flags, "--plan", task(1, "source"))
            self.command("verify", *self.flags)
            self.end(name)
        self.step("3")
        args = ("dispatch", *self.flags, "--host-workspace", self.root, "--capabilities", json.dumps(capabilities()),
                "--role", "plan-review", "--lens", "scope")
        job = self.command(*args)
        request = job["request_id"]
        self.assertIn("No tools", json.loads(job["launch"]["task"])["rules"])
        host = dict(taskId="review", childThreadId="child", childRunId="run", clientRequestId=request)
        self.receipt(request, dict(host, status="running"), "--status", "running")
        self.assertEqual(self.receipt(request, dict(host, status="waiting", hasPendingApproval=True))
                         ["next_action"], "task_cancel")
        self.receipt(request, dict(taskId="review", status="cancel_requested"))
        self.assertEqual(self.command("next", self.task)["next_action"], "reconcile")
        self.assertIn("disposition", self.receipt(request, settled("cancelled", **host)))
        second = self.command(*args)
        self.assertNotEqual(second["request_id"], request)
        self.assertEqual(second["attempt"], 2)
        self.assertEqual(self.command("stats", self.task)["tasks"][0]["operations"]["reviewers"]
                         ["open_reservations"], 1)
        for attempt, missing in ((second, ["context"]), (None, [])):
            if attempt is None:
                attempt = self.command(*args)
                self.assertTrue(attempt["review_packet_v1"]["expanded"])
            request = attempt["request_id"]
            reply = json.loads(attempt["launch"]["task"])["reply"]
            target = attempt["launch"]["target"]
            native = settled(taskId=request + "-host", childThreadId=request + "-thread",
                             childRunId=request + "-run", clientRequestId=request)
            result = self.receipt(request, native, summary=json.dumps(dict(reply, missing=missing,
                                  summary="Checked plan scope and changes")),
                                  observed=dict(target, executedModel=target["model"]))
            if missing:
                self.assertEqual(result["status"], "partial")
                self.command("discard", *self.flags, "--request-id", request, "--reason", "need context")
            else:
                self.assertEqual(result["status"], "completed")
                self.assertTrue(result["review_result_v1"]["complete"])

    def launch_singleton(self):
        self.assertEqual(self.command("next", self.task)["next_action"], "preview-group")
        options = ("--host-workspace", self.root, "--capabilities", json.dumps(capabilities()))
        preview = self.command("preview-group", self.task, *options)
        self.assertEqual(preview["mode"], "sequential")
        group = self.command("reserve-group", *self.flags, *options, "--preview", json.dumps(preview))
        job, = group["requests"]
        request = job["request_id"]
        start = self.command("begin-submission", *self.flags, "--group-id", group["group_id"],
                             "--request-id", request)
        self.assertEqual(start["launch"]["runtimeMode"], "auto")
        self.receipt(request, self.writer_ids(job), "--status", "running")
        return job

    def test_native_partial_keeps_changes_pending_until_disposition(self):
        self.run_task("from-plan", plan=task(1, "source"))
        self.decision("plan")
        self.step("4")
        job = self.launch_singleton()
        request = job["request_id"]
        target = job["launch"]["target"]
        self.file.write_text("partial")
        host = settled(**self.writer_ids(job))
        result = self.receipt(request, host, "--status", "partial", "--settle", summary="incomplete",
                              observed=dict(target, executedModel=target["model"]))
        self.assertEqual(result["host_status"], "completed")
        self.assertEqual(result["status"], "partial")
        self.assertEqual(self.command("execution", self.task)["unresolved_changes"], [request])
        self.command("discard", *self.flags, "--request-id", request, "--reason", "inspected")
        self.assertEqual(self.command("execution", self.task)["unresolved_changes"], [])
        self.assertEqual(self.file.read_text(), "partial")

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
        self.assertEqual(job["launch"]["runtimeMode"], "auto")
        self.assertIn("review_packet_v1", job)
        result = self.receipt(job["request_id"], **self.packet_receipt(job))
        self.assertEqual(result["status"], "completed")
        self.assertTrue(result["review_result_v1"]["complete"])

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
        job = self.launch_singleton()
        self.assertEqual((job["item_id"], job["files"]), (item, ["source"]))
        target = job["launch"]["target"]
        result = self.receipt(job["request_id"], settled(**self.writer_ids(job)), summary="Checked",
                              observed=dict(target, executedModel=target["model"]))
        self.assertEqual(result["status"], "completed")
        self.assertTrue(self.command("verify", *self.flags)["green"])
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
