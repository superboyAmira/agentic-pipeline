import json
from unittest.mock import patch

from pipeline import checks, cli, dispatch, lifecycle as life, recovery, settings, verification, workspace
from pipeline.artifacts import read_artifact, read_task_artifact
from tests.test_dispatch import PipelineFixture
from tests.test_t3 import capabilities, task


class VerificationTests(PipelineFixture):
    def setUp(self):
        super().setUp()
        self.run_task()

    def verify(self, **kwargs):
        return self.invoke(verification.verify, **kwargs)

    def green(self):
        return verification.require_green(self.registry, verification.snapshot(self.registry, self.task))

    def test_verify_reinspects_three_times_and_saves_full_metadata_only_after_checks(self):
        remote = "https://example.org/repo"
        self.git("config", "remote.origin.url", remote)
        self.file.write_text("changed\n")
        with (patch.object(workspace, "_git", wraps=workspace._git) as git,
              patch.object(workspace, "_fingerprint", wraps=workspace._fingerprint) as fingerprint):
            self.assertTrue(self.verify()["green"])
        self.assertEqual(fingerprint.call_count, 3)
        self.assertLessEqual(git.call_count, 11)
        recorded = life.state(self.db, self.task)["workspace"]
        self.assertEqual(recorded["remote"], remote)
        self.assertTrue(recorded["dirty"])
        self.assertEqual(recorded, workspace.inspect_workspace(self.root))

    def test_settings_and_snapshot_recheck_bound_branch(self):
        with patch.object(workspace, "_git", wraps=workspace._git) as git:
            config = settings.effective_config(self.registry, self.task)
            proof = verification.snapshot(self.registry, self.task)
        self.assertEqual(proof["config"], config["digest"])
        self.assertLessEqual(git.call_count, 6)
        self.git("switch", "-q", "-c", "other")
        for inspect in (settings.effective_config, verification.snapshot):
            with self.subTest(inspect=inspect), self.assertRaisesRegex(ValueError, "identity"):
                inspect(self.registry, self.task)

    def test_runner_evidence_must_be_present_and_consistent_at_parent_gate(self):
        config = dict(steps=[dict(name="test", cmd="python3 -m unittest -v")])
        row = dict(name="test", status="pass", exit_code=0)
        result = dict(status="pass", green=True, partial=False, failed=[], not_run=[], steps=[row])
        self.assertEqual(verification._verdict(result, "full", config), "fail")
        stream = checks.Inventory(["unittest"])
        stream.feed(b"test_a (a.T.test_a) ... ok\nRan 1 test in 0.01s\nOK\n")
        row["inventory"] = stream.finish()
        self.assertEqual(verification._verdict(result, "full", config), "pass")
        row["inventory"]["executed"] = 0
        self.assertEqual(verification._verdict(result, "full", config), "fail")

    def test_only_full_latest_parent_run_counts(self):
        self.verify()
        self.green()
        for options in ({"local": True}, {"only": "test"}):
            with self.subTest(options=options):
                result = self.verify(**options)
                self.assertFalse(result["green"])
                self.assertEqual(result["status"], "partial")
                with self.assertRaises(ValueError):
                    self.green()
        self.file.write_text("trailing  \n")
        self.assertEqual(self.verify()["status"], "fail")
        self.file.write_text("base\n")
        with self.assertRaises(ValueError):
            self.green()

    def test_fingerprint_and_effective_configuration(self):
        self.verify()
        self.file.write_text("edit")
        with self.assertRaises(ValueError):
            self.green()
        self.file.write_text("base\n")
        self.call("config", *self.flags, "--scope", "local", "--value", '{"timeout_s":11}')
        digest = self.call("config", self.task)["digest"]
        row = life.state(self.db, self.task)
        self.assertEqual(dispatch.inputs(self.registry, row)["config"], digest)
        self.assertEqual(verification.snapshot(self.registry, self.task)["config"], digest)
        with self.assertRaises(ValueError):
            self.green()

    def test_green_requires_matching_intact_check_artifact(self):
        self.begin("4")
        self.verify()
        first = self.db.execute("SELECT artifact_id FROM verifications").fetchone()[0]
        key = self.verify()["verification_id"]
        artifact = self.db.execute("""SELECT a.* FROM artifacts a JOIN verifications v
                                      ON v.artifact_id=a.id WHERE v.id=?""", (key,)).fetchone()
        self.db.execute("UPDATE verifications SET artifact_id=? WHERE id=?", (first, key))
        with self.assertRaisesRegex(ValueError, "mismatched verification"):
            self.green()
        self.db.execute("UPDATE verifications SET artifact_id=? WHERE id=?", (artifact["id"], key))
        self.db.execute("UPDATE artifacts SET kind='text' WHERE id=?", (artifact["id"],))
        with self.assertRaisesRegex(ValueError, "check artifact"):
            self.green()
        self.db.execute("UPDATE artifacts SET kind='check' WHERE id=?", (artifact["id"],))
        self.assertEqual(self.green(), key)
        path = self.registry.root / artifact["path"]
        path.write_text("tampered")
        with self.assertRaisesRegex(ValueError, "corrupt artifact"):
            self.green()
        path.unlink()
        self.assertTrue(recovery.bundle(self.registry, self.task)["checks"]["entries"][0]["stale"])
        with self.assertRaisesRegex(ValueError, "artifact unavailable"):
            self.end("4")

    def test_late_edits_cannot_be_captured_by_accept_or_finish(self):
        self.begin("4")
        job = self.reserve()
        self.report(job)
        self.verify()
        original = dispatch.ready
        def edit_after_ready(*args):
            result = original(*args)
            self.file.write_text("late edit")
            return result
        with patch.object(dispatch, "ready", edit_after_ready), self.assertRaisesRegex(ValueError, "fingerprint"):
            self.invoke(verification.accept, item_id=job["item_id"], reason="checked")
        self.assertIsNone(self.db.execute("SELECT accepted_at FROM work_items").fetchone()[0])
        self.file.write_text("base\n")
        self.invoke(verification.accept, item_id=job["item_id"], reason="checked")
        snapshot = verification.snapshot
        def edit_after_snapshot(*args):
            result = snapshot(*args)
            self.file.write_text("late edit")
            return result
        recorded = self.db.execute("SELECT fingerprint FROM workspaces").fetchone()[0]
        with patch.object(verification, "snapshot", edit_after_snapshot), self.assertRaisesRegex(ValueError, "fingerprint"):
            self.end("4")
        self.assertEqual(self.db.execute("SELECT fingerprint FROM workspaces").fetchone()[0], recorded)
        self.assertEqual(dispatch.active(self.db, self.task)["name"], "4")

    def test_ignored_external_instructions_changed_after_snapshot_block_acceptance(self):
        (self.root / ".git/info/exclude").write_text("AGENTS.md\n")
        self.begin("4")
        job = self.reserve()
        self.report(job)
        self.verify()
        original = dispatch.ready

        def edit_after_selection(*args):
            result = original(*args)
            (self.root / "AGENTS.md").write_text("Additional verification instructions")
            return result

        with patch.object(dispatch, "ready", edit_after_selection), self.assertRaisesRegex(ValueError, "fresh full"):
            self.invoke(verification.accept, item_id=job["item_id"], reason="checked")
        self.assertIsNone(self.db.execute("SELECT accepted_at FROM work_items").fetchone()[0])

    def test_mandatory_check_cannot_be_replaced_before_or_after_first_pass(self):
        original = self.rules.read_text()
        self.configure("true")
        with self.assertRaisesRegex(ValueError, "mandatory repository"):
            self.verify()
        self.assertIsNone(self.db.execute("SELECT 1 FROM verifications").fetchone())
        rules = json.loads(original)
        rules["steps"].append({"name": "added", "cmd": "git diff --cached --check"})
        rules["timeout_s"] = 30
        self.rules.write_text(json.dumps(rules))
        self.assertTrue(self.verify()["green"])
        rules["steps"][0]["optional"] = True
        self.rules.write_text(json.dumps(rules))
        with self.assertRaisesRegex(ValueError, "mandatory repository"):
            self.verify()
        with self.assertRaisesRegex(ValueError, "mandatory repository"):
            self.green()

    def test_mutation_during_check_records_stale_even_if_restored(self):
        runner = checks.run_checks
        def mutate(*args, **kwargs):
            self.assertFalse(self.db.in_transaction)
            result = runner(*args, **kwargs)
            self.file.write_text("changed")
            return result
        with patch.object(checks, "run_checks", mutate):
            self.assertEqual(self.verify()["status"], "stale")
        self.file.write_text("base\n")
        with self.assertRaises(ValueError):
            self.green()

    def test_lost_checkout_or_drift_marks_stale_without_capture(self):
        original = self.db.execute("SELECT details FROM workspaces").fetchone()[0]
        runner = checks.run_checks
        moved = self.home / "moved"
        for drift in ("missing", "branch", "head"):
            def change(*args, **kwargs):
                result = runner(*args, **kwargs)
                if drift == "missing":
                    self.root.rename(moved)
                elif drift == "branch":
                    self.git("switch", "-q", "-c", "other")
                else:
                    self.git("commit", "--allow-empty", "-qm", "different head")
                return result

            with self.subTest(drift=drift), patch.object(checks, "run_checks", change):
                self.assertEqual(self.verify()["status"], "stale")
                self.assertEqual(self.db.execute("SELECT details FROM workspaces").fetchone()[0], original)
                self.assertEqual(recovery.bundle(self.registry, self.task)["next_action"], "restore_recorded_workspace")
                with self.assertRaises(ValueError):
                    self.green()
            if moved.exists():
                moved.rename(self.root)
            elif drift == "branch":
                self.git("switch", "-q", "main")
            self.assertEqual(self.db.execute("SELECT status FROM verifications ORDER BY rowid DESC").fetchone()[0],
                             "stale")

    def test_interrupt_with_lost_checkout_preserves_original_error(self):
        def abort(*args, **kwargs):
            self.root.rename(self.home / "moved")
            raise KeyboardInterrupt

        with patch.object(checks, "run_checks", abort), self.assertRaises(KeyboardInterrupt):
            self.verify()
        self.assertEqual(self.db.execute("SELECT status FROM verifications").fetchone()[0], "interrupted")

    def test_expired_owner_cannot_finalize_lost_checkout(self):
        def abort(*args, **kwargs):
            self.db.execute("UPDATE leases SET expires_at=0")
            self.root.rename(self.home / "moved")
            raise OSError("aborted")

        with patch.object(checks, "run_checks", abort), self.assertRaisesRegex(ValueError, "expired"):
            self.verify()
        self.assertEqual(self.db.execute("SELECT status FROM verifications").fetchone()[0], "running")

    def test_recovery_uses_only_latest_full_pass_and_current_config(self):
        def assert_fresh(fresh):
            bundle = recovery.bundle(self.registry, self.task)
            self.assertEqual(bundle["checks"]["entries"][0]["stale"], not fresh)
            self.assertEqual(bundle["next_action"], "continue" if fresh else "reverify")

        self.verify(local=True)
        assert_fresh(False)
        with patch.object(checks, "run_checks", return_value={"status": "fail"}):
            self.verify()
        assert_fresh(False)
        self.verify()
        assert_fresh(True)
        self.call("config", *self.flags, "--scope", "local", "--value", '{"timeout_s":11}')
        assert_fresh(False)
        self.verify()
        assert_fresh(True)
        self.resume()
        assert_fresh(False)

    def test_config_change_while_running(self):
        runner = checks.run_checks
        def mutate(*args, **kwargs):
            self.call("config", *self.flags, "--scope", "local", "--value", '{"timeout_s":11}')
            return runner(*args, **kwargs)
        with patch.object(checks, "run_checks", mutate):
            self.assertEqual(self.verify()["status"], "stale")

    def test_shared_settings_race_blocks_acceptance(self):
        self.begin("4")
        job = self.reserve()
        self.report(job)
        self.verify()
        ready = dispatch.ready

        def update(*args):
            result = ready(*args)
            self.db.execute("""INSERT INTO config(scope,key,value)
                               VALUES('organization','verify','{"timeout_s":42}')""")
            return result

        with patch.object(dispatch, "ready", update), self.assertRaisesRegex(ValueError, "fresh full"):
            self.invoke(verification.accept, item_id=job["item_id"], reason="stale")
        self.assertIsNone(self.db.execute("SELECT accepted_at FROM work_items").fetchone()[0])
        self.verify()
        self.invoke(verification.accept, item_id=job["item_id"], reason="reverified")

    def test_shared_settings_change_after_check_snapshot_records_stale(self):
        capture = verification._capture

        def update(*args):
            result = capture(*args)
            if self.db.execute("SELECT 1 FROM verifications WHERE status='running'").fetchone():
                self.db.execute("""INSERT INTO config(scope,key,value)
                                   VALUES('global','verify','{"timeout_s":55}')""")
            return result

        with patch.object(verification, "_capture", update):
            self.assertEqual(self.verify()["status"], "stale")
        with self.assertRaisesRegex(ValueError, "fresh full"):
            self.green()

    def test_interruption_and_resume_cannot_reuse_green(self):
        self.verify()
        with patch.object(checks, "run_checks", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.verify()
        with self.assertRaises(ValueError):
            self.green()
        with patch.object(checks, "run_checks", side_effect=SystemExit), self.assertRaises(SystemExit):
            self.verify()
        with self.assertRaisesRegex(ValueError, "running"):
            self.verify()
        key = self.db.execute("SELECT id FROM verifications WHERE status='running'").fetchone()[0]
        self.invoke(life.pause, reason="switch owner")
        takeover = ("resume", self.task, "--owner", "two", "--generation", "1")
        with self.assertRaisesRegex(ValueError, "running"):
            self.call(*takeover)
        self.assertEqual(self.db.execute("SELECT status FROM verifications WHERE id=?", (key,)).fetchone()[0],
                         "running")
        evidence = [dict(verification_id=key, status="stopped", source="host")]
        self.call(*takeover, "--checks", json.dumps(evidence))
        self.identity = (self.task, "two", 2)
        self.assertEqual(self.db.execute("SELECT status FROM verifications WHERE id=?", (key,)).fetchone()[0],
                         "interrupted")
        self.verify()
        self.green()
        self.resume()
        with self.assertRaises(ValueError):
            self.green()

    def test_no_late_green(self):
        runner = checks.run_checks
        def supersede(*args, **kwargs):
            check_id = self.db.execute("SELECT id FROM verifications WHERE status='running'").fetchone()[0]
            self.invoke(verification.interrupt, verification_id=check_id, reason="host stopped")
            return runner(*args, **kwargs)
        with patch.object(checks, "run_checks", supersede), self.assertRaisesRegex(ValueError, "superseded"):
            self.verify()
        with self.assertRaises(ValueError):
            self.green()

    def test_acceptance_requires_completion_and_fresh_checks(self):
        self.begin("4")
        self.verify()
        job = self.reserve()
        with self.assertRaises(ValueError):
            self.verify()
        self.report(job)
        def accept():
            self.invoke(verification.accept, item_id=job["item_id"], reason="scope and tests checked")
        with self.assertRaises(ValueError):
            accept()
        self.verify()
        self.file.write_text("change")
        with self.assertRaises(ValueError):
            accept()
        self.verify()
        with self.assertRaisesRegex(ValueError, "unattributed"):
            accept()
        self.file.write_text("base\n")
        self.verify()
        accept()
        with self.assertRaises(ValueError):
            accept()
        self.resume()
        self.assertFalse(dispatch.ready(self.registry, self.task))
        with self.assertRaises(ValueError):
            self.invoke(dispatch.reserve, role="implementer", item_id=job["item_id"], files=["source"],
                        capabilities={})

    def test_quick_fixes_extend_only_the_settled_tree(self):
        self.begin("4")
        job = self.reserve()
        self.file.write_text("implemented")
        self.report(job)
        for content in ("corrected", "final"):
            self.assertTrue(self.verify()["green"])
            fix = self.reserve("fixer", job["item_id"], ["source"])
            self.file.write_text(content)
            self.assertEqual(self.report(fix)["status"], "completed")
        self.git("add", "source")
        self.assertTrue(self.verify()["green"])
        with self.assertRaisesRegex(ValueError, "unattributed"):
            self.invoke(verification.accept, item_id=job["item_id"], reason="cannot accept")
        self.git("restore", "--staged", "source")
        self.assertTrue(self.verify()["green"])
        self.invoke(verification.accept, item_id=job["item_id"], reason="checked")


class ProtectedVerificationTests(PipelineFixture):
    def setUp(self):
        super().setUp()
        self.suite = self.root / "test_report.py"
        self.data = self.root / "input.txt"
        self.suite.write_text("import unittest\nfrom pathlib import Path\nclass T(unittest.TestCase):\n"
                              " def test_content(self): self.assertEqual(Path('input.txt').read_text(), '1')\n")
        self.data.write_text("1")
        self.git("add", "test_report.py", "input.txt")
        self.git("commit", "-qm", "Reference data")
        self.step = dict(name="report", cmd="python3 -B -m unittest -v test_report",
                         inventory=dict(tests=["test_report.T.test_content"]),
                         protected_inputs=["test_report.py", "input.txt"])
        self.requirement = dict(obligations=[dict(id="content", step="report",
                                                  tests=["test_report.T.test_content"])])

    def test_protected_fixture_cannot_be_a_writer_scope(self):
        self.db.execute("INSERT INTO config(scope,key,value) VALUES('global','verify',?)",
                        (json.dumps(dict(steps=[self.step])),))
        self.run_task("from-plan", plan=task(1, "input.txt") + task(2, "source"),
                      execution=dict(collective_acceptance=True), acceptance=self.requirement)
        self.decision("plan")
        self.begin("4")
        with self.assertRaisesRegex(ValueError, "protected"):
            dispatch.preview_group(self.registry, self.task, capabilities=capabilities(), host_workspace=self.root)
        with self.assertRaisesRegex(ValueError, "protected"):
            self.reserve(item=dispatch.ready(self.registry, self.task)[0]["item_id"])
        self.assertFalse(self.db.execute("SELECT 1 FROM agents").fetchone())

    def test_settlement_rechecks_protected_inputs_and_preserves_failed_writer(self):
        self.db.execute("INSERT INTO config(scope,key,value) VALUES('global','verify',?)",
                        (json.dumps(dict(steps=[self.step])),))
        self.run_task(acceptance=self.requirement)
        self.begin("4")
        job = self.reserve()
        self.data.write_text("2")
        self.assertIn("changed inputs", self.report(job)["problems"])
        self.assertEqual(self.data.read_text(), "2")
        self.assertEqual(self.db.execute("SELECT status FROM work_items").fetchone()[0], "blocked")

    def test_repository_check_bound_to_critical_obligation_and_fresh_evidence(self):
        self.rules.write_text(json.dumps(dict(steps=[self.step])))
        self.git("commit", "-qam", "Protected check")
        self.run_task(acceptance=self.requirement)
        row = life.state(self.db, self.task)
        self.assertEqual(settings.protected_paths(self.registry, row),
                         {".llm/verify.json", "test_report.py", "input.txt"})
        result = self.invoke(verification.verify)
        self.assertTrue(result["green"], result)
        criteria = result["acceptance"]["criteria"]
        self.assertEqual([(r["id"], r["critical"], r["status"]) for r in criteria],
                         [("content", True, "verified"), ("check/report", True, "verified")])
        proof = verification.snapshot(self.registry, self.task)
        verification.require_green(self.registry, proof, gate=True)
        config = settings.checked_config(self.registry, row)
        result["steps"][0].pop("protected_digest")
        self.assertEqual(verification._verdict(result, "full", config), "fail")
        self.data.write_text("2")
        with self.assertRaisesRegex(ValueError, "mandatory repository"):
            verification.require_green(self.registry, proof, gate=True)
        self.data.write_text("1")
        self.rules.write_text(json.dumps(dict(steps=[dict(self.step, protected_inputs=["test_report.py"])])))
        with self.assertRaisesRegex(ValueError, "mandatory repository"):
            self.invoke(verification.verify)

    def test_project_inputs_pinned_before_first_run_and_checked_at_gate(self):
        self.db.execute("INSERT INTO config(scope,key,value) VALUES('global','verify',?)",
                        (json.dumps(dict(steps=[self.step])),))
        self.run_task(acceptance=self.requirement)
        for path in (self.suite, self.data):
            original = path.read_bytes()
            path.write_bytes(b"0" * len(original))
            with self.assertRaisesRegex(ValueError, "mandatory verification script"):
                self.invoke(verification.verify)
            path.write_bytes(original)
        self.assertFalse(self.db.execute("SELECT 1 FROM verifications").fetchone())
        self.assertTrue(self.invoke(verification.verify)["green"])
        proof = verification.snapshot(self.registry, self.task)
        self.data.unlink()
        self.data.symlink_to("source")
        with self.assertRaisesRegex(ValueError, "symlink"):
            verification.require_green(self.registry, proof, gate=True)

    def test_bootstrap_content_and_inventory_cannot_be_replaced_after_submission(self):
        self.run_task()
        self.rules.write_text(json.dumps(dict(steps=[dict(name="test", cmd="git diff --check"), self.step])))
        self.assertTrue(self.invoke(verification.verify)["green"])
        self.suite.write_text("import unittest\nclass T(unittest.TestCase):\n def test_content(self): pass\n")
        with self.assertRaisesRegex(ValueError, "mandatory inventory changed"):
            self.invoke(verification.verify)

    def test_protected_input_list_requires_named_mandatory_check_and_literal_files(self):
        for names in ([], "input.txt", ["input.txt"] * 2, ["../input.txt"], ["/tmp/input.txt"],
                      ["no-such-file"], [".git/config"], ["."], ["*.txt"], [None]):
            with self.subTest(names=names), self.assertRaises(ValueError):
                self.run_task(restrictions=dict(steps=[dict(self.step, protected_inputs=names)]))
        for step in (dict(self.step, optional=True), dict(self.step, inventory={}),
                     {k: v for k, v in self.step.items() if k != "inventory"}):
            with self.assertRaises(ValueError):
                self.run_task(restrictions=dict(steps=[step]))
        self.assertFalse(self.db.execute("SELECT 1 FROM tasks").fetchone())


class RepositoryRequirementsTests(PipelineFixture):
    def test_make_and_direct_verification_scripts_are_pinned(self):
        self.configure("make test && sh -c 'bash verify.sh'")
        make = self.root / "Makefile"
        script = self.root / "verify.sh"
        make.write_text("test:\n\tgit diff --check\n")
        script.write_text("git diff --cached --check\n")
        self.git("add", ".llm", "Makefile", "verify.sh")
        self.git("commit", "-qm", "checks")
        self.run_task()
        self.call("config", self.task)
        for path in (make, script):
            original = path.read_text()
            path.write_text("true\n")
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "mandatory repository"):
                self.call("config", self.task)
            path.write_text(original)

    def test_existing_ci_and_script_bodies_are_pinned_without_storing_content(self):
        self.configure("npm run test")
        package = self.root / "package.json"
        scripts = {"test": "npm run unit", "unit": "git diff --check", "pretest": "echo hook"}
        package.write_text(json.dumps({"scripts": scripts}))
        ci = self.root / ".gitlab-ci.yml"
        ci.write_text("test:\n  script: npm run test\n")
        self.git("add", ".llm", "package.json", ".gitlab-ci.yml")
        self.git("commit", "-qm", "checks")
        self.run_task()
        details = self.db.execute("SELECT details FROM tasks").fetchone()[0]
        for body in (*scripts.values(), "npm run test"):
            self.assertNotIn(body, details)
        package.write_text(json.dumps({"version": "2", "scripts": dict(scripts, format="true")}))
        self.call("config", self.task)
        for key in scripts:
            package.write_text(json.dumps({"scripts": {**scripts, key: "true"}}))
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "mandatory repository"):
                self.invoke(verification.verify)
        package.write_text(json.dumps({"scripts": scripts}))
        ci.unlink()
        with self.assertRaisesRegex(ValueError, "mandatory repository"):
            self.invoke(verification.verify)

    def test_bind_pins_clean_linked_tree_not_dirty_source(self):
        self.configure("true")
        proposal = self.run_task()
        linked = self.linked(proposal["host_action"]["args"]["branch"])
        self.call("bind", *self.flags, linked)
        self.assertTrue(self.invoke(verification.verify)["green"])
        (linked / ".llm/verify.json").write_text(self.rules.read_text())
        with self.assertRaisesRegex(ValueError, "mandatory repository"):
            self.invoke(verification.verify)

    def test_detected_script_definition_cannot_be_replaced(self):
        self.rules.unlink()
        package = self.root / "package.json"
        package.write_text(json.dumps({"scripts": {"test": "git diff --check"}}))
        self.git("add", "-A")
        self.git("commit", "-qm", "detected checks")
        self.run_task()
        package.write_text(json.dumps({"scripts": {"test": "true"}}))
        with self.assertRaisesRegex(ValueError, "mandatory repository"):
            self.invoke(verification.verify)


class ReviewIndexTests(PipelineFixture):
    def test_review_only_rejects_empty_scope_and_invalid_bases(self):
        self.git("switch", "-qc", "sibling")
        self.file.write_text("other branch\n")
        self.git("commit", "-qam", "unrelated change")
        self.git("switch", "-q", "main")
        self.git("commit", "--allow-empty", "-qm", "same tree")
        self.run_task("review-only")
        self.invoke(verification.verify)
        self.begin("5")
        for base in (None, "HEAD~1"):
            with self.subTest(base=base), self.assertRaisesRegex(ValueError, "empty review index"):
                self.invoke(verification.review_index, comparison_base=base)
        for base in ("HEAD", "sibling", "missing-commit", "--all", ""):
            with self.subTest(base=base), self.assertRaises(ValueError):
                self.invoke(verification.review_index, comparison_base=base)
        self.assertIsNone(self.db.execute("SELECT 1 FROM artifacts WHERE kind='index'").fetchone())
        with self.assertRaisesRegex(ValueError, "review index"):
            self.reserve("quality")
        with self.assertRaisesRegex(ValueError, "review index"):
            self.end("5")

    def test_cli_committed_range_pinned_through_review_and_local_fixes(self):
        base = self.git("rev-parse", "HEAD")
        self.file.write_text("committed change\n")
        self.git("commit", "-qam", "target")
        head = self.git("rev-parse", "HEAD")
        self.run_task("review-only")
        self.invoke(verification.verify)
        self.begin("5")
        args = cli.parser().parse_args(["--home", str(self.product), "review-index", *self.flags,
                                        "--comparison-base", base])
        result = cli.execute(args)
        self.assertEqual((result["comparison_base"], result["head"]), (base, head))
        index = json.loads(read_artifact(self.registry, result["artifact_id"]))
        self.assertEqual((index["commit"], index["head"]), (base, head))
        self.assertIn("+committed change", index["comparison"]["patch"])
        for role in dispatch.REVIEW["5"]:
            self.report(self.reserve(role))
        self.end("5")
        self.begin("6")
        with self.assertRaisesRegex(ValueError, "range changed"):
            self.invoke(verification.review_index, comparison_base="HEAD~2")
        self.file.write_text("local fix\n")
        (self.root / "staged").write_text("staged fix\n")
        self.git("add", "staged")
        (self.root / "extra").write_text("untracked\n")
        self.invoke(verification.verify)
        result = self.invoke(verification.review_index)
        index = json.loads(read_artifact(self.registry, result["artifact_id"]))
        self.assertEqual((index["commit"], index["head"]), (base, head))
        for text in ("+committed change", "+local fix", "+staged fix", "+untracked"):
            self.assertIn(text, index["comparison"]["patch"])

    def test_changed_index_endpoints_block_dispatch_and_finish(self):
        self.run_task("review-only")
        self.file.write_text("local fix")
        self.invoke(verification.verify)
        self.begin("5")
        self.invoke(verification.review_index)
        step = dispatch.active(self.db, self.task)
        for field in ("comparison_base", "head"):
            details = json.loads(step["details"])
            details["index"][field] = self.git("rev-parse", "HEAD~1")
            self.db.execute("UPDATE steps SET details=? WHERE id=?", (json.dumps(details), step["id"]))
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "review index"):
                self.reserve("quality")
            with self.assertRaisesRegex(ValueError, "review index"):
                self.end("5")

    def test_project_settings_change_before_dispatch_blocks_review(self):
        self.run_task("review-only")
        self.file.write_text("local fix")
        self.invoke(verification.verify)
        self.begin("5")
        self.invoke(verification.review_index)
        inputs = dispatch.inputs

        def update(registry, row):
            result = inputs(registry, row)
            self.db.execute("""INSERT INTO config(scope,scope_id,key,value)
                               VALUES('project',?,'verify','{"timeout_s":33}')""", (row["project_id"],))
            return result

        with patch.object(dispatch, "inputs", update), self.assertRaisesRegex(ValueError, "fresh full"):
            self.reserve("quality")
        self.assertIsNone(self.db.execute("SELECT 1 FROM agents").fetchone())

    def test_reverify_cannot_reuse_index_after_fixes_config_or_takeover(self):
        self.run_task("review-only")
        self.file.write_text("change for review")
        self.invoke(verification.verify)
        self.begin("5")
        self.invoke(verification.review_index)
        self.report(self.reserve("quality"))
        fix = self.reserve("fixer", files=["source"])
        self.file.write_text("updated")
        self.assertEqual(self.report(fix)["status"], "completed")
        for change in ("fix", "config", "run"):
            if change == "config":
                self.call("config", *self.flags, "--scope", "local", "--value", '{"timeout_s":11}')
            elif change == "run":
                self.resume()
            self.assertTrue(self.invoke(verification.verify)["green"])
            with self.subTest(change=change):
                with self.assertRaisesRegex(ValueError, "review index"):
                    self.reserve("quality")
                with self.assertRaisesRegex(ValueError, "review index"):
                    self.end("5")
            latest = self.invoke(verification.review_index)
        self.assertEqual(self.report(self.reserve("quality"))["status"], "completed")
        path = self.db.execute("SELECT path FROM artifacts WHERE id=?", (latest["artifact_id"],)).fetchone()[0]
        (self.registry.root / path).unlink()
        with self.assertRaisesRegex(ValueError, "artifact unavailable"):
            self.reserve("implementation")
        with self.assertRaisesRegex(ValueError, "artifact unavailable"):
            self.end("5")

    def test_index_is_private_and_bound_to_current_step(self):
        self.run_task("review-only")
        self.file.write_text("patch")
        self.invoke(verification.verify)
        self.begin("5")
        result = self.invoke(verification.review_index)
        index = json.loads(read_artifact(self.registry, result["artifact_id"]))
        self.assertIn("patch", index["comparison"]["patch"])
        self.assertEqual(index["since_previous"], ["source"])
        with self.assertRaisesRegex(ValueError, "missing or mismatched task artifact"):
            read_task_artifact(self.registry, self.task, result["artifact_id"], kind="index", name="other.json")
        self.db.execute("UPDATE artifacts SET kind='text' WHERE id=?", (result["artifact_id"],))
        with self.assertRaisesRegex(ValueError, "missing or mismatched index artifact"):
            self.invoke(verification.review_index)
        self.db.execute("UPDATE artifacts SET kind='index' WHERE id=?", (result["artifact_id"],))
        self.file.write_text("changed")
        with self.assertRaises(ValueError):
            self.invoke(verification.review_index)

    def test_batch_unlocks_after_verified_acceptance_only(self):
        self.run_task("from-plan", plan=task(1, "source")+task(2, "second", "1"))
        self.decision("plan")
        self.begin("4")
        job, = self.launch_group()
        self.assertEqual(self.finish_writer(job)["status"], "completed")
        self.assertEqual([i["number"] for i in dispatch.ready(self.registry, self.task)], [1])
        self.assertTrue(self.invoke(verification.verify)["green"])
        self.assertEqual([i["number"] for i in dispatch.ready(self.registry, self.task)], [1])
        self.invoke(verification.accept, item_id=job["item_id"], reason="verified")
        self.assertEqual([i["number"] for i in dispatch.ready(self.registry, self.task)], [2])
