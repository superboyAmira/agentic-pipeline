"""Exercise the installed-style entry point from unrelated working directories."""
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

from pipeline import checks, dispatch, integration, lifecycle as life, patches, recovery, verification
from tests.test_dispatch import PipelineFixture
from tests.test_integration import IsolatedFixture
from tests.test_t3 import capabilities, settled, task


class CliRunner:
    def invoke_cli(self, *args, cwd=None, error=False):
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]), HOME=str(self.home))
        result = subprocess.run([sys.executable, "-B", "-m", "pipeline", "--home", str(self.product),
                                 "--profile", "personal", *map(str, args)], env=env,
                                cwd=cwd or self.home, capture_output=True, text=True, timeout=30,
                                stdin=subprocess.DEVNULL)
        self.assertEqual(result.returncode, 2 if error else 0, (args, result.stderr, result.stdout))
        return json.loads(result.stderr if error else result.stdout)


class RestartTests(CliRunner, PipelineFixture):
    def start_job(self):
        created = self.invoke_cli("new", self.root, "--goal", "restart", "--mode", "quick",
                                  "--owner", "one", cwd=self.root)
        self.invoke_cli("start", *self.flags, "4")
        item = self.invoke_cli("batch", self.task)[0]["item_id"]
        dispatch = ("--host-workspace", self.root, "--role", "implementer", "--item-id", item, "--file", "source",
                    "--capabilities", json.dumps(capabilities()))
        job = self.invoke_cli("dispatch", *self.flags, *dispatch, cwd=self.root)
        return created, job, dispatch

    def test_dispatch_crash_and_expired_owner_require_independent_evidence(self):
        created, job, dispatch = self.start_job()
        self.db.execute("UPDATE leases SET expires_at=0")
        self.assertTrue(self.invoke_cli("resume")[0]["stalled"])
        self.assertEqual(self.invoke_cli("recover", self.task)["jobs"]["entries"][0]["request_id"],
                         job["request_id"])
        claim = ("resume", self.task, "--owner", "two", "--generation", "1")
        stopped = ("--stopped", json.dumps(dict(owner="one", run_id=created["run_id"],
                                                status="stopped", source="operator")))
        self.invoke_cli(*claim, error=True)
        self.invoke_cli(*claim, *stopped, error=True)
        self.invoke_cli("dispatch", *self.flags, *dispatch, error=True)
        self.db.execute("UPDATE agents SET status='unknown',t3_task_id='native'")
        proof = dict(request_id=job["request_id"], status="not_dispatched", source="host")
        self.invoke_cli(*claim, *stopped, "--jobs", json.dumps([proof]), error=True)
        proof.update(status="completed", taskId="native")
        self.invoke_cli(*claim, *stopped, "--jobs", json.dumps([proof]), error=True)
        proof.update(settled(childRunId="native-run"))
        resumed = self.invoke_cli(*claim, *stopped, "--jobs", json.dumps([proof]))
        self.assertEqual(resumed["generation"], 2)
        view = self.invoke_cli("recover", self.task)
        self.assertEqual(view["next_action"], "adopt_or_discard")
        self.assertEqual(view["pending_results"]["entries"][0]["request_id"], job["request_id"])
        self.assertEqual(view["pending_results"]["entries"][0]["t3_run_id"], "native-run")
        self.invoke_cli("heartbeat", *self.flags, error=True)
        self.invoke_cli("dispatch", self.task, "--owner", "two", "--generation", "2", *dispatch, error=True)
        self.assertEqual(len(self.invoke_cli("agents")), 1)
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_verification_crash_requires_independent_stop_evidence_after_restart(self):
        created = self.run_task()
        with patch.object(checks, "run_checks", side_effect=SystemExit), self.assertRaises(SystemExit):
            self.invoke(verification.verify)
        view = self.invoke_cli("recover", self.task)
        self.assertEqual(view["next_action"], "reconcile_checks")
        key = view["running_checks"]["entries"][0]["verification_id"]
        self.db.execute("UPDATE leases SET expires_at=0")
        claim = ("resume", self.task, "--owner", "two", "--generation", "1",
                 "--stopped", json.dumps(dict(owner="one", run_id=created["run_id"],
                                              status="stopped", source="host")))
        self.invoke_cli(*claim, error=True)
        self.assertEqual(self.db.execute("SELECT status FROM verifications").fetchone()[0], "running")
        proof = dict(verification_id=key, status="stopped", source="operator checked process")
        self.assertEqual(self.invoke_cli(*claim, "--checks", json.dumps([proof]))["generation"], 2)
        self.assertEqual(self.db.execute("SELECT status FROM verifications").fetchone()[0], "interrupted")
        self.assertEqual(self.invoke_cli("verify", self.task, "--owner", "two", "--generation", "2")["status"], "pass")

    def test_accepted_work_persists_and_old_checks_cannot_finish(self):
        _, job, dispatch = self.start_job()
        self.invoke_cli("record", *self.flags, "--request-id", job["request_id"], "--status", "completed",
                        "--host", json.dumps(settled(taskId="done")), "--observed", json.dumps(job["launch"]["target"]),
                        "--summary", "implemented")
        self.invoke_cli("verify", *self.flags)
        self.invoke_cli("accept", *self.flags, "--item-id", job["item_id"], "--reason", "complete")
        self.invoke_cli("pause", *self.flags, "--reason", "change operator", cwd=self.root)
        occupied = self.invoke_cli("new", self.root, "--goal", "other", "--owner", "other")
        self.assertIsNone(occupied["path"])
        self.assertEqual(occupied["host_action"]["tool"], "t3_worktree_handoff")
        self.invoke_cli("resume", self.task, "--owner", "two", "--generation", "1")
        flags = (self.task, "--owner", "two", "--generation", "2")
        status = self.invoke_cli("status", self.task)
        self.assertEqual(status["accepted"], 1)
        self.assertTrue(status["checks"]["entries"][0]["stale"])
        self.assertEqual(self.invoke_cli("batch", self.task), [])
        self.invoke_cli("dispatch", *flags, *dispatch, error=True)
        self.invoke_cli("finish", *flags, "4", "--note", "old check", error=True)
        self.invoke_cli("verify", *flags)
        self.invoke_cli("finish", *flags, "4", "--note", "fresh")
        self.assertEqual(self.invoke_cli("stage-report", self.task)["next_step"], "4.5")
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), [".git", ".llm", "source"])
        self.assertEqual(list((self.root / ".llm").iterdir()), [self.rules])


class IntegrationRestartTests(CliRunner, IsolatedFixture):
    def assert_next_integration(self, state):
        view = self.invoke_cli("next", self.task)
        self.assertEqual(view["next_action"], "inspect_integration" if state == "intermediate" else "integrate")
        expected = dict(group_id=self.key, state=state)
        if state == "preflight":
            expected["on_preflight_failure"] = "reject-group"
        self.assertEqual(view["integration"], expected)

    def test_fresh_cli_process_recovers_applied_group_and_accepts_once(self):
        view = self.crash("after")
        self.assertEqual(self.invoke_cli("recover", self.task)["integration"]["state"], "applied")
        self.assertEqual(self.takeover(view)["next_action"], "integrate_group")
        group = ("--group-id", self.key)
        flags = (self.task, "--owner", "next", "--generation", "2")
        self.invoke_cli("integrate", *self.flags, *group, error=True)
        self.assertTrue(self.invoke_cli("integrate", *flags, *group)["green"])
        self.assertEqual(self.invoke_cli("execution", self.task)["group"]["state"], "integrated")
        self.assertEqual(self.invoke_cli("accept-group", *flags, *group, "--reason", "inspected")["ready"], [3])
        self.assertEqual(self.invoke_cli("execution", self.task)["group"]["state"], "accepted")
        self.assertEqual(self.file.read_text(), "combined\n")
        self.assertEqual((self.root / "two").read_text(), "new\n")
        for kind in ("integration_intent_v1", "integration_finished_v1", "accepted"):
            self.assertEqual(self.db.execute("SELECT count(*) FROM events WHERE kind=? AND "
                                             "json_extract(details,'$.group_id')=?", (kind, self.key)).fetchone()[0], 1)

    def recover_child(self, changed_files=None, *, unpinned=False, dirty=False):
        self.start(plan=task(1, "source") + task(2, "two").replace("`two`", "`two`, `other`"))
        if unpinned:
            record = dispatch.record

            def lose_reply(*args, **kwargs):
                if kwargs["request_id"] == self.jobs[1]["request_id"]:
                    raise SystemExit
                return record(*args, **kwargs)

            with patch.object(dispatch, "record", lose_reply), self.assertRaises(SystemExit):
                self.launch()
        else:
            self.launch()
        (self.children[0] / "source").write_text("work\n")
        (self.children[1] / "two").write_text("new\n")
        self.assertEqual(self.finish_child(0)["status"], "completed")
        host = dict(self.hosts[1])
        checkout = host.pop("checkout")
        host.update(settled())
        request = self.jobs[1]["request_id"]
        target = self.jobs[1]["launch"]["target"]
        observed = dict(target, executedModel=target["model"])
        proof = dict(host, request_id=request, source="native", observed=observed)
        if changed_files is not None:
            proof["changedFiles"] = changed_files
        stopped = dict(owner="one", run_id=self.created["run_id"], status="stopped", source="operator")
        changes = None
        if dirty:
            self.file.write_text("parent edit\n")
            changes = dict(source="operator", fingerprint=recovery.bundle(self.registry, self.task)["fingerprint"])
        resumed = recovery.resume(self.registry, self.task, "next", 1, stopped=stopped,
                                  jobs=[proof], changes=changes, thread_id="next-parent")
        self.identity = self.task, "next", 2
        checkout["recentRuns"][0]["status"] = "completed"
        self.adoption = dict(request_id=request, adopt=True, observed=observed,
                             host=dict(host, checkout=checkout), summary="inspected")
        return resumed["next_action"]

    def test_takeover_adopts_only_the_pinned_checkout_after_individual_checks(self):
        self.assertEqual(self.recover_child(["two"]), "adopt_or_discard")
        event = self.invoke(dispatch.record, **self.adoption)
        self.assertEqual(event["status"], "completed", event)
        self.assertTrue(self.integrate()["green"])
        self.assertTrue(self.accept()["accepted"])

    def assert_adoption_refused(self):
        with patch.object(checks, "run_checks") as runner, self.assertRaisesRegex(ValueError, "completed host evidence"):
            self.invoke(dispatch.record, **self.adoption)
        runner.assert_not_called()
        self.assertEqual(recovery.bundle(self.registry, self.task)["next_action"], "discard")
        self.assertEqual((self.children[1] / "two").read_text(), "new\n")

    def test_unpinned_isolated_completion_cannot_be_adopted(self):
        self.assertEqual(self.recover_child(["two"], unpinned=True), "discard")
        self.assert_adoption_refused()

    def test_untrusted_recovered_paths_are_dropped_and_cannot_be_omitted_on_adoption(self):
        self.assertEqual(self.recover_child(["NEVER_STORE"]), "discard")
        self.assert_adoption_refused()
        self.assertNotIn("NEVER_STORE", "\n".join(self.db.iterdump()))

    def test_invalid_recovered_changed_files_shape_is_not_retained(self):
        self.assertEqual(self.recover_child({"path": "NEVER_STORE"}), "discard")
        self.assert_adoption_refused()
        self.assertNotIn("NEVER_STORE", "\n".join(self.db.iterdump()))

    def test_reconciled_dirty_parent_cannot_authorize_isolated_adoption(self):
        self.assertEqual(self.recover_child(["two"], dirty=True), "discard")
        self.assert_adoption_refused()
        self.assertEqual(self.file.read_text(), "parent edit\n")

    def test_dirty_parent_without_reported_paths_blocks_adoption_even_after_restore(self):
        action = self.recover_child(dirty=True)
        self.file.write_text("base\n")
        with patch.object(patches, "attest", wraps=patches.attest) as attest, self.assertRaisesRegex(
                ValueError, "completed host evidence"):
            self.invoke(dispatch.record, **self.adoption)
        attest.assert_not_called()
        self.assertEqual(action, "discard")
        pending = recovery.bundle(self.registry, self.task)["pending_results"]["entries"]
        self.assertEqual(pending[0]["action"], "discard")
        record, = self.db.execute("SELECT details FROM events WHERE kind='resume'")
        self.assertIn("changed isolated parent", json.loads(record[0])["jobs"][0]["rejection_v1"])

    def test_clean_parent_without_reported_paths_still_allows_adoption(self):
        self.assertEqual(self.recover_child(), "adopt_or_discard")
        self.assertEqual(self.invoke(dispatch.record, **self.adoption)["status"], "completed")

    def test_adoption_must_match_recovered_paths_even_within_scope(self):
        self.assertEqual(self.recover_child(["two"]), "adopt_or_discard")
        (self.children[1] / "other").write_text("later edit\n")
        event = self.invoke(dispatch.record, **self.adoption)
        self.assertEqual(event["status"], "failed")
        self.assertIn("isolated patch rejected", event["problems"])
        self.assertNotIn("individual_patch_v1", event)
        self.assertEqual(self.file.read_text(), "base\n")
        self.assertFalse((self.root / "other").exists())

    def crash(self, when):
        self.prepare()
        apply = integration._apply

        def stop(root, data, **kwargs):
            if root != self.root or kwargs.get("check"):
                return apply(root, data, **kwargs)
            self.assertTrue(self.db.in_transaction)
            self.assertTrue(self.db.execute("SELECT 1 FROM events WHERE kind='integration_intent_v1'").fetchone())
            if when == "after":
                apply(root, data)
            if when == "partial":
                self.file.write_text("combined\n")
            raise SystemExit

        with patch.object(integration, "_apply", stop), self.assertRaises(SystemExit):
            self.integrate()
        self.assertFalse(self.db.execute("SELECT 1 FROM events WHERE kind='integration_finished_v1'").fetchone())
        return recovery.bundle(self.registry, self.task)

    def takeover(self, view):
        stopped = dict(owner="one", run_id=self.created["run_id"], status="stopped", source="operator")
        self.identity = self.task, "next", 2
        old = life.state(self.db, self.task)["workspace"]["fingerprint"]
        changes = None if view["fingerprint"] == old else dict(fingerprint=view["fingerprint"], source="observed")
        return recovery.resume(self.registry, self.task, "next", 1, stopped=stopped, changes=changes,
                               thread_id="next-parent")

    def test_before_write_takeover_repeats_preflight_and_rechecks_fence(self):
        view = self.crash("before")
        self.assertEqual(view["integration"]["state"], "base")
        self.assert_next_integration("base")
        self.assertEqual(self.takeover(view)["next_action"], "integrate_group")
        with self.assertRaisesRegex(ValueError, "stale"):
            integration.integrate(self.registry, self.task, "one", 1, group_id=self.key)
        with patch.object(integration, "_preflight", wraps=integration._preflight) as preflight:
            self.assertTrue(self.integrate()["green"])
            preflight.assert_called_once()
        self.assertEqual(self.db.execute("SELECT count(*) FROM events WHERE kind='integration_intent_v1'").fetchone()[0], 1)
        self.assertTrue(self.accept()["accepted"])

    def lose_child_before_write(self):
        view = self.crash("before")
        self.children[0].rename(self.home / "lost")
        self.assertEqual(self.takeover(view)["next_action"], "integrate_group")

    def test_before_write_takeover_can_replay_checked_patch_after_checkout_loss(self):
        self.lose_child_before_write()
        index = (self.root / ".git/index").read_bytes()
        self.assertTrue(self.integrate()["green"])
        self.assertEqual(self.file.read_bytes(), b"combined\n")
        self.assertEqual((self.root / "two").read_bytes(), b"new\n")
        self.assertFalse(self.children[0].exists())
        self.assertEqual((self.root / ".git/index").read_bytes(), index)
        self.assertTrue(self.accept()["accepted"])
        for kind in ("integration_intent_v1", "integration_finished_v1"):
            self.assertEqual(self.db.execute("SELECT count(*) FROM events WHERE kind=?", (kind,)).fetchone()[0], 1)

    def test_checkout_loss_before_intent_still_blocks_integration(self):
        self.prepare()
        self.children[0].rename(self.home / "lost")
        with self.assertRaisesRegex(ValueError, "linked checkout"):
            self.integrate()
        self.assertFalse(self.db.execute("SELECT 1 FROM events WHERE kind='integration_intent_v1'").fetchone())
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_checkout_loss_cannot_mask_drift_or_replacement_after_intent(self):
        self.lose_child_before_write()
        self.children[0].symlink_to(self.home / "missing")
        with self.assertRaises(ValueError):
            self.integrate()
        self.children[0].unlink()
        (self.children[1] / "two").write_text("changed\n")
        with self.assertRaisesRegex(ValueError, "incomplete"):
            self.integrate()
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_checkout_loss_requires_both_original_artifacts_and_their_journal_digests(self):
        self.lose_child_before_write()
        request = self.jobs[0]["request_id"]
        for kind in ("patch_start_v1", "individual_patch_v1"):
            with self.subTest(kind=kind):
                key, path = self.db.execute("SELECT id,path FROM artifacts WHERE name=?",
                                            (patches._name(kind, request),)).fetchone()
                artifact = self.registry.root / path
                original = artifact.read_bytes()
                # Preserve the decoded object and even update the mutable catalog.
                # The immutable journal must still authenticate the exact saved bytes.
                def replace(data):
                    artifact.write_bytes(data)
                    self.db.execute("UPDATE artifacts SET size=?,sha256=? WHERE id=?",
                                    (len(data), patches._sha(data), key))

                replace(original + b"\n")
                with self.assertRaisesRegex(ValueError, "tampered patch evidence"):
                    self.integrate()
                replace(original)
        self.registry.event(self.task, "individual_patch_v1", dict(request_id=request, artifact_id="conflict"))
        with self.assertRaisesRegex(ValueError, "tampered patch evidence"):
            self.integrate()
        self.assertFalse(self.db.execute("SELECT 1 FROM events WHERE kind='integration_finished_v1'").fetchone())
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_checkout_loss_requires_original_pin_and_reproducible_modes(self):
        self.lose_child_before_write()
        request = self.jobs[0]["request_id"]
        original, = self.db.execute("SELECT details FROM agents WHERE request_id=?", (request,)).fetchone()
        details = json.loads(original)
        details["patch_start_v1"]["binding"]["path"] = str(self.home / "other")
        self.db.execute("UPDATE agents SET details=? WHERE request_id=?", (json.dumps(details), request))
        with self.assertRaisesRegex(ValueError, "checkout binding"):
            self.integrate()
        self.db.execute("UPDATE agents SET details=? WHERE request_id=?", (original, request))
        mask = 0o077 if (self.children[1] / "two").stat().st_mode & 0o077 else 0o022
        with self.assertRaisesRegex(ValueError, "permission mode mismatch"):
            self.integrate_with_apply_umask(mask)
        self.db.execute("UPDATE work_items SET attempt=attempt+1 WHERE position=1")
        with self.assertRaisesRegex(ValueError, "stale isolated writer attempt"):
            self.integrate()
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_after_write_takeover_finishes_without_another_apply(self):
        view = self.crash("after")
        self.assertEqual(view["integration"]["state"], "applied")
        self.assert_next_integration("applied")
        self.assertEqual(view["next_action"], "integrate_group")
        self.assertEqual(self.takeover(view)["next_action"], "integrate_group")
        with patch.object(integration, "_apply", side_effect=AssertionError):
            self.assertTrue(self.integrate()["green"])
            self.assertTrue(self.integrate()["green"])
        self.assertEqual(self.db.execute("SELECT count(*) FROM events WHERE kind='integration_finished_v1'").fetchone()[0], 1)
        self.assertTrue(self.accept()["accepted"])

    def test_intermediate_requires_inspection_and_never_overwrites(self):
        view = self.crash("partial")
        self.assertEqual(view["integration"]["state"], "intermediate")
        self.assert_next_integration("intermediate")
        self.assertEqual(self.takeover(view)["next_action"], "inspect_integration")
        self.file.write_text("user change\n")
        with patch.object(integration, "_apply", side_effect=AssertionError), self.assertRaisesRegex(
                ValueError, "intermediate"):
            self.integrate()
        with self.assertRaisesRegex(ValueError, "integration"):
            self.invoke(verification.verify)
        self.assertEqual(self.file.read_text(), "user change\n")
        self.assertFalse((self.root / "two").exists())

    def test_drift_after_intent_before_parent_write_is_never_acknowledged(self):
        self.prepare()
        record = life._record

        def intercept(registry, db, row, kind, *args, **kwargs):
            record(registry, db, row, kind, *args, **kwargs)
            if kind == "integration_intent_v1":
                self.file.write_text("concurrent user edit\n")
                self.git("add", "source")

        with patch.object(life, "_record", intercept), self.assertRaisesRegex(ValueError, "before write"):
            self.integrate()
        self.assertEqual(self.git("show", ":source"), "concurrent user edit")
        self.assertFalse((self.root / "two").exists())
        self.assertEqual(recovery.bundle(self.registry, self.task)["next_action"], "inspect_integration")

    def test_tampered_intent_blocks_both_initial_write_and_restart(self):
        self.prepare()
        record = life._record

        def intercept(registry, db, row, kind, details, *args):
            if kind == "integration_intent_v1":
                details = dict(details, operation="0" * 64)
            record(registry, db, row, kind, details, *args)

        with patch.object(life, "_record", intercept), self.assertRaisesRegex(ValueError, "stale integration intent"):
            self.integrate()
        with self.assertRaisesRegex(ValueError, "changed integration intent"):
            self.integrate()
        self.assertFalse(self.db.execute("SELECT 1 FROM events WHERE kind='integration_finished_v1'").fetchone())
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_expired_lease_after_intent_at_final_fence_prevents_parent_write(self):
        self.prepare()
        inspect = life.inspect_bound

        def expire(row, **kwargs):
            current = inspect(row, **kwargs)
            if self.db.in_transaction and self.db.execute(
                    "SELECT 1 FROM events WHERE kind='integration_intent_v1'").fetchone():
                self.db.execute("UPDATE leases SET expires_at=0")
            return current

        with patch.object(life, "inspect_bound", expire), self.assertRaisesRegex(ValueError, "expired lease"):
            self.integrate()
        self.assertTrue(self.db.execute("SELECT 1 FROM events WHERE kind='integration_intent_v1'").fetchone())
        self.assertFalse(self.db.execute("SELECT 1 FROM events WHERE kind='integration_finished_v1'").fetchone())
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_rejection_forbidden_after_intent_even_at_base(self):
        self.crash("before")
        with self.assertRaisesRegex(ValueError, "before integration intent"):
            self.invoke(integration.reject_group, group_id=self.key, reason="too late")
        self.assertTrue(self.integrate()["green"])
        with self.assertRaisesRegex(ValueError, "before integration intent"):
            self.invoke(integration.reject_group, group_id=self.key, reason="already applied")
        self.assertTrue(self.accept()["accepted"])

    def test_drifted_preflight_can_reject_and_retry_without_losing_evidence(self):
        self.prepare(budgets={"max_retries": 1})
        self.assert_next_integration("preflight")
        child = self.children[1] / "two"
        child.write_text("later change\n")
        with self.assertRaisesRegex(ValueError, "incomplete"):
            self.integrate()
        with self.assertRaisesRegex(ValueError, "completed job"):
            self.discard(self.jobs[0])
        artifacts = {key: (self.registry.root / path).read_bytes()
                     for key, path in self.db.execute("SELECT id,path FROM artifacts")}
        group = ("--group-id", self.key, "--reason", "child drift")
        event = self.invoke_cli("reject-group", *self.flags, *group)
        self.assertEqual(event["request_ids"], [job["request_id"] for job in self.jobs])
        journal, = self.db.execute("SELECT details FROM events WHERE kind='integration_rejected_v1'")
        self.assertEqual(json.loads(journal[0]), event)
        self.assertEqual(self.invoke_cli("next", self.task)["next_action"], "preview-group")
        self.invoke_cli("reject-group", *self.flags, *group, error=True)
        with self.assertRaises(ValueError):
            self.integrate()
        for status, raw in self.db.execute("SELECT status,details FROM agents"):
            details = json.loads(raw)
            self.assertEqual(status, "failed")
            self.assertEqual(details["disposition"]["group_id"], self.key)
            self.assertEqual(details["receipt_v1"]["event"]["status"], "completed")
            self.assertIn(details["individual_patch_v1"]["artifact_id"], artifacts)
        self.assertEqual(artifacts, {key: (self.registry.root / path).read_bytes()
                                     for key, path in self.db.execute("SELECT id,path FROM artifacts")})
        self.assertEqual(child.read_text(), "later change\n")
        self.assertEqual((self.children[0] / "source").read_text(), "combined\n")
        self.assertEqual(self.git("status", "--porcelain"), "")
        items = self.db.execute("SELECT status,attempt FROM work_items ORDER BY position LIMIT 2")
        self.assertEqual(list(map(tuple, items)), [("retry", 1), ("retry", 1)])
        with self.assertRaisesRegex(ValueError, "prior implementation"):
            self.reserve("fixer", self.jobs[0]["item_id"])
        retry = self.invoke(dispatch.reserve_group, preview=self.preview(), **self.options)
        self.assertNotEqual(retry["group_id"], self.key)
        self.assertEqual([job["attempt"] for job in retry["requests"]], [2, 2])
        self.assertTrue(set(event["request_ids"]).isdisjoint(job["request_id"] for job in retry["requests"]))

    def test_incompatible_group_rejection_does_not_replenish_retry_budget(self):
        self.start(plan=task(1, ".gitignore") + task(2, "two"), budgets={"max_retries": 0})
        self.launch()
        (self.children[0] / ".gitignore").write_text("two\n")
        (self.children[1] / "two").write_text("new\n")
        for i in (0, 1):
            self.assertEqual(self.finish_child(i)["status"], "completed")
        with self.assertRaisesRegex(ValueError, "unexpected integrated tree"):
            self.integrate()
        self.invoke(integration.reject_group, group_id=self.key, reason="incompatible ignores")
        with self.assertRaisesRegex(ValueError, "retry budget"):
            self.preview()
        self.assertEqual(self.invoke_cli("next", self.task)["next_action"], "checkpoint_budget_exhausted")
        self.assertFalse((self.root / ".gitignore").exists())
        self.assertFalse((self.root / "two").exists())

    def test_rejection_requires_live_owner_clean_baseline_and_intact_attempts(self):
        self.prepare()
        args = dict(group_id=self.key, reason="unusable group")
        with self.assertRaisesRegex(ValueError, "stale"):
            integration.reject_group(self.registry, self.task, "stale", 1, **args)
        self.file.write_text("local\n")
        with self.assertRaisesRegex(ValueError, "dirty parent"):
            self.invoke(integration.reject_group, **args)
        self.assertEqual(self.file.read_text(), "local\n")
        self.file.write_text("base\n")
        mode = self.file.stat().st_mode & 0o777
        self.file.chmod(0o600 if mode != 0o600 else 0o644)
        with self.assertRaisesRegex(ValueError, "base drift"):
            self.invoke(integration.reject_group, **args)
        self.file.chmod(mode)
        self.db.execute("UPDATE work_items SET attempt=attempt+1 WHERE position=2")
        with self.assertRaisesRegex(ValueError, "stale isolated writer attempt"):
            self.invoke(integration.reject_group, **args)
        self.assertFalse(self.db.execute("SELECT 1 FROM agents WHERE status!='completed'").fetchone())
        self.assertFalse(self.db.execute("SELECT 1 FROM work_items WHERE status='retry'").fetchone())
        self.assertFalse(self.db.execute("SELECT 1 FROM events WHERE kind='integration_rejected_v1'").fetchone())
        self.db.execute("UPDATE work_items SET attempt=attempt-1 WHERE position=2")
        self.registry.event(self.task, "execution_group_v1", dict(group_id="newer"))
        with self.assertRaisesRegex(ValueError, "latest settled"):
            self.invoke(integration.reject_group, **args)

    def test_running_jobs_checks_or_prior_acceptance_block_rejection(self):
        self.start()
        self.launch()
        args = dict(group_id=self.key, reason="cannot integrate")
        (self.children[0] / "source").write_text("changed\n")
        self.assertEqual(self.finish_child(0)["status"], "completed")
        with self.assertRaisesRegex(ValueError, "settled isolated"):
            self.invoke(integration.reject_group, **args)
        (self.children[1] / "two").write_text("new\n")
        self.assertEqual(self.finish_child(1)["status"], "completed")
        self.db.execute("INSERT INTO verifications(id,task_id,run_id,status) VALUES('check',?,?,'running')",
                        (self.task, self.created["run_id"]))
        with self.assertRaisesRegex(ValueError, "verification running"):
            self.invoke(integration.reject_group, **args)
        self.db.execute("UPDATE verifications SET status='interrupted' WHERE id='check'")
        self.db.execute("UPDATE work_items SET accepted_at=1,status='accepted' WHERE position=2")
        with self.assertRaisesRegex(ValueError, "isolated evidence"):
            self.invoke(integration.reject_group, **args)
        self.assertFalse(self.db.execute("SELECT 1 FROM agents WHERE status!='completed'").fetchone())

    def test_rejection_refuses_nonisolated_group(self):
        self.start(plan=task(1, "source"))
        group = self.invoke(dispatch.reserve_group, preview=self.preview(), **self.options)
        self.assertEqual(group["mode"], "sequential")
        job, = group["requests"]
        self.invoke(dispatch.begin_submission, group_id=group["group_id"], request_id=job["request_id"])
        ids = dict(taskId="task", childThreadId="child", childRunId="run", clientRequestId=job["request_id"])
        self.invoke(dispatch.record, request_id=job["request_id"], status="running", structured=True, host=ids)
        self.file.write_text("changed\n")
        target = job["launch"]["target"]
        event = self.report(job, host=ids, settle=True, observed=dict(target, executedModel=target["model"]))
        self.assertEqual(event["status"], "completed")
        with self.assertRaisesRegex(ValueError, "settled isolated"):
            self.invoke(integration.reject_group, group_id=group["group_id"], reason="not isolated")
        self.assertEqual(self.file.read_text(), "changed\n")

    def test_unrepresentable_chmod_settles_failed_before_group_preflight(self):
        self.start()
        self.launch()
        source = self.children[0] / "source"
        source.chmod(0o600 if source.stat().st_mode & 0o777 != 0o600 else 0o644)
        event = self.finish_child(0)
        self.assertEqual(event["status"], "failed")
        self.assertIn("isolated patch rejected", event["problems"])
        self.assertNotIn("individual_patch_v1", event)
        self.assertEqual(self.file.read_bytes(), source.read_bytes())
        self.assertNotEqual(self.file.stat().st_mode, source.stat().st_mode)
