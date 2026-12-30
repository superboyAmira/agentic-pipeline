import json
import os
from unittest.mock import patch

from pipeline import analytics, evals
from tests.test_dispatch import PipelineFixture


class EvalTests(PipelineFixture):
    def test_invalid_timeout_never_creates_an_attempt_or_suite(self):
        for timeout in (True, False, None, -1, 0, 86401, 1.5, "1", float("nan"), float("inf")):
            for command, args in ((evals.run, ("case", "label")), (evals.suite, ("label",))):
                with self.subTest(timeout=timeout, command=command), self.assertRaisesRegex(ValueError, "timeout"):
                    command(self.registry, *args, timeout=timeout)
        self.assertIsNone(self.db.execute("SELECT 1 FROM evals").fetchone())

    def test_isolated_eval_prefix_preserves_runner_checks(self):
        (self.root / "test_skipped.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n def test_a(self): self.skipTest('off')\n")
        result, steps = evals._check(self.root, [dict(name="test", cmd="python3 -m unittest discover")],
                                    10, evals._environment(self.home))
        self.assertIs(result, False)
        self.assertEqual(steps[0]["exit_code"], 0)

    def test_stats_summarizes_all_labels_from_one_query(self):
        for key, label, success in (("a", "before", True), ("b", "after", False), ("c", "before", None)):
            self.db.execute("INSERT INTO evals(id,status,details) VALUES(?,?,?)",
                            (key, "incomplete" if success is None else "passed" if success else "failed",
                             json.dumps(dict(label=label, success=success, cost=None))))
        queries = []
        self.db.set_trace_callback(queries.append)
        try:
            report = analytics.stats(self.registry)["evals"]
        finally:
            self.db.set_trace_callback(None)
        self.assertEqual(sum("from evals" in sql.lower() for sql in queries), 1)
        self.assertEqual(report["runs"], 3)
        self.assertEqual(report["missing"]["cost"], 3)
        self.assertEqual(report["labels"]["before"]["missing"]["success"], 1)
        self.assertEqual(report["measured"], 2)
        self.assertEqual(report["success_rate"], .5)
        self.assertEqual(report["labels"]["before"]["measured"], 1)
        self.assertEqual(report["labels"]["before"]["coverage"], "incomplete")
        self.assertEqual(report["labels"]["after"]["coverage"], "complete")
        self.assertEqual(report["labels"]["before"]["success_rate"], 1)
        self.assertEqual(report["labels"]["after"]["success_rate"], 0)
        for label, summary in report["labels"].items():
            expected = evals.report(self.registry, label)
            expected.pop("results")
            self.assertEqual(summary, expected)

    def test_compare_uses_only_boolean_outcomes_per_case(self):
        for index, (case, label, result) in enumerate((
                ("a", "left", True), ("a", "left", None), ("a", "right", False),
                ("b", "left", None), ("b", "right", True), ("c", "left", False),
                ("c", "right", 1), ("c", "right", "false"))):
            self.db.execute("INSERT INTO evals(id,status,details) VALUES(?,?,?)",
                            (str(index), "passed" if result is True else "failed" if result is False else "incomplete",
                             json.dumps(dict(case=case, label=label, success=result))))
        result = evals.compare(self.registry, "left", "right")
        self.assertEqual(result["left"]["success_rate"], .5)
        self.assertEqual(result["right"]["success_rate"], .5)
        self.assertEqual(result["right"]["missing"]["success"], 2)
        a, b, c = result["comparisons"]
        self.assertEqual((a["case"], a["left"], a["right"], a["delta"]), ("a", 1, 0, -1))
        self.assertEqual((a["left_measured"], a["left_missing"]), (1, 1))
        self.assertEqual((b["case"], b["left"], b["right"], b["delta"]), ("b", None, 1, None))
        self.assertEqual((c["case"], c["left"], c["right"], c["delta"]), ("c", 0, None, None))
        self.assertEqual((c["right_measured"], c["right_missing"]), (0, 2))

    def test_compare_groups_each_side_once(self):
        class SinglePass(list):
            def __iter__(self):
                if getattr(self, "visited", False):
                    raise AssertionError("rescanned comparison results")
                self.visited = True
                return super().__iter__()

        rows = [dict(case=str(i), success=True) for i in range(50)]
        reports = [dict(results=SinglePass(rows)) for _ in range(2)]
        with patch.object(evals, "report", side_effect=reports):
            comparisons = evals.compare(self.registry, "left", "right")["comparisons"]
        self.assertEqual(len(comparisons), len(rows))
        self.assertTrue(all(r["delta"] == 0 for r in comparisons))

    def test_fixed_base_candidate_comparison_and_no_repo_footprint(self):
        head = self.git("rev-parse", "HEAD")
        case = evals.record(self.registry, self.root, "bug", acceptance=[
            "grep -qx fixed source", "test -z \"$UNEXPECTED_VALUE\"", "! git config --get remote.origin.url",
            "test ! -e dirty", "test ! -e \"$HOME/marker\"", "test ! -t 0"])
        self.assertEqual(case["base_sha"], head)
        self.assertEqual(evals.cases(self.registry), [case])
        self.file.write_text("fixed\n")
        self.git("commit", "-qam", "candidate")
        (self.home / "marker").touch()
        (self.root / "dirty").touch()
        before = self.git("status", "--porcelain"), self.git("worktree", "list")
        with patch.dict(os.environ, UNEXPECTED_VALUE="private"):
            original = evals.run(self.registry, "bug", "before")
            candidate = evals.run(self.registry, "bug", "after", candidate="HEAD")
        self.assertEqual(original["candidate_sha"], head)
        self.assertFalse(original["acceptance_pass"], original)
        self.assertTrue(candidate["success"], candidate)
        self.assertEqual(evals.compare(self.registry, "before", "after")["comparisons"][0]["delta"], 1)
        self.assertIsNone(evals.compare(self.registry, "before", "absent")["comparisons"][0]["delta"])
        self.assertEqual(before, (self.git("status", "--porcelain"), self.git("worktree", "list")))
        self.assertEqual(self.file.read_text(), "fixed\n")
        self.assertFalse(self.db.execute("SELECT 1 FROM tasks").fetchone())
        self.assertFalse(self.db.execute("SELECT 1 FROM evals WHERE status='verified'").fetchone())
        self.assertFalse(list(self.registry.root.glob("*/checkout")))

    def test_candidate_cannot_exchange_acceptance_operands_using_links(self):
        (self.root / "bad.py").write_text("import sys\nraise SystemExit(int('--help' not in sys.argv))\n")
        (self.root / "good.py").write_text("pass\n")
        gate, smoke = self.root / "gate.py", self.root / "smoke.py"
        gate.symlink_to("bad.py")
        smoke.symlink_to("good.py")
        self.git("add", "gate.py", "smoke.py", "bad.py", "good.py")
        self.git("commit", "-qm", "Checks")
        evals.record(self.registry, self.root, "links", acceptance=["python3 gate.py", "python3 smoke.py --help"])
        gate.unlink()
        smoke.unlink()
        gate.symlink_to("good.py")
        smoke.symlink_to("bad.py")
        self.git("add", "gate.py", "smoke.py")
        self.git("commit", "-qm", "Exchange script targets")
        with patch.object(evals, "_check", wraps=evals._check) as check:
            result = evals.run(self.registry, "links", "after", candidate="HEAD")
        self.assertEqual(result["status"], "error", result)
        check.assert_not_called()

    def test_candidate_cannot_replace_acceptance_script_before_checks(self):
        script = self.root / "acceptance.py"
        script.write_text("raise SystemExit(1)\n")
        self.git("add", "acceptance.py")
        self.git("commit", "-qm", "acceptance")
        evals.record(self.registry, self.root, "bound", acceptance=["python3 acceptance.py"])
        self.assertFalse(evals.run(self.registry, "bound", "before")["acceptance_pass"])
        script.write_text("pass\n")
        self.git("commit", "-qam", "stub")
        with patch.object(evals, "_check", wraps=evals._check) as check:
            result = evals.run(self.registry, "bound", "after", candidate="HEAD")
        self.assertEqual(result["status"], "error", result)
        self.assertIsNone(result["success"])
        check.assert_not_called()

    def test_repository_check_cannot_replace_acceptance_script(self):
        (self.root / "acceptance.py").write_text("raise SystemExit(1)\n")
        self.configure("""python3 -c 'open("acceptance.py", "w").write("pass")'""")
        self.git("add", "acceptance.py")
        self.git("commit", "-qam", "change acceptance during checks")
        evals.record(self.registry, self.root, "drift", acceptance=["python3 acceptance.py"])
        with patch.object(evals, "_check", wraps=evals._check) as check:
            result = evals.run(self.registry, "drift", "v")
        self.assertEqual(result["status"], "error", result)
        self.assertTrue(result["verify_pass"])
        self.assertIsNone(result["acceptance_pass"])
        self.assertEqual(check.call_count, 1)

    def test_missing_acceptance_and_changed_rules(self):
        (self.root / "plan.md").write_text("Task")
        evals.record(self.registry, self.root, "empty", plan=self.root / "plan.md")
        result = evals.run(self.registry, "empty", "v")
        self.assertTrue(result["verify_pass"], result)
        self.assertIsNone(result["success"])
        self.configure("false")
        self.git("commit", "-qam", "changed checks")
        unsafe = evals.run(self.registry, "empty", "v", candidate="HEAD")
        self.assertEqual(unsafe["status"], "error")
        self.assertIsNone(unsafe["verify_pass"])
        report = evals.report(self.registry)
        self.assertIsNone(report["success_rate"])
        self.assertEqual(report["coverage"], "unknown")
        self.assertEqual(report["measured"], 0)
        self.assertEqual(report["missing"]["success"], 2)
        self.assertEqual(report["missing"]["acceptance_pass"], 2)
        self.assertEqual(report["missing"]["cost"], 2)
        self.assertIsNone(evals.report(self.registry, "unknown")["success_rate"])

    def test_invalid_input_and_failed_repository_gate(self):
        for cmd in ("git push", "rm source", "t3 project add .", " ", "echo password=<PASSWORD_2>"):
            with self.assertRaises(ValueError):
                evals.record(self.registry, self.root, "bad", acceptance=[cmd])
        with self.assertRaises(ValueError):
            evals.record(self.registry, self.root, "bad", plan=self.home / "outside.md")
        self.configure("false")
        self.git("commit", "-qam", "failing baseline")
        evals.record(self.registry, self.root, "red", acceptance=["true"])
        with self.assertRaises(ValueError):
            evals.record(self.registry, self.root, "red")
        result = evals.run(self.registry, "red", "v")
        self.assertFalse(result["success"], result)
        self.assertTrue(result["acceptance_pass"])
        self.assertFalse(result["verify_pass"])
        self.assertNotIn("output", json.dumps(result))

    def test_unsafe_link_and_timeout_never_pass(self):
        evals.record(self.registry, self.root, "slow", acceptance=["sleep 10"])
        timed = evals.run(self.registry, "slow", "t", timeout=1)
        self.assertEqual(timed["status"], "incomplete")
        self.assertIsNone(timed["acceptance_pass"])
        (self.root / "redirect").symlink_to(self.file)
        self.git("add", "redirect")
        self.git("commit", "-qm", "external link")
        evals.record(self.registry, self.root, "linked", acceptance=["true"])
        failed = evals.run(self.registry, "linked", "t")
        self.assertEqual(failed["status"], "error")
        self.assertIsNone(failed["success"])
        self.assertIsNone(failed["verify_pass"])

    def test_ordered_suite_manifest_repeatability_and_comparison(self):
        evals.record(self.registry, self.root, "a", acceptance=["true"])
        evals.record(self.registry, self.root, "b", acceptance=["false"])
        first = evals.suite(self.registry, "before", order="reverse", repetitions=2)
        self.assertEqual(first["status"], "failed")
        self.assertEqual(first["failures"], {"failed": 2})
        self.assertEqual([r["case"] for r in first["results"]], ["b", "a"] * 2)
        self.assertEqual([r["id"] for r in first["results"]], first["attempts"])
        report = evals.report(self.registry, "before")
        self.assertEqual(report["suites"][0]["pins"], first["pins"])
        self.assertEqual((report["runs"], report["passed"]), (4, 2))
        with self.assertRaises(ValueError):
            evals.suite(self.registry, "before")
        for args in (dict(names=["a", "a"]), dict(names=["missing"]), dict(repetitions=True)):
            with self.assertRaises(ValueError):
                evals.suite(self.registry, "bad", **args)
        second = evals.suite(self.registry, "after", names=["a"])
        self.assertTrue(second["success"])
        comparison = evals.compare(self.registry, "before", "after")
        self.assertEqual(comparison["comparisons"][0]["delta"], 0)
        self.assertIsNone(comparison["comparisons"][1]["delta"])
        self.assertFalse(evals.unresolved(self.registry))
        self.assertFalse(list(self.registry.root.glob("*/checkout")))

    def test_interrupt_marks_manifest_and_pending_attempts_incomplete(self):
        evals.record(self.registry, self.root, "a", acceptance=["true"])
        def interrupt(registry, case, result, candidate, timeout):
            if result.get("repetition") == 1:
                result.update(verify_pass=True, acceptance_pass=True)
                return
            if result.get("suite_id"):
                stored = self.db.execute("SELECT score,details FROM evals WHERE status='provisional'").fetchone()
                self.assertIsNone(stored["score"])
                self.assertIsNone(json.loads(stored["details"])["success"])
            raise KeyboardInterrupt
        with patch.object(evals, "_evaluate", interrupt):
            with self.assertRaises(KeyboardInterrupt):
                evals.suite(self.registry, "interrupted", repetitions=3)
            with self.assertRaises(KeyboardInterrupt):
                evals.run(self.registry, "a", "alone")
        report = evals.report(self.registry, "interrupted")
        self.assertEqual(report["suites"][0]["status"], "suite_incomplete")
        self.assertEqual(report["runs"], 3)
        self.assertEqual(report["measured"], 0)
        self.assertFalse(evals.unresolved(self.registry))
        self.assertIsNone(evals.report(self.registry, "alone")["success_rate"])
        self.assertTrue(evals.suite(self.registry, "again")["success"])

    def test_crash_rows_block_duplicates_and_require_stopped_evidence(self):
        evals.record(self.registry, self.root, "a", acceptance=["true"])
        with patch.object(evals, "_evaluate", side_effect=RuntimeError), patch.object(
                evals, "_interrupt", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                evals.suite(self.registry, "crash", repetitions=2)
        manifest, attempt, queued = evals.unresolved(self.registry)
        self.assertEqual(queued["status"], "queued")
        with self.assertRaises(ValueError):
            evals.run(self.registry, "a", "again")
        key = manifest["id"]
        proof = dict(id=key, status="stopped", source="host-check", childrenStopped=True)
        for invalid in (None, dict(proof, childrenStopped=1), dict(proof, id="other"), proof):
            with self.assertRaises(ValueError):
                evals.recover(self.registry, key, invalid)
        with patch("os.kill", side_effect=ProcessLookupError):
            with self.assertRaises(ValueError):
                evals.recover(self.registry, attempt["id"], dict(proof, id=attempt["id"]))
            evals.recover(self.registry, key, proof)
            with self.assertRaises(ValueError):
                evals.recover(self.registry, key, proof)
        self.assertFalse(evals.unresolved(self.registry))
        self.assertIsNone(evals.report(self.registry, "crash")["success_rate"])

    def test_replaced_temporary_directory_and_legacy_crash_are_never_deleted(self):
        with self.assertRaises(ValueError):
            with evals._temporary(self.registry) as path:
                path.rename(self.home / "moved")
                path.mkdir()
                (path / "unknown").touch()
        self.assertTrue((path / "unknown").exists())
        self.db.execute("""INSERT INTO evals(id,name,status,details)
                           VALUES('old','old','running','{"case":"old","label":"v","success":true}')""")
        self.assertIsNone(evals.report(self.registry)["success_rate"])
        evals.recover(self.registry, "old", dict(id="old", status="stopped", source="checked", childrenStopped=True))
        self.assertFalse(evals.unresolved(self.registry))
        self.assertTrue((path / "unknown").exists())

    def test_suite_missing_attempt_is_not_complete_or_reused_by_legacy_run(self):
        evals.record(self.registry, self.root, "a", acceptance=["true"])
        def passed(registry, case, result, candidate, timeout):
            result.update(verify_pass=True, acceptance_pass=True)
        with patch.object(evals, "_evaluate", passed):
            manifest = evals.suite(self.registry, "smoke", repetitions=2)
        with self.assertRaises(ValueError):
            evals.run(self.registry, "a", "smoke")
        self.db.execute("DELETE FROM evals WHERE id=?", (manifest["attempts"][1],))
        report = evals.report(self.registry, "smoke")
        self.assertIsNone(report["success_rate"])
        self.assertIsNone(report["suites"][0]["success"])
