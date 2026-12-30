import json
import os
from unittest.mock import patch

from pipeline import analytics, evals
from tests.test_dispatch import PipelineFixture


class EvalTests(PipelineFixture):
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
