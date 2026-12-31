import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from pipeline import analytics, evals
from tests import appercept_content as content, test_acceptance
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


class MutationReportTests(unittest.TestCase):
    def test_markdown_r2_release_lines_require_one_exact_value_per_field(self):
        fixture = test_acceptance.ReportContentTests()
        fixture.setUp()
        digest = fixture.expected["release_sha256"]
        original = f"Release ID: demo\nRelease SHA-256: {digest}"
        for release, checksum in (("Release ID demo  ", f"SHA-256 {digest}"),
                                  ("- Release ID: demo", f"- Release SHA-256: {digest}")):
            lines = f"{release}\n{checksum}"
            content.check_markdown(fixture.expected, fixture.markdown.replace(original, lines))
            for invalid in (release, checksum, lines.replace("demo", "other"), lines[:-1],
                            f"~~~text\n{lines}\n~~~", f"{release}\n\t{checksum}",
                            f"<!--\n{lines}\n-->", f"{release}\n<pre>\n{checksum}\n</pre>",
                            lines + "\nRelease ID: demo", lines + f"\nSHA-256: {digest}",
                            lines + "\n- Release SHA-256: wrong", lines + "\nRelease ID wrong",
                            lines + "\nOther SHA-256: wrong", lines + "\nRelease hash: wrong",
                            lines + "\n## Other\n| Metric | Count |\n| --- | --- |\n| Rules | 3 |"):
                with self.subTest(invalid=invalid), self.assertRaises(content.ContentError):
                    content.check_markdown(fixture.expected, fixture.markdown.replace(original, invalid))

    def test_markdown_shared_totals_require_one_complete_unambiguous_table(self):
        fixture = test_acceptance.ReportContentTests()
        fixture.setUp()
        digest = fixture.expected["release_sha256"]
        rows = fixture.markdown[fixture.markdown.index("## Practices"):]
        report = f"""# KB coverage
Release ID demo
SHA-256 {digest}

## Totals

| Metric | Count |
| --- | ---: |
| Practices | 2 |
| Active practices | 1 |
| Rules | 3 |
| Active rules | 2 |
| Sources | 2 |
| Active sources | 1 |

{rows}"""
        content.check_markdown(fixture.expected, report)
        totals = report[report.index("## Totals"):report.index("## Practices")]
        for old, new in (
                (totals, f"<!--\n{totals}-->\n"), (totals, f"<script>\n{totals}</script>\n"),
                ("## Totals", "## Other"), ("## Totals", "## Totals\n## Totals"),
                ("## Totals", "```\n## Totals\n```"), ("| Active sources | 1 |", "    | Active sources | 1 |"),
                ("Metric | Count", "Count | Metric"), ("| --- | ---: |", ""),
                ("| --- | ---: |", "\n| --- | ---: |"),
                ("| --- | ---: |", "| --- | --: |"), ("| --- | ---: |", "| --- | --- | --- |"),
                ("| Rules | 3 |", ""), ("| Rules | 3 |", "| Rules | 03 |"),
                ("| Rules | 3 |", "| Rules | 4 |"), ("| Rules | 3 |", "| Rules | 3 | 3 |"),
                ("| Rules | 3 |", "| Rules | 3 |\n| Rules | 3 |"),
                ("| Rules | 3 |", "| Rules | 3 |\n| Other | 3 |"),
                ("## Totals", "- Rules: 3\n## Totals"), ("| Rules | 3 |", "- Rules: 3"),
                ("| Active sources | 1 |", "| Active sources | 1 |\n- Sources: 2"),
                ("| s2 | - | - |", ""), ("| yes |", "| no |")):
            with self.subTest(old=old, new=new), self.assertRaises(content.ContentError):
                content.check_markdown(fixture.expected, report.replace(old, new, 1))

    def test_markdown_requires_one_correct_release_hash_across_both_labels(self):
        fixture = test_acceptance.ReportContentTests()
        fixture.setUp()
        digest = fixture.expected["release_sha256"]
        original = f"Release SHA-256: {digest}"
        wrong = ("1" if digest[0] == "0" else "0") + digest[1:]
        labels = ("Release SHA-256", "SHA-256")
        invalid = ["", f"Other SHA-256: {digest}"]
        for label in labels:
            line = f"{label}: {digest}"
            with self.subTest(label=label):
                content.check_markdown(fixture.expected, fixture.markdown.replace(original, line))
            invalid.extend([f"{label}:", f"{label}: {digest[:-1]}", f"{label}: {wrong}"])
            for second in labels:
                invalid.extend([f"{line}\n{second}: {digest}", f"{line}\n{second}: invalid"])
        for replacement in invalid:
            with self.subTest(replacement=replacement):
                with self.assertRaises(content.ContentError) as error:
                    content.check_markdown(fixture.expected, fixture.markdown.replace(original, replacement))
                self.assertEqual(error.exception.location, ("Markdown", "report", "all", "release_sha256"))

    def test_unknown_injection_is_never_a_miss_or_a_detection(self):
        evidence = [dict(name="a", effective=True, independent=True, feature=False),
                    dict(name="b", effective=True, independent=False, feature=True),
                    dict(name="c", effective=True, independent=True, feature=True),
                    dict(name="d", effective=True, independent=True), dict(name="e", effective=False)]
        result = evals.mutation_report("abcdef", evidence)
        self.assertFalse(result["complete"])
        self.assertEqual(result["feature"], dict(detected=["b", "c"], missed=["a"], unknown=["d", "e", "f"]))
        self.assertEqual(result["independent"]["unknown"], ["e", "f"])
        self.assertEqual(result["independent_only"], ["a"])
        self.assertEqual(result["union"], list("abcd"))
        for invalid in (dict(name="a", effective=False, feature=True), dict(name="b", effective=1),
                        dict(name="c", effective=True, independent=1), dict(name="x", effective=True)):
            with self.assertRaises(ValueError):
                evals.mutation_report("abc", [invalid])
        with self.assertRaises(ValueError):
            evals.mutation_report("abc", evidence[:1] * 2)
        with self.assertRaises(ValueError):
            evals.mutation_report("aa", [])

    def test_row_mutation_ids_keep_their_meaning_in_both_paths_when_reordered(self):
        fixture = test_acceptance.ReportContentTests()
        fixture.setUp()
        base, tables = self._go_source()
        cases = {
            "category-active-rules": ("categories", "a", "active_rules", 0, "r.Categories[idx].A = 0"),
            "source-active-rule-ids": ("sources", "s1", "active_rule_ids", [], "r.Sources[idx].Active = []string{}"),
            "practice-eligible": ("practices", "p1", "eligible", False, "r.Practices[idx].OK = false"),
            "practice-rule-ids": ("practices", "p1", "rule_ids", [], "r.Practices[idx].Rules = []string{}"),
            "exclusion-reasons": ("practices", "p2", "reasons", [], "r.Practices[idx].Why = []string{}"),
        }
        self.assertEqual(content.CATALOGUE, (
            *cases, "empty-category", "active-source-total", "release-hash",
            "rename-release_sha256", "rename-active_sources", "rename-categories", "rename-sources"))
        with patch.object(content, "CATALOGUE", tuple(reversed(content.CATALOGUE))):
            for name, (table, key, field, value, statement) in cases.items():
                with self.subTest(name=name):
                    location, changed = content._mutate(fixture.clean, name)
                    self.assertEqual(location, ("JSON", table, key, field))
                    row = next(row for row in changed[table] if row[content.KEYS[table]] == key)
                    self.assertEqual(json.dumps(row[field]), json.dumps(value))
                    self.assertIn(statement, content._inject(base, name, "render(r)", "r", tables))
            self.assertEqual([location for location, _ in content.mutations(fixture.clean)],
                             [("JSON", table, key, field) for name, (table, key, field, _, _) in cases.items()
                              if name != "exclusion-reasons"])

    def test_twelve_single_defects_are_distinct_and_detected_at_their_own_locations(self):
        fixture = test_acceptance.ReportContentTests()
        fixture.setUp()
        expected = fixture.expected
        clean = content.check_json(expected, json.dumps(fixture.clean))
        content.check_markdown(expected, fixture.markdown)
        outputs = set()
        for name in content.CATALOGUE:
            with self.subTest(name=name):
                location, changed = content._mutate(clean, name)
                self.assertNotEqual(changed, clean)
                self.assertTrue(content.detect(expected, location, changed))
                outputs.add(json.dumps(changed, sort_keys=True))
                if name not in ("active-source-total", "rename-active_sources"):
                    self.assertEqual(changed["totals"], clean["totals"])
        self.assertEqual(len(outputs), 12)
        self.assertEqual(clean, fixture.clean)
        location, changed = content._mutate(clean, "empty-category")
        with self.assertRaises(content.ContentError):
            content.detect(expected, location, dict(changed, release_id="wrong"))
        with patch.object(content, "check_json", return_value=changed):
            self.assertFalse(content.detect(expected, location, changed))
        for name in (*content.ROW_MUTATIONS, "empty-category"):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "ineffective"):
                content._mutate(dict(clean, categories=[], practices=[], sources=[]), name)

    def test_only_one_eligible_row_is_changed_even_with_multiple_candidates(self):
        fixture = test_acceptance.ReportContentTests()
        fixture.setUp()
        clean = fixture.clean
        for table, field in content.KEYS.items():
            clean[table].append(dict(clean[table][0], **{field: "z"}))
        for name in content.ORIGINAL_ROW_MUTATIONS:
            (_, table, _, field), changed = content._mutate(clean, name)
            self.assertNotEqual(changed[table][0][field], clean[table][0][field])
            self.assertEqual(changed[table][1:], clean[table][1:])

    def test_feature_test_evidence_requires_complete_named_go_results(self):
        def result(status, *events):
            return subprocess.CompletedProcess([], status, "\n".join(json.dumps(event) for event in events))

        start = dict(Action="run", Test="TestFeature")
        passed = dict(start, Action="pass")
        failed = dict(start, Action="fail")
        tests = ["TestFeature"]
        self.assertEqual(content._failures(result(0, start, passed, dict(Action="pass")), tests), [])
        self.assertEqual(content._failures(result(1, start, failed, dict(Action="fail")), tests), tests)
        for bad in (result(0, dict(Action="pass")), result(1, start, failed, dict(Action="fail", FailedBuild="x")),
                    result(1, start, failed, dict(Action="fail", Output="panic: unrelated")),
                    result(0, start, dict(start, Action="skip"), dict(Action="pass")),
                    result(1, start, failed, dict(Action="fail", Test="Other")),
                    result(1, start, passed, dict(Action="fail")), result(1, start, failed),
                    result(0, start, passed, dict(Action="pass", Output="ok (cached)"))):
            with self.assertRaises(ValueError):
                content._failures(bad, tests)

    def _go_source(self):
        base = """ID string `json:"release_id"`
Hash string `json:"release_sha256"`
Totals counts `json:"totals"`
Sources int `json:"sources"`
ActiveSources int `json:"active_sources"`
Sources []source `json:"sources"`
Practices []practice `json:"practices"`
Categories []category `json:"categories"`
render(r)"""
        tables = dict(categories='P int `json:"practices"`\nR int `json:"rules"`\nA int `json:"active_rules"`',
                      sources='Active []string `json:"active_rule_ids"`',
                      practices='OK bool `json:"eligible"`\nRules []string `json:"rule_ids"`\nWhy []string `json:"reasons"`')
        return base, tables

    def _prepare_measurement(self):
        fixture = test_acceptance.ReportContentTests()
        fixture.setUp()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        module = self.module = Path(temp.name) / "mvp-0"
        inputs = self.inputs = Path(temp.name) / "inputs"
        for release in ("original", "pilot"):
            kb = inputs / release / "mvp-0/kb"
            kb.mkdir(parents=True)
            (kb / "release.json").write_text(json.dumps(fixture.release, indent=2) + "\n")
            (kb / "category_policies.json").write_text(json.dumps(fixture.policies))
        application = module / "internal/application"
        application.mkdir(parents=True)
        source = self.source = application / "commands_coverage.go"
        base, tables = self._go_source()
        self.base = base
        source.write_text(base)
        for table, fields in tables.items():
            (application / f"coverage_{table}.go").write_text(fields)
        for idx, stem in enumerate(["commands_coverage", *("coverage_" + key for key in tables)]):
            (application / (stem + "_test.go")).write_text(f"func TestCase{idx}(t *testing.T) {{}}")
        self.names = content._feature_tests(application)
        versions = {content._inject(base, name, "render(r)", "r", tables): name for name in content.CATALOGUE}
        self.assertEqual(len(versions), 12)
        self.assertIn('Sources int `json:"sources"`', next(k for k, v in versions.items() if v == "rename-sources"))
        for key, renamed in content.RENAMES.items():
            tag = f'json:"{key}"'
            start = base.rindex(tag)
            self.assertEqual(versions[base[:start] + f'json:"{renamed}"' + base[start + len(tag):]], "rename-" + key)

        def run(args, *, cwd, env, **kwargs):
            self.assertNotEqual(cwd, module)
            self.assertEqual(env["GOPROXY"], "off")
            if args[1] == "env":
                return subprocess.CompletedProcess(args, 0, "modules\ncache\n")
            snapshot = (cwd / source.relative_to(module)).read_text()
            mutation = versions[snapshot] if snapshot != base else None
            if self.intercept:
                override = self.intercept(args, cwd, mutation)
                if override is not None:
                    return override
            if args[1] == "kb-coverage":
                release = args[3].parents[1].name
                if mutation is None:
                    self.controls.append((release, args[-1]))
                    payload = fixture.markdown if args[-1] == "markdown" else json.dumps(fixture.clean)
                else:
                    self.assertEqual((release, args[-1]), ("pilot", "json"))
                    changed = content._mutate(fixture.clean, mutation)[1]
                    payload = json.dumps(changed)
                return subprocess.CompletedProcess(args, 0, payload)
            if args[1] == "test":
                self.assertIn("-count=1", args)
                self.assertEqual(len(self.controls), 4)
                self.tested.append(mutation)
                return self._feature_result(args, self.names[0] if mutation == "active-source-total" else None)
            return subprocess.CompletedProcess(args, 0, "")

        self.fixture = fixture
        self.enterContext(patch.object(content, "INPUT_DIGEST", content._inputs_digest(inputs)))
        self.go = self.enterContext(patch.object(content.subprocess, "run", side_effect=run))

    def _feature_result(self, args, failed):
        events = []
        for test in self.names:
            events.extend([dict(Action="run", Test=test),
                           dict(Action="fail" if test == failed else "pass", Test=test)])
        events.append(dict(Action="fail" if failed else "pass"))
        return subprocess.CompletedProcess(args, int(bool(failed)), "\n".join(map(json.dumps, events)))

    def _measure(self, intercept=None, *, before="render(r)"):
        self.intercept = intercept
        self.controls, self.tested = [], []
        return content.measure(self.module, self.inputs, before=before, report="r")

    def test_measure_validates_both_controls_and_scores_only_verified_injections_in_copy(self):
        self._prepare_measurement()

        def ineffective(args, cwd, mutation):
            if args[1] == "kb-coverage" and mutation == "release-hash":
                return subprocess.CompletedProcess(args, 0, json.dumps(self.fixture.clean))

        result = self._measure(ineffective)
        self.assertEqual(self.source.read_text(), self.base)
        self.assertEqual(self.controls, [(rel, fmt) for rel in ("original", "pilot") for fmt in ("json", "markdown")])
        self.assertEqual(self.tested.count(None), 2)
        self.assertEqual(self.tested.count("active-source-total"), 2)
        self.assertNotIn("release-hash", self.tested)
        self.assertEqual(len(result["injected"]), 11)
        self.assertFalse(result["summary"]["complete"])
        self.assertEqual(result["summary"]["feature"]["unknown"], ["release-hash"])
        self.assertEqual(result["summary"]["feature"]["detected"], ["active-source-total"])
        self.assertEqual(len(result["summary"]["independent_only"]), 10)
        self.assertEqual(result["summary"]["independent"]["detected"], list(content.CATALOGUE))
        (self.inputs / "pilot/mvp-0/kb/release.json").write_text("{}")
        with self.assertRaisesRegex(ValueError, "archive"):
            self._measure()

    def test_measure_verifies_all_twelve_json_injections(self):
        self._prepare_measurement()
        result = self._measure()
        self.assertEqual(result["injected"], list(content.CATALOGUE))
        self.assertTrue(result["summary"]["complete"])
        self.assertEqual(result["summary"]["independent"]["detected"], list(content.CATALOGUE))
        self.assertEqual(result["summary"]["feature"]["detected"], ["active-source-total"])
        self.assertIsNone(self.tested[0])
        self.assertIsNone(self.tested[-1])
        self.assertEqual(self.source.read_text(), self.base)

    def test_measure_checks_rows_independently_for_both_formats_and_releases(self):
        self._prepare_measurement()

        def wrong_row(args, cwd, mutation):
            if args[1] == "kb-coverage" and (args[3].parents[1].name, args[-1]) == (release, fmt):
                if fmt == "json":
                    payload = json.dumps(content._mutate(self.fixture.clean, "category-active-rules")[1])
                else:
                    payload = self.fixture.markdown.replace("| 3 | 2 |", "| 3 | 0 |")
                return subprocess.CompletedProcess(args, 0, payload)

        for release in ("original", "pilot"):
            for fmt in ("json", "markdown"):
                with self.subTest(release=release, fmt=fmt):
                    with self.assertRaises(content.ContentError) as error:
                        self._measure(wrong_row)
                    label = "JSON" if fmt == "json" else "Markdown"
                    self.assertEqual(error.exception.location, (label, "categories", "a", "active_rules"))
                    self.assertFalse(self.tested)

    def test_measure_build_failure_timeout_and_unstable_failure_are_unknown(self):
        self._prepare_measurement()

        def errors(args, cwd, mutation):
            if args[1] == "build" and mutation == "practice-eligible":
                raise subprocess.CalledProcessError(1, args)
            if args[1] == "test" and mutation == "practice-rule-ids":
                raise subprocess.TimeoutExpired(args, 180)
            if args[1] == "test" and mutation == "active-source-total" and mutation in self.tested:
                return self._feature_result(args, self.names[1])

        result = self._measure(errors)
        unknown = {"practice-eligible": "CalledProcessError", "practice-rule-ids": "TimeoutExpired",
                   "active-source-total": "unstable failure"}
        self.assertEqual({r["name"]: r["error"] for r in result["mutations"] if "error" in r}, unknown)
        self.assertEqual(result["summary"]["feature"]["unknown"], list(unknown))
        self.assertFalse(result["summary"]["feature"]["detected"])
        self.assertFalse(result["summary"]["complete"])
        self.assertNotIn("practice-eligible", result["injected"])
        self.assertNotIn("practice-eligible", self.tested)
        self.assertEqual(self.tested.count(None), 2)
        self.assertEqual(self.source.read_text(), self.base)

    def test_measure_rejects_broken_build_and_timeout_on_controls(self):
        self._prepare_measurement()

        def broken_control(args, cwd, mutation):
            if args[1] == command:
                raise error

        for command, error in (("build", subprocess.CalledProcessError(1, "go")),
                               ("test", subprocess.TimeoutExpired("go", 180))):
            with self.subTest(command=command), self.assertRaises(type(error)):
                self._measure(broken_control)
            self.assertFalse(self.tested)

    def test_measure_rejects_post_restore_feature_or_archive_drift(self):
        self._prepare_measurement()

        def drift(args, cwd, mutation):
            if args[1] == "test" and mutation is None and self.tested:
                self.assertEqual((cwd / self.source.relative_to(self.module)).read_text(), self.base)
                if kind == "feature":
                    return self._feature_result(args, self.names[0])
                (cwd.parent / "inputs/extra").write_text("drift")

        for kind in ("feature", "archive"):
            with self.subTest(kind=kind), self.assertRaisesRegex(ValueError, "control drift"):
                self._measure(drift)
            self.assertFalse((self.inputs / "extra").exists())

    def test_measure_rejects_symlinks_before_running_go(self):
        self._prepare_measurement()
        for root in (self.module, self.inputs):
            with self.subTest(root=root):
                link = root / "link"
                link.symlink_to(self.source)
                with self.assertRaisesRegex(ValueError, "symbolic links"):
                    self._measure()
                link.unlink()
        self.go.assert_not_called()

    def test_measure_ambiguous_statement_preserves_only_wire_tag_injections(self):
        self._prepare_measurement()
        result = self._measure(before="Sources ")
        renames = ["rename-" + field for field in content.RENAMES]
        self.assertEqual(result["injected"], renames)
        self.assertEqual(self.tested, [None, *renames, None])
        self.assertEqual(result["summary"]["feature"]["unknown"],
                         [name for name in content.CATALOGUE if name not in renames])
        self.assertFalse(result["summary"]["complete"])
        self.assertEqual(self.source.read_text(), self.base)
