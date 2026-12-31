"""Native T3 metadata and independent linked checkouts in disposable repositories."""
from copy import deepcopy
from datetime import datetime, timezone
import multiprocessing
import os
import sqlite3
import subprocess
from unittest.mock import patch

from pipeline import analytics, dispatch, guidance, integration, patches, verification
from tests.git_fixtures import Sha256GitMixin
from tests.test_dispatch import PipelineFixture
from tests.test_t3 import capabilities, settled, task


PLAN = task(1, "source") + task(2, "two") + task(3, "cli.py", "1, 2")


def _writer(path, ready, release, output):
    start = datetime.now(timezone.utc).isoformat()
    path.write_text(path.name + "\n")
    ready.wait(timeout=30)
    if not release.wait(timeout=30):
        raise TimeoutError("parent did not release writers")
    output.send((start, datetime.now(timezone.utc).isoformat()))
    output.close()


class IsolatedFixture(PipelineFixture):
    def checkout(self, name):
        # Only fixtures emulate the native host's linked worktrees.
        target = self.home / name
        self.git("worktree", "add", "-q", "-b", name, str(target), "HEAD")
        return target

    def native(self, name, child, status):
        return dict(thread=dict(threadId=name, latestRunId=name + "-run", parentThreadId="parent",
                                relationshipToParent="subagent", branch=name, worktreePath=str(child),
                                runtimeMode="auto", interactionMode="default"),
                    recentRuns=[dict(runId=name + "-run", status=status)])

    def start(self, plan=PLAN, **kwargs):
        self.created = self.run_task("from-plan", plan=plan, execution={"strategy": "isolated"},
                                     thread_id="parent", **kwargs)
        self.decision("plan")
        self.begin("4")
        self.head = self.git("rev-parse", "HEAD")
        self.catalog = dict(capabilities(), parentThreadId="parent")
        probe = self.native("probe", self.checkout("probe"), "completed")
        probe["status"] = settled(taskId="probe-task", childThreadId="probe", childRunId="probe-run")
        self.evidence = dict(head=self.head, source="native", only=["test"], probe=probe,
                             parent=dict(threadId="parent", branch="main", worktreePath=None, projectId="p"),
                             project=dict(id="p", workspaceRoot=str(self.root)))
        self.options = dict(worktree=self.evidence, capabilities=self.catalog, host_workspace=self.root)

    def preview(self):
        return dispatch.preview_group(self.registry, self.task, **self.options)

    def launch(self, before_record=None):
        self.group = self.invoke(dispatch.reserve_group, preview=self.preview(), **self.options)
        self.key = self.group["group_id"]
        self.children, self.hosts = [], []
        self.jobs = self.group["requests"]

        def submit(request):
            self.assertFalse(self.db.in_transaction)
            self.assertEqual(request["launch"]["isolation"], "worktree")
            name = "child" + str(len(self.children))
            child = self.checkout(name)
            self.children.append(child)
            host = dict(clientRequestId=request["request_id"], taskId=name + "-task",
                        childThreadId=name, childRunId=name + "-run", status="running",
                        checkout=self.native(name, child, "running"))
            self.hosts.append(host)
            if before_record:
                before_record(request, host)
            return host
        self.invoke(dispatch.submit_group, group_id=self.key, submit=submit)

    def finish_child(self, i, status="completed", **changes):
        job, host = self.jobs[i], deepcopy(self.hosts[i])
        host.update(settled(status))
        host["checkout"]["recentRuns"][0]["status"] = status
        host.update(changes)
        target = job["launch"]["target"]
        return self.invoke(dispatch.record, request_id=job["request_id"], host=host, summary="implemented",
                           observed=dict(target, executedModel=target["model"]))

    def prepare(self, **kwargs):
        self.start(**kwargs)
        self.launch()
        (self.children[0] / "source").write_text("combined\n")
        (self.children[1] / "two").write_text("new\n")
        for i in (1, 0):
            event = self.finish_child(i)
            self.assertEqual(event["status"], "completed", event)
            self.assertEqual(self.finish_child(i), event)
        self.assertEqual(self.file.read_text(), "base\n")

    def integrate(self):
        return self.invoke(integration.integrate, group_id=self.key)

    def integrate_with_apply_umask(self, mask):
        # Only the Git subprocess gets the test mask. Keep the runner's permissions intact.
        run = subprocess.run

        def masked(command, **kwargs):
            if command[:2] == ["git", "apply"]:
                kwargs["umask"] = mask
            return run(command, **kwargs)

        with patch.object(subprocess, "run", masked):
            return self.integrate()

    def accept(self):
        return self.invoke(verification.accept_group, group_id=self.key, reason="reviewed integration")


class IntegrationTests(IsolatedFixture):
    def test_three_processes_overlap_in_distinct_checkouts_before_dependent_launch(self):
        self.start(plan=task(1, "source") + task(2, "two") + task(3, "three") + task(4, "cli", "1, 2, 3"))
        self.launch()
        self.assertEqual(len(set(self.children)), 3)
        context = multiprocessing.get_context("spawn")
        ready, release = context.Barrier(4), context.Event()
        workers = []
        try:
            for job, child in zip(self.jobs, self.children, strict=True):
                reader, writer = context.Pipe(duplex=False)
                self.addCleanup(reader.close)
                self.addCleanup(writer.close)
                proc = context.Process(target=_writer, args=(child / job["files"][0], ready, release, writer))
                proc.start()
                writer.close()
                workers.append((proc, reader))
            ready.wait(timeout=30)
            self.assertTrue(all(proc.is_alive() for proc, _ in workers))
            self.assertEqual(self.file.read_text(), "base\n")
            self.assertIsNone(analytics.stats(self.registry, self.task)["tasks"][0]["operations"]["writers"]["peak"])
        finally:
            release.set()
            for proc, _ in workers:
                proc.join(timeout=30)
                if proc.is_alive():
                    proc.terminate()
                    proc.join(timeout=10)
        intervals = []
        for i, (proc, reader) in enumerate(workers):
            self.assertEqual(proc.exitcode, 0)
            start, end = reader.recv()
            intervals.append((start, end))
            self.assertEqual(self.finish_child(i, startedAt=start, completedAt=end)["status"], "completed")
        self.assertLess(max(s for s, _ in intervals), min(e for _, e in intervals))
        self.assertTrue(self.integrate()["green"])
        with self.assertRaises(ValueError):
            self.preview()
        self.assertEqual(self.accept()["ready"], [4])
        group, = analytics.stats(self.registry, self.task)["tasks"][0]["operations"]["groups"]
        self.assertEqual(group["state"], "accepted")
        self.assertEqual(group["writers"]["peak"], 3)
        for path in ("source", "two", "three"):
            self.assertEqual((self.root / path).read_text(), path + "\n")
        dependent = self.invoke(dispatch.reserve_group, preview=self.preview(), **self.options)
        job, = dependent["requests"]
        launch = self.invoke(dispatch.begin_submission, group_id=dependent["group_id"], request_id=job["request_id"])
        self.assertEqual(launch["files"], ["cli"])

    def test_plan_order_atomic_apply_full_gate_accept_and_dependent_launch(self):
        self.prepare()
        index = (self.root / ".git/index").read_bytes()
        with self.assertRaisesRegex(ValueError, "integration"):
            self.invoke(verification.verify)
        with patch.object(patches, "read_patch", wraps=patches.read_patch) as read:
            self.assertTrue(self.integrate()["green"])
            self.assertEqual([r.kwargs["request_id"] for r in read.call_args_list],
                             [r["request_id"] for r in self.jobs])
        self.assertEqual(self.file.read_text(), "combined\n")
        self.assertEqual((self.root / "two").read_text(), "new\n")
        self.assertEqual((self.root / ".git/index").read_bytes(), index)
        self.assertEqual(self.git("diff", "--cached"), "")
        self.assertEqual(len(self.head), 40)
        self.assertTrue(all(child.exists() for child in self.children))
        self.assertEqual(self.db.execute("SELECT count(*) FROM work_items WHERE accepted_at IS NOT NULL").fetchone()[0], 0)
        self.assertEqual(self.accept()["ready"], [3])
        choice = self.preview()
        self.assertEqual(choice["mode"], "sequential")
        group = self.invoke(dispatch.reserve_group, preview=choice, **self.options)
        job, = group["requests"]
        launch = self.invoke(dispatch.begin_submission, group_id=group["group_id"], request_id=job["request_id"])
        self.assertEqual(launch["launch"]["isolation"], "shared")
        self.assertEqual(launch["files"], ["cli.py"])
        self.assertEqual(self.git("rev-parse", "HEAD"), self.head)

    def test_native_probe_and_parent_binding_are_required_before_launch(self):
        self.start()
        baseline = deepcopy(self.evidence)
        for bad in (dict(parent=dict(baseline["parent"], threadId="other")),
                    dict(project=dict(id="p", workspaceRoot=str(self.home))),
                    dict(probe=None), dict(only=[])):
            self.options["worktree"] = dict(baseline, **bad)
            with self.subTest(fields=list(bad)), self.assertRaises(ValueError):
                self.preview()
        self.options["worktree"] = baseline
        baseline["probe"]["status"]["environmentId"] = "unrelated"
        with self.assertRaisesRegex(ValueError, "environment"):
            self.preview()
        del baseline["probe"]["status"]["environmentId"]
        self.options["worktree"]["probe"]["thread"]["relationshipToParent"] = "fork"
        with self.assertRaises(ValueError):
            self.preview()
        self.catalog["parentThreadId"] = "incorrect"
        with self.assertRaisesRegex(ValueError, "session"):
            self.preview()
        self.assertFalse(self.db.execute("SELECT 1 FROM agents").fetchone())

    def test_missing_typed_native_checkout_cannot_use_summary_or_retry_send(self):
        self.start()
        group = self.invoke(dispatch.reserve_group, preview=self.preview(), **self.options)
        job = group["requests"][0]
        request = job["request_id"]
        child = self.checkout("child")
        self.invoke(dispatch.begin_submission, group_id=group["group_id"], request_id=request)
        host = dict(taskId="task", childThreadId="child", childRunId="child-run", status="running",
                    clientRequestId=request, summary=str(child))
        with self.assertRaises(ValueError):
            self.invoke(dispatch.record, request_id=request, status="running", structured=True, host=host)
        self.assertEqual(dispatch.submission_state(self.db, self.task, group["group_id"])[request], "ambiguous")
        with self.assertRaises(ValueError):
            self.invoke(dispatch.begin_submission, group_id=group["group_id"], request_id=request)
        host["checkout"] = self.native("child", child, "running")
        (child / "source").write_text("too late")
        with self.assertRaisesRegex(ValueError, "dirty child"):
            self.invoke(dispatch.record, request_id=request, status="running", structured=True, host=host)

    def test_rejected_native_launch_does_not_pin_wrong_identity_or_checkout(self):
        self.start()

        def check(request, host):
            if len(self.hosts) != 2:
                return
            first = self.hosts[0]
            thread = first["checkout"]["thread"]
            for section, changes in (
                    ("host", dict(taskId=first["taskId"])),
                    ("host", dict(childThreadId=first["childThreadId"])),
                    ("host", dict(childRunId=first["childRunId"])),
                    ("thread", dict(worktreePath=thread["worktreePath"])),
                    ("thread", dict(branch=thread["branch"])),
                    ("host", dict(taskId="probe-task")),
                    ("thread", dict(worktreePath=str(self.home / "probe"), branch="probe")),
                    ("thread", dict(interactionMode="plan")),
                    ("thread", dict(runtimeMode="full-access")),
                    ("run", dict(runId="other")),
                    ("run", dict(model="other")),
                    ("run", dict(providerInstanceId="other"))):
                bad = deepcopy(host)
                fields = dict(host=bad, thread=bad["checkout"]["thread"], run=bad["checkout"]["recentRuns"][0])
                fields[section].update(changes)
                expected = ("duplicate T3 identity" if section == "host" and changes.get("taskId") != "probe-task"
                            else "reused native child checkout" if changes.keys() in ({"worktreePath"}, {"branch"})
                            else ".")
                with self.subTest(section=section, changes=changes), self.assertRaisesRegex(ValueError, expected):
                    self.invoke(dispatch.record, request_id=request["request_id"], status="running",
                                structured=True, host=bad)
                self.assertEqual(self.db.execute(
                    "SELECT count(*) FROM artifacts WHERE kind='patch_start_v1'").fetchone()[0], 1)
        self.launch(check)
        self.assertEqual(self.db.execute("SELECT count(*) FROM artifacts WHERE kind='patch_start_v1'").fetchone()[0], 2)
        (self.children[1] / "two").write_text("valid\n")
        self.assertEqual(self.finish_child(1)["status"], "completed")
        (self.children[0] / "source").write_text("also valid\n")
        switched = self.native("child0", self.children[1], "completed")
        switched["thread"]["branch"] = "child1"
        self.assertIn("isolated patch rejected", self.finish_child(0, checkout=switched)["problems"])

    def test_unadoptable_isolated_receipt_cannot_run_patch_checks(self):
        self.start()
        self.launch()
        (self.children[0] / "source").write_text("working\n")
        self.resume([settled("failed", request_id=job["request_id"], source="native failure",
                             **{k: host[k] for k in ("taskId", "clientRequestId", "childThreadId", "childRunId")})
                     for job, host in zip(self.jobs, self.hosts, strict=True)])
        host = deepcopy(self.hosts[0])
        host.update(settled())
        host["checkout"]["recentRuns"][0]["status"] = "completed"
        target = self.jobs[0]["launch"]["target"]
        with patch.object(patches, "attest", side_effect=AssertionError), self.assertRaisesRegex(
                ValueError, "missing completed host evidence"):
            self.invoke(dispatch.record, request_id=self.jobs[0]["request_id"], host=host, adopt=True,
                        observed=dict(target, executedModel=target["model"]), summary="claimed completion")

    def test_isolated_submission_rejects_config_and_workspace_drift(self):
        self.start()
        group = self.invoke(dispatch.reserve_group, preview=self.preview(), **self.options)
        request = group["requests"][0]["request_id"]
        for path in (self.file, self.rules):
            original = path.read_bytes()
            path.write_bytes(original + b"\n")
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.invoke(dispatch.begin_submission, group_id=group["group_id"], request_id=request)
            path.write_bytes(original)
        self.db.execute("""INSERT INTO config(scope,key,value) VALUES('global','verify','{"timeout_s":55}')""")
        with self.assertRaisesRegex(ValueError, "changed isolated base"):
            self.invoke(dispatch.begin_submission, group_id=group["group_id"], request_id=request)
        self.db.execute("DELETE FROM config WHERE scope='global' AND key='verify'")
        self.assertEqual(dispatch.submission_state(self.db, self.task, group["group_id"])[request], "unsent")
        self.invoke(dispatch.begin_submission, group_id=group["group_id"], request_id=request)

    def test_failed_author_rejects_group_and_keeps_both_copies(self):
        self.start()
        self.launch()
        (self.children[0] / "source").write_text("changed\n")
        (self.children[1] / "two").write_text("unfinished")
        self.assertEqual(self.finish_child(0)["status"], "completed")
        self.assertEqual(self.finish_child(1, "failed")["status"], "failed")
        with self.assertRaises(ValueError):
            self.integrate()
        self.discard(self.jobs[1])
        self.assertEqual(self.db.execute("SELECT status FROM agents WHERE request_id=?",
                                         (self.jobs[0]["request_id"],)).fetchone()[0], "failed")
        self.assertEqual(self.file.read_text(), "base\n")
        self.assertEqual((self.children[1] / "two").read_text(), "unfinished")

    def test_rejected_patch_settles_without_credit(self):
        self.start()
        self.launch()
        (self.children[0] / "source").write_text("failing  \n")
        (self.children[1] / "two").write_text("valid\n")
        self.assertIn("isolated patch rejected", self.finish_child(0)["problems"])
        self.assertEqual(self.finish_child(1, changedFiles=["source"])["status"], "failed")
        with self.assertRaises(ValueError):
            self.integrate()
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_drifted_child_or_index_and_wrong_owner_block_preflight(self):
        self.prepare()
        with self.assertRaisesRegex(ValueError, "stale"):
            integration.integrate(self.registry, self.task, "two", 1, group_id=self.key)
        self.git("update-index", "--assume-unchanged", "source")
        with self.assertRaises(ValueError):
            self.integrate()
        self.git("update-index", "--no-assume-unchanged", "source")
        (self.children[1] / "two").write_text("late change")
        with self.assertRaisesRegex(ValueError, "incomplete"):
            self.integrate()
        self.assertFalse(self.db.execute("SELECT 1 FROM events WHERE kind='integration_intent_v1'").fetchone())
        self.assertEqual(self.file.read_text(), "base\n")

    def test_conflict_and_wrong_scratch_tree_never_write_parent(self):
        self.prepare()
        apply = integration._apply
        def wrong_tree(root, data, **kwargs):
            self.assertNotEqual(root, self.root)
            apply(root, data, **kwargs)
            if not kwargs.get("check"):
                (root / "source").write_text("unexpected")
        with patch.object(integration, "_apply", wrong_tree), self.assertRaisesRegex(ValueError, "unexpected"):
            self.integrate()
        with patch.object(integration, "_apply", side_effect=ValueError("conflict")), self.assertRaisesRegex(
                ValueError, "conflict"):
            self.integrate()
        self.assertFalse(self.db.execute("SELECT 1 FROM events WHERE kind='integration_intent_v1'").fetchone())
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_permission_mismatch_blocks_before_intent_then_original_environment_retries(self):
        self.prepare()
        index = (self.root / ".git/index").read_bytes()
        mode = self.file.stat().st_mode & 0o777
        # If already private, exercise a still more restrictive mask.
        mask = 0o077 if mode != 0o600 else 0o277
        with self.assertRaisesRegex(ValueError, rf"permission mode.*{mode:04o}.*{0o666 & ~mask:04o}.*umask"):
            self.integrate_with_apply_umask(mask)
        self.assertFalse(self.db.execute("SELECT 1 FROM events WHERE kind='integration_intent_v1'").fetchone())
        self.assertEqual((self.root / ".git/index").read_bytes(), index)
        self.assertEqual(self.file.read_text(), "base\n")
        self.assertEqual(self.file.stat().st_mode & 0o777, mode)
        self.assertFalse((self.root / "two").exists())
        self.assertTrue(self.integrate()["green"])
        self.assertEqual(self.file.read_text(), "combined\n")
        self.assertEqual(self.file.stat().st_mode & 0o777, mode)
        self.assertEqual((self.root / "two").read_text(), "new\n")

    def test_matching_private_file_modes_integrate(self):
        self.start(plan=task(1, "one") + task(2, "two"))
        self.launch()
        for i, name in enumerate(("one", "two")):
            with open(self.children[i] / name, "x", opener=lambda path, flags: os.open(path, flags, 0o600)) as f:
                f.write("private\n")
            self.assertEqual(self.finish_child(i)["status"], "completed")
        self.assertTrue(self.integrate_with_apply_umask(0o077)["green"])
        for name in ("one", "two"):
            self.assertEqual((self.root / name).stat().st_mode & 0o777, 0o600)
            self.assertEqual((self.root / name).read_text(), "private\n")

    def test_execute_without_owner_execute_fails_during_capture(self):
        self.file.chmod(0o755)
        self.git("commit", "-qam", "executable source")
        self.start()
        self.launch()
        with patch.object(patches.checks, "run_checks", wraps=patches.checks.run_checks) as runner:
            for i, (name, mode) in enumerate((("source", 0o654), ("two", 0o645))):
                with self.subTest(name=name):
                    path = self.children[i] / name
                    path.write_text("changed\n")
                    path.chmod(mode)
                    event = self.finish_child(i)
                    self.assertEqual(event["status"], "failed")
                    self.assertIn("isolated patch rejected", event["problems"])
                    self.assertNotIn("individual_patch_v1", event)
        runner.assert_not_called()
        self.assertFalse(self.db.execute("SELECT 1 FROM artifacts WHERE kind='individual_patch_v1'").fetchone())

    def test_private_executable_mode_transitions_integrate(self):
        executable = self.root / "two"
        executable.write_text("script\n")
        executable.chmod(0o755)
        self.git("add", "two")
        self.git("commit", "-qm", "executable")
        self.start()
        self.launch()
        (self.children[0] / "source").chmod(0o700)
        (self.children[1] / "two").chmod(0o600)
        for i in (0, 1):
            self.assertEqual(self.finish_child(i)["status"], "completed")
        self.assertTrue(self.integrate_with_apply_umask(0o077)["green"])
        self.assertEqual(self.file.stat().st_mode & 0o777, 0o700)
        self.assertEqual(executable.stat().st_mode & 0o777, 0o600)

    def test_combined_ignore_rule_hides_neighbor_output_and_blocks_before_intent(self):
        self.start(plan=task(1, ".gitignore") + task(2, "two"))
        self.launch()
        (self.children[0] / ".gitignore").write_text("two\n")
        (self.children[1] / "two").write_text("new\n")
        for i in (0, 1):
            self.assertEqual(self.finish_child(i)["status"], "completed")
        with self.assertRaisesRegex(ValueError, "unexpected integrated tree"):
            self.integrate()
        self.assertFalse(self.db.execute("SELECT 1 FROM events WHERE kind='integration_intent_v1'").fetchone())
        self.assertFalse((self.root / ".gitignore").exists())
        self.assertFalse((self.root / "two").exists())

    def test_recheck_protection_and_disjoint_effects_at_integration(self):
        self.prepare()
        with patch.object(integration.settings, "protected_paths", return_value={"TWO"}), self.assertRaisesRegex(
                ValueError, "protected"):
            self.integrate()
        group = deepcopy(self.group)
        group["members"][1]["reads"] = ["source"]
        with patch.object(integration.execution, "group", return_value=group), self.assertRaisesRegex(
                ValueError, "overlapping"):
            self.integrate()
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_individual_success_incompatible_combination_bounded_repair_full_recheck(self):
        self.configure("test ! -f two || grep -q '^base$' source || grep -q '^fixed$' source")
        self.git("add", ".llm/verify.json")
        self.git("commit", "-qm", "combined check")
        self.prepare(budgets={"max_retries": 1})
        self.assertFalse(self.integrate()["green"])
        self.assertEqual(self.file.read_text(), "combined\n")
        with self.assertRaisesRegex(ValueError, "fresh full"):
            self.accept()
        item = self.jobs[0]["item_id"]
        with self.assertRaisesRegex(ValueError, "outside plan"):
            self.reserve("fixer", item, ["two"])
        fix = self.reserve("fixer", item, ["source"])
        self.file.write_text("fixed\n")
        with self.assertRaisesRegex(ValueError, "native"):
            self.report(fix)
        self.assertEqual(self.finish_writer(fix)["status"], "completed")
        with self.assertRaisesRegex(ValueError, "fresh full"):
            self.accept()
        with self.assertRaisesRegex(ValueError, "failed full"):
            self.reserve("fixer", item, ["source"])
        self.assertFalse(self.invoke(verification.verify, only=["test"])["green"])
        with self.assertRaisesRegex(ValueError, "fresh full"):
            self.accept()
        with patch.object(integration, "_apply", side_effect=AssertionError):
            self.assertTrue(self.integrate()["green"])
        self.file.write_text("later edit\n")
        with self.assertRaisesRegex(ValueError, "unattributed"):
            self.accept()
        self.file.write_text("fixed\n")
        self.assertTrue(self.accept()["accepted"])

    def test_discarded_member_repair_retries_before_and_after_green_without_reopening_peers(self):
        self.configure("test ! -f two || grep -q '^base$' source || grep -q '^fixed$' two")
        self.git("add", ".llm/verify.json")
        self.git("commit", "-qm", "combined check")
        self.prepare(budgets={"max_retries": 3})
        self.assertFalse(self.integrate()["green"])
        first, second = self.jobs
        item = second["item_id"]
        fix = self.reserve("fixer", item, ["two"])
        for attempt in (3, 4):
            (self.root / "two").write_text("fixed\n" + ("more\n" if attempt == 4 else ""))
            self.assertEqual(self.finish_writer(fix, "partial")["status"], "partial")
            self.assertIn("reconciled", self.discard(fix))
            if attempt == 4:
                self.assertTrue(self.invoke(verification.verify)["green"])
                with self.assertRaisesRegex(ValueError, "completed unaccepted"):
                    self.accept()
            with self.assertRaisesRegex(ValueError, "failed full"):
                self.reserve("fixer", first["item_id"])
            hint = guidance.next_action(self.registry, self.task)
            self.assertEqual(hint["next_action"], "dispatch")
            brief = hint["brief"]
            self.assertEqual((brief["role"], brief["item_id"], brief["files"]), ("fixer", item, ["two"]))
            fix = self.reserve(brief["role"], item, brief["files"])
            self.assertEqual(fix["attempt"], attempt)
        self.assertEqual(self.finish_writer(fix)["status"], "completed")
        with self.assertRaisesRegex(ValueError, "fresh full"):
            self.accept()
        self.assertTrue(self.invoke(verification.verify)["green"])
        self.assertEqual(self.accept()["ready"], [3])

    def test_critical_member_obligation_blocks_acceptance_and_allows_repair_on_green(self):
        self.prepare(acceptance=dict(obligations=[dict(id="first", item=1, step="missing")]))
        self.assertTrue(self.integrate()["green"])
        with self.assertRaisesRegex(ValueError, "critical acceptance criterion first is unverified"):
            self.accept()
        self.assertEqual(guidance.next_action(self.registry, self.task)["next_action"], "resolve_acceptance")
        with self.assertRaisesRegex(ValueError, "failed full"):
            self.reserve("fixer", self.jobs[1]["item_id"])
        fix = self.reserve("fixer", self.jobs[0]["item_id"])
        self.assertEqual(fix["files"], ["source"])
        self.finish_writer(fix)
        with self.assertRaisesRegex(ValueError, "failed full"):
            self.reserve("fixer", self.jobs[0]["item_id"])

    def test_global_obligation_authorizes_repair_for_any_integrated_member(self):
        self.prepare(acceptance=dict(obligations=[dict(id="global", step="missing")]))
        self.assertTrue(self.integrate()["green"])
        self.assertEqual(self.reserve("fixer", self.jobs[1]["item_id"])["files"], ["two"])

    def test_downstream_and_advisory_obligations_do_not_authorize_repair_or_block_group(self):
        self.prepare(acceptance=dict(obligations=[dict(id="later", item=3, step="missing"),
                                                  dict(id="optional", item=2, step="missing", critical=False)]))
        self.assertTrue(self.integrate()["green"])
        with self.assertRaisesRegex(ValueError, "failed full"):
            self.reserve("fixer", self.jobs[1]["item_id"])
        self.assertEqual(self.accept()["ready"], [3])

    def foreign_projection(self):
        path = self.home / "projection.sqlite"
        host = sqlite3.connect(path)
        self.addCleanup(host.close)
        host.execute("CREATE TABLE orchestration_v2_projection_provider_turns "
                     "(provider_turn_id, thread_id, started_at, completed_at, payload_json)")
        host.execute("""INSERT INTO orchestration_v2_projection_provider_turns VALUES
                     ('turn','child1','2026-01-01','2026-01-02','{"model":"foreign"}')""")
        host.commit()
        return path

    def test_late_foreign_model_projection_blocks_integration_and_acceptance(self):
        self.prepare()
        path = self.foreign_projection()
        with patch("pipeline.t3.projection", return_value=path), self.assertRaisesRegex(ValueError, "usage model"):
            self.integrate()
        self.assertEqual(self.file.read_text(), "base\n")
        self.assertTrue(self.integrate()["green"])
        with patch("pipeline.t3.projection", return_value=path), self.assertRaisesRegex(ValueError, "usage model"):
            self.accept()
        self.assertFalse(self.db.execute("SELECT 1 FROM work_items WHERE accepted_at IS NOT NULL").fetchone())

    def assert_reject_and_retry(self):
        event = self.invoke(integration.reject_group, group_id=self.key, reason="preflight blocked")
        self.assertEqual(event["request_ids"], [job["request_id"] for job in self.jobs])
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual((self.children[0] / "source").read_text(), "combined\n")
        self.assertEqual((self.children[1] / "two").read_text(), "new\n")
        self.assertFalse(self.db.execute("SELECT 1 FROM work_items WHERE accepted_at IS NOT NULL").fetchone())
        self.assertFalse(self.db.execute("SELECT 1 FROM agents WHERE status!='failed'").fetchone())
        self.assertEqual(guidance.next_action(self.registry, self.task)["next_action"], "preview-group")
        retry = self.invoke(dispatch.reserve_group, preview=self.preview(), **self.options)
        self.assertEqual([job["attempt"] for job in retry["requests"]], [2, 2])

    def test_reject_group_with_late_foreign_model_projection(self):
        self.prepare()
        with patch("pipeline.t3.projection", return_value=self.foreign_projection()):
            with self.assertRaisesRegex(ValueError, "usage model"):
                self.integrate()
            self.assert_reject_and_retry()

    def test_reject_group_with_changed_shared_config(self):
        self.prepare()
        self.db.execute("""INSERT INTO config(scope,key,value) VALUES('global','verify','{"timeout_s":55}')""")
        with self.assertRaisesRegex(ValueError, "stale isolated group"):
            self.integrate()
        self.assert_reject_and_retry()

    def test_failed_repair_spends_attempt_budget(self):
        self.configure("test ! -f two || grep -q '^base$' source")
        self.git("add", ".llm/verify.json")
        self.git("commit", "-qm", "combined check")
        self.prepare(budgets={"max_retries": 1})
        self.assertFalse(self.integrate()["green"])
        item = self.jobs[0]["item_id"]
        fix = self.reserve("fixer", item, ["source"])
        self.file.write_text("broken\n")
        self.assertEqual(self.finish_writer(fix)["status"], "completed")
        self.assertFalse(self.invoke(verification.verify)["green"])
        with self.assertRaisesRegex(ValueError, "retry budget"):
            self.reserve("fixer", item, ["source"])


class AlternateFormatTests(Sha256GitMixin, IsolatedFixture):
    def test_sha256_staged_delete_untracked_executable_and_empty_file(self):
        self.start(plan=task(1, "source") + task(2, "dir/new").replace("Depends on:", "- Create: `empty`\nDepends on:"))
        self.assertEqual(len(self.head), 64)
        self.launch()
        (self.children[0] / "source").unlink()
        self.git("add", "source", cwd=self.children[0])
        (self.children[1] / "dir").mkdir()
        script = self.children[1] / "dir/new"
        script.write_text("contents")
        script.chmod(0o755)
        (self.children[1] / "empty").write_bytes(b"")
        for i in (0, 1):
            self.assertEqual(self.finish_child(i)["status"], "completed")
        self.assertTrue(self.integrate()["green"])
        self.assertFalse(self.file.exists())
        self.assertEqual((self.root / "dir/new").stat().st_mode & 0o777, 0o755)
        self.assertEqual((self.root / "empty").read_bytes(), b"")
        self.assertEqual(self.git("diff", "--cached"), "")
        self.assertEqual(self.git("rev-parse", "HEAD"), self.head)
        self.assertTrue(self.accept()["accepted"])
