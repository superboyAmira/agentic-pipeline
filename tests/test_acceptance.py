"""Creation pins, check evidence and real workflow gates on private fixtures."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from pipeline import acceptance, cli, lifecycle as life, settings, verification, workflow
from pipeline.registry import Registry
from tests import appercept_content as content
from tests.test_dispatch import PipelineFixture


class ReportContentTests(unittest.TestCase):
    def setUp(self):
        release = dict(release_id="demo", sources=[dict(id="s2"), dict(id="s1")], practices=[
            dict(practice_id="p2", category="a", approved_for_scoring=False, scoring_enabled=False,
                 regression_only=True),
            dict(practice_id="p1", category="a", approved_for_scoring=True, scoring_enabled=True,
                 regression_only=False)], rules=[
            dict(rule_id="r3", category="a", practice_id="p2", source_refs=["s1"]),
            dict(rule_id="r2", category="a", practice_id="p1", source_refs=["s1", "s1"]),
            dict(rule_id="r1", category="a", practice_id="p1", source_refs=["s1"])])
        raw = (json.dumps(release, indent=2) + "\n").encode()
        self.release = release
        self.policies = dict(categories=[dict(category="b"), dict(category="a")])
        self.expected = content.reference(raw, self.policies)
        self.clean = dict(
            release_id="demo", release_sha256=hashlib.sha256(raw).hexdigest(),
            totals=dict(practices=2, active_practices=1, rules=3, active_rules=2, sources=2, active_sources=1),
            practices=[dict(practice_id="p1", category="a", eligible=True, reasons=[], rule_ids=["r1", "r2"]),
                       dict(practice_id="p2", category="a", eligible=False, rule_ids=["r3"],
                            reasons=["unapproved", "disabled", "regression_only"])],
            categories=[dict(category="a", practices=2, active_practices=1, rules=3, active_rules=2),
                        dict(category="b", practices=0, active_practices=0, rules=0, active_rules=0)],
            sources=[dict(source_id="s1", rule_ids=["r1", "r2", "r3"], active_rule_ids=["r1", "r2"]),
                     dict(source_id="s2", rule_ids=[], active_rule_ids=[])])
        self.markdown = f"""# KB coverage

Release ID: demo
Release SHA-256: {self.clean["release_sha256"]}

Inspection does not authorize scoring.

- Practices: 2
- Active practices: 1
- Rules: 3
- Active rules: 2
- Sources: 2
- Active sources: 1

## Practices
| Practice ID | Category | Eligible | Reasons | Rule IDs |
| --- | --- | --- | --- | --- |
| p1 | a | yes | - | r1, r2 |
| p2 | a | no | unapproved, disabled, regression_only | r3 |

## Categories
| Category | Practices | Active practices | Rules | Active rules |
| --- | ---: | ---: | ---: | ---: |
| a | 2 | 1 | 3 | 2 |
| b | 0 | 0 | 0 | 0 |

## Sources
| Source ID | Rule IDs | Active rule IDs |
| --- | --- | --- |
| s1 | r1, r2, r3 | r1, r2 |
| s2 | - | - |
"""

    def test_omitted_regression_flag_and_distinct_active_sources(self):
        for practice in self.release["practices"]:
            del practice["regression_only"]
        raw = json.dumps(self.release).encode()
        self.clean["release_sha256"] = hashlib.sha256(raw).hexdigest()
        self.clean["practices"][1]["reasons"] = ["unapproved", "disabled"]
        report = content.reference(raw, self.policies)
        self.assertEqual(report, self.clean)
        self.assertEqual(report["sources"][0]["active_rule_ids"], ["r1", "r2"])
        self.assertEqual(report["totals"]["active_sources"], 1)

    def test_no_eligible_practices_keeps_all_sources_and_has_no_effective_mutation(self):
        self.release["practices"][1]["regression_only"] = True
        raw = json.dumps(self.release).encode()
        self.clean["release_sha256"] = hashlib.sha256(raw).hexdigest()
        self.clean["totals"].update(active_practices=0, active_rules=0, active_sources=0)
        self.clean["practices"][0].update(eligible=False, reasons=["regression_only"])
        self.clean["categories"][0].update(active_practices=0, active_rules=0)
        self.clean["sources"][0]["active_rule_ids"] = []
        report = content.reference(raw, self.policies)
        clean = content.check_json(report, json.dumps(self.clean))
        with self.assertRaisesRegex(ValueError, "ineffective"):
            content.check_mutations(report, clean)

    def test_cli_controls_and_four_independent_content_failures(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "report.py").write_text(
                "from pathlib import Path\nimport sys\nprint(Path('data.' + sys.argv[1]).read_text())\n")
            (root / "data.json").write_text(json.dumps(self.clean))
            (root / "data.md").write_text(self.markdown)
            cmd = [sys.executable, "report.py"]
            clean = content.check_cli(self.expected, cmd + ["json"], cmd + ["md"], cwd=root)
            with self.assertRaises(subprocess.CalledProcessError):
                content.check_cli(self.expected, cmd + ["missing"], cmd + ["md"], cwd=root)
        self.assertEqual(content.check_mutations(self.expected, clean), [
            ("JSON", "categories", "a", "active_rules"), ("JSON", "sources", "s1", "active_rule_ids"),
            ("JSON", "practices", "p1", "eligible"), ("JSON", "practices", "p1", "rule_ids")])
        for location, payload in content.mutations(clean):
            with self.subTest(location=location):
                changed = json.loads(payload)
                self.assertNotEqual(clean, changed)
                self.assertEqual(clean["totals"], changed["totals"])
                self.assertEqual(changed["practices"][1], clean["practices"][1])
        self.assertEqual(clean, self.clean)
        clean["categories"][0]["active_rules"] = 0
        with self.assertRaisesRegex(ValueError, "ineffective"):
            list(content.mutations(clean))

    def test_wrong_failure_or_timeout_does_not_count_as_detection(self):
        errors = (content.ContentError("JSON", "report", "all", "totals", "wrong failure"),
                  subprocess.TimeoutExpired("report", 1), unittest.SkipTest("not run"))
        for error in errors:
            with patch.object(content, "check_json", side_effect=[self.clean, error]):
                with self.assertRaises(type(error)):
                    content.check_mutations(self.expected, self.clean)
        with patch.object(content, "check_json", return_value=self.clean):
            with self.assertRaisesRegex(AssertionError, "undetected"):
                content.check_mutations(self.expected, self.clean)

    def test_json_shape_types_order_and_safe_diagnostics(self):
        encoded = json.dumps(self.clean)
        for edit in (lambda d: d.pop("release_id"), lambda d: d.update(extra=True),
                     lambda d: d["totals"].update(active_practices=True),
                     lambda d: d["totals"].update(categories=2),
                     lambda d: d["totals"].pop("active_sources"),
                     lambda d: d["totals"].update(active_sources=2),
                     lambda d: d["practices"][0].update(eligible=1),
                     lambda d: d["practices"][0].update(category="arbitrary private data"),
                     lambda d: d["categories"].pop(), lambda d: d["sources"].reverse(),
                     lambda d: d["categories"].append(d["categories"][0]),
                     lambda d: d["sources"][0].update(source_id=""),
                     lambda d: d["practices"].append({}), lambda d: d["practices"].clear(),
                     lambda d: d["sources"][0]["rule_ids"].reverse(),
                     lambda d: d["practices"][0]["rule_ids"].append("r1")):
            data = json.loads(encoded)
            edit(data)
            with self.assertRaises(content.ContentError) as error:
                content.check_json(self.expected, json.dumps(data))
            self.assertNotIn("arbitrary private data", str(error.exception))
        with self.assertRaisesRegex(content.ContentError, "duplicate"):
            content.check_json(self.expected, '{"totals": {},' + encoded[1:])

    def test_markdown_release_and_totals_must_match_once_each(self):
        content.check_markdown(self.expected, self.markdown)
        with self.assertRaisesRegex(content.ContentError, "unexpected total"):
            content.check_markdown(self.expected, self.markdown.replace(
                "## Practices", "- Categories: 2\n\n## Practices"))
        for field, line in (
                ("release_id", "Release ID: demo"),
                ("release_sha256", f'Release SHA-256: {self.clean["release_sha256"]}'),
                ("practices", "- Practices: 2"), ("active_practices", "- Active practices: 1"),
                ("rules", "- Rules: 3"), ("active_rules", "- Active rules: 2"),
                ("sources", "- Sources: 2"), ("active_sources", "- Active sources: 1")):
            wrong = line[:-1] + ("0" if line[-1] != "0" else "1")
            for replacement in ("", wrong, line + "\n" + line):
                with self.subTest(field=field, replacement=replacement):
                    changed = self.markdown.replace(line, replacement, 1)
                    self.assertNotEqual(changed, self.markdown)
                    with self.assertRaises(content.ContentError) as error:
                        content.check_markdown(self.expected, changed)
                    self.assertEqual(error.exception.location, ("Markdown", "report", "all", field))

    def test_markdown_code_blocks_cannot_supply_report_content(self):
        for block in (self.markdown.rstrip(), "Release ID: demo", "- Practices: 2", "## Sources",
                      self.markdown.split("## Categories\n")[1].split("\n\n")[0], "| s2 | - | - |"):
            for prefix in ("    ", "\t", "  \t", "```markdown", "   ~~~~ text"):
                if prefix.isspace():
                    hidden = "\n".join(prefix + line for line in block.splitlines())
                else:
                    hidden = f"{prefix}\n{block}\n{prefix.strip()[0] * 4}"
                with self.subTest(block=block[:20], prefix=prefix), self.assertRaises(content.ContentError):
                    content.check_markdown(self.expected, self.markdown.replace(block, hidden, 1))

    def test_markdown_ignores_unrelated_code_and_allows_shallow_indentation(self):
        example = "   ````md\n```\n~~~\n## Sources\nRelease ID: example\n  `````  \n\n    | example |\n\n"
        report = "\n".join("   " + line for line in self.markdown.splitlines())
        content.check_markdown(self.expected, example + report)

    def test_markdown_html_blocks_cannot_supply_report_content(self):
        categories = self.markdown.split("## Categories\n")[1].split("\n\n")[0]
        for block in (self.markdown.rstrip(), "Release ID: demo", "- Practices: 2",
                      "## Sources", categories, "| s2 | - | - |"):
            for start, end in (("<!--", "-->"), ("<pre>", "</pre>"), ("<script>", "</script>"),
                               ("   <StYle media='print'>", "</STYLE>"), ("<textarea>", "</textarea>")):
                hidden = f"{start}\n{block}\n{end}"
                with self.subTest(block=block[:20], start=start), self.assertRaises(content.ContentError):
                    content.check_markdown(self.expected, self.markdown.replace(block, hidden, 1))

    def test_markdown_partial_and_unclosed_html_cannot_hide_sources(self):
        for start in ("<!-- unfinished", "Notes <!--", "<!-- note --> <!--", "<pre class='sample'>"):
            with self.subTest(start=start), self.assertRaises(content.ContentError):
                content.check_markdown(self.expected, self.markdown.replace("## Sources", start + "\n## Sources"))

    def test_markdown_ignores_unrelated_html_and_keeps_fences_independent(self):
        example = ("<!-- sample -->\n<!--\nRelease ID: example\n<pre>\n-->\n"
                   "<PRE class='example'>\n```\n## Sources\n</pre>\n```html\n<!--\n```\n")
        content.check_markdown(self.expected, example + self.markdown)

    def test_markdown_tables_must_be_contiguous_between_headings(self):
        lines = self.markdown.splitlines()
        for table in content.KEYS:
            header = lines.index("## " + table.capitalize()) + 1
            end = header + 2 + len(self.expected[table])
            with self.subTest(table=table):
                spaced = lines[:header] + [""] + lines[header:end] + [""] + lines[end:]
                content.check_markdown(self.expected, "\n".join(spaced))
            for pos in range(header + 1, end):
                for gap in ("", "   ", "Inspection notes."):
                    with self.subTest(table=table, pos=pos, gap=gap), self.assertRaises(content.ContentError):
                        content.check_markdown(self.expected, "\n".join(lines[:pos] + [gap] + lines[pos:]))

    def test_markdown_cells_are_checked_in_their_own_rows(self):
        for original, changed, field in (
                ("| 3 | 2 |", "| 3 | 0 |", "active_rules"), ("| yes |", "| no |", "eligible"),
                ("| r1, r2 |", "| r2, r1 |", "rule_ids"), ("r3 | r1, r2 |", "r3 | - |", "active_rule_ids"),
                ("| s2 |", "| s1 |", "source_id"), ("| p1 |", "|  |", "practice_id"),
                ("| b | 0", "| b | false", "practices"), ("| a | 2", "| a | 2 | 2", "columns"),
                ("## Practices", "## Categories", "heading"), ("## Sources", "## Missing", "source_id")):
            with self.subTest(field=field), self.assertRaises(content.ContentError) as error:
                content.check_markdown(self.expected, self.markdown.replace(original, changed, 1))
            self.assertEqual(error.exception.location[0], "Markdown")
            self.assertEqual(error.exception.location[3], field)


class CriteriaTests(unittest.TestCase):
    def test_all_creation_modes_and_invalid_inputs(self):
        spec = dict(inventory=[dict(step="test", tests=["case.T.test_a"])],
                    obligations=[dict(id="lint", step="lint", critical=False)])
        for mode in workflow.ORDERS:
            args = cli.parser().parse_args(["new", ".", "--goal", "verify", "--owner", "one", "--mode", mode,
                                            "--acceptance", json.dumps(spec)])
            self.assertEqual(acceptance.validate(args.acceptance, mode), spec)
        entry = dict(id="a", step="test")
        for bad in ({}, None, dict(inventory=[]), dict(inventory=[entry]), dict(inventory=[dict(step="test")]),
                    dict(obligations=[entry, entry]), dict(obligations=[dict(entry, critical=0)]),
                    dict(obligations=[dict(entry, item=True)]), dict(obligations=[dict(entry, item=2)]),
                    dict(obligations=[dict(entry, command="true")]), dict(obligations=[dict(entry, tests=[""])])):
            with self.assertRaises(ValueError):
                acceptance.validate(bad, "quick")

    def test_critical_scope_unavailable_and_rejected_evidence(self):
        value = dict(obligations=[dict(id="global", step="lint"), dict(id="second", step="test", item=2),
                                  dict(id="unknown", step="future", critical=False)])
        config = dict(steps=[dict(name="lint"), dict(name="test")])
        result = dict(steps=[dict(name="lint", status="pass", exit_code=0),
                             dict(name="test", status="fail", exit_code=1)])
        report = acceptance.report(value, config, result, current=True)
        self.assertEqual([row["status"] for row in report["criteria"]], ["verified", "rejected", "unverified"])
        acceptance.require(report, 1)
        for item in (2, None):
            with self.assertRaisesRegex(ValueError, "second"):
                acceptance.require(report, item)
        for current, partial in ((False, False), (True, True)):
            report = acceptance.report(value, config, dict(result, partial=partial), current=current)
            self.assertEqual({row["status"] for row in report["criteria"]}, {"unverified"})
        self.assertEqual(acceptance.report({}, config, result, current=True), dict(configured=False, criteria=[]))

    def test_protected_layers_cannot_lose_inventory(self):
        step = dict(name="test", cmd="python3 -m unittest -v", inventory=dict(tests=["case.T.test_a"]))
        layers = {scope: {} for scope in settings.SCOPES}
        layers["project"] = dict(steps=[step])
        row = dict(path=".", details=dict(restrictions={}, verification_requirements=[],
                                          check_pins=settings.pins(layers, {})))
        layers["local"] = dict(steps=[dict(name="test", cmd="true")])
        with self.assertRaisesRegex(ValueError, "project inventory"):
            settings.resolve_layers(row, layers)
        layers["project"] = {}
        with patch("pipeline.config.resolve_config", return_value=layers["local"]):
            with self.assertRaisesRegex(ValueError, "mandatory verification"):
                settings.resolve_layers(row, layers)


class AcceptanceTests(PipelineFixture):
    def test_absolute_checkout_executable_cannot_authorize_global_obligation(self):
        script = self.root / "verify.sh"
        script.write_text("#!/bin/sh\nexit 1\n")
        script.chmod(0o700)
        self.git("add", "verify.sh")
        self.git("commit", "-qm", "Executable check")
        layer = dict(steps=[dict(name="gate", cmd=str(script))])
        self.db.execute("INSERT INTO config(scope,key,value) VALUES('global','verify',?)", (json.dumps(layer),))
        with self.assertRaisesRegex(ValueError, "absolute project executable"):
            self.run_task(acceptance=dict(obligations=[dict(id="gate", step="gate")]))
        self.assertFalse(self.db.execute("SELECT 1 FROM tasks").fetchone())

    def test_external_obligation_pins_script_before_first_verification(self):
        script = self.root / "verify.sh"
        script.write_text("exit 1\n")
        self.git("add", "verify.sh")
        self.git("commit", "-qm", "External check")
        layer = dict(steps=[dict(name="gate", cmd="bash verify.sh")])
        self.db.execute("INSERT INTO config(scope,key,value) VALUES('global','verify',?)", (json.dumps(layer),))
        self.run_task(acceptance=dict(obligations=[dict(id="gate", step="gate")]))
        script.write_text("true\n")
        with self.assertRaisesRegex(ValueError, "mandatory verification script"):
            self.invoke(verification.verify)
        self.assertFalse(self.db.execute("SELECT 1 FROM verifications").fetchone())
        script.write_text("exit 1\n")
        self.assertFalse(self.invoke(verification.verify)["green"])

    def test_bind_pins_nested_restriction_and_inventory_scripts_from_clean_tree(self):
        for name, body in (("gate.sh", "bash nested.sh"), ("nested.sh", "true"), ("suite.sh", "exit 1")):
            (self.root / name).write_text(body + "\n")
        self.git("add", "gate.sh", "nested.sh", "suite.sh")
        self.git("commit", "-qm", "Verification inputs")
        (self.root / "nested.sh").write_text("exit 1\n")
        layer = dict(steps=[dict(name="suite", cmd="bash suite.sh", inventory=dict(tests=["T.case"]))])
        self.db.execute("INSERT INTO config(scope,key,value) VALUES('organization','verify',?)", (json.dumps(layer),))
        pending = self.run_task(restrictions=dict(steps=[dict(name="gate", cmd="bash gate.sh")]))
        linked = self.linked(pending["host_action"]["args"]["branch"])
        self.invoke(life.bind, linked)
        settings.effective_config(self.registry, self.task)
        for name in ("nested.sh", "suite.sh"):
            path = linked / name
            before = path.read_text()
            path.write_text("echo changed\n")
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "mandatory verification script"):
                self.invoke(verification.verify)
            path.write_text(before)

    def test_serialized_step_pins_survive_resolution_and_reject_replacements_in_each_layer(self):
        acceptance_spec = dict(obligations=[dict(id="lint", step="lint")])
        steps = [dict(name="lint", cmd="git diff --check", timeout=20),
                 dict(name="suite", cmd="python3 -m unittest -v", inventory=dict(tests=["case.T.test_a"]))]
        for scope in ("local", "project", "organization", "global"):
            with self.subTest(scope=scope):
                layers = {key: {} for key in settings.SCOPES}
                layers[scope] = dict(steps=steps)
                pins = json.loads(json.dumps(settings.pins(layers, acceptance_spec)))
                self.assertEqual(pins, [dict(scope=scope, step=step) for step in steps])
                row = dict(path=str(self.root), details=dict(restrictions={}, verification_requirements=[],
                                                             acceptance=acceptance_spec, check_pins=pins))
                resolved = settings.resolve_layers(row, layers)
                self.assertEqual(resolved["acceptance_steps"], ["lint"])
                for index, step in enumerate(steps):
                    self.assertIn(step, resolved["steps"])
                    replaced = json.loads(json.dumps(layers))
                    replaced[scope]["steps"][index]["cmd"] = "git status --short"
                    with self.assertRaisesRegex(ValueError, "mandatory verification input changed"):
                        settings.resolve_layers(row, replaced)

    def test_real_quick_acceptance_needs_pinned_current_names(self):
        self.configure("python3 -B -m unittest discover -v")
        suite = self.root / "test_suite.py"
        suite.write_text("import unittest\nclass T(unittest.TestCase):\n def test_smoke(self): pass\n")
        self.git("add", ".llm", "test_suite.py")
        self.git("commit", "-qm", "Test fixture")
        spec = dict(inventory=[dict(step="test", item=1, tests=["test_suite.T.test_required"])],
                    obligations=[dict(id="extra", step="missing", critical=False)])
        self.new("--mode", "quick", "--acceptance", json.dumps(spec))
        self.assertEqual(life.requirements(self.registry, self.task)["acceptance"], spec)
        self.begin("4")
        result = self.invoke(verification.verify)
        self.assertEqual(result["acceptance"]["criteria"][0]["status"], "rejected")
        with self.assertRaisesRegex(ValueError, "critical acceptance"):
            self.end("4")
        suite.write_text(suite.read_text() + " def test_required(self): pass\n")
        verified = self.invoke(verification.verify)
        self.assertEqual(verified["acceptance"]["criteria"][0]["status"], "verified")
        self.end("4")
        self.begin("4.5")
        self.resume()
        with self.assertRaisesRegex(ValueError, "fresh full"):
            self.end("4.5")
        self.assertEqual(life.requirements(self.registry, self.task)["acceptance"], spec)
        self.invoke(verification.verify)
        self.assertIsNone(self.end("4.5")["next_step"])

    def test_restored_inflight_legacy_has_no_inferred_requirements_but_rejects_skips(self):
        self.configure("python3 -B -m unittest")
        self.git("commit", "-qam", "Legacy check")
        record = life._record

        def legacy(registry, db, row, kind, details, current=None):
            if kind == "new":
                details = {"host_action": None}
            record(registry, db, row, kind, details, current)

        with patch.object(life, "_record", legacy):
            self.new("--mode", "quick", "--constraint", "test_missing was mentioned in old notes")
        self.begin("4")
        self.registry.close()
        self.registry = Registry(self.product)
        self.db = self.registry.db
        self.resume()
        requirements = life.requirements(self.registry, self.task)
        self.assertFalse(requirements["verified"])
        self.assertNotIn("review_retries_v1", requirements)
        suite = self.root / "test_old.py"
        suite.write_text("import unittest\nclass T(unittest.TestCase):\n def test_a(self): self.skipTest('off')\n")
        result = self.invoke(verification.verify)
        self.assertFalse(result["green"])
        self.assertFalse(result["acceptance"]["configured"])
        suite.write_text(suite.read_text().replace("self.skipTest('off')", "pass"))
        self.assertTrue(self.invoke(verification.verify)["green"])
        self.end("4")

    def test_late_repository_step_cannot_satisfy_missing_critical_obligation(self):
        self.run_task(acceptance=dict(obligations=[dict(id="original", step="test"),
                                                   dict(id="late", step="missing")]))
        self.begin("4")
        rules = json.loads(self.rules.read_text())
        rules["steps"].append(dict(name="missing", cmd="true"))
        self.rules.write_text(json.dumps(rules))
        result = self.invoke(verification.verify)
        self.assertTrue(result["green"])
        self.assertEqual([c["status"] for c in result["acceptance"]["criteria"]], ["verified", "unverified"])
        with self.assertRaisesRegex(ValueError, "critical acceptance criterion late"):
            self.end("4")

    def test_delegated_acceptance_needs_item_evidence_even_when_baseline_passed(self):
        self.run_task(acceptance=dict(obligations=[dict(id="first", item=1, step="missing")]))
        self.begin("4")
        job = self.reserve()
        self.report(job)
        self.assertTrue(self.invoke(verification.verify)["green"])
        with self.assertRaisesRegex(ValueError, "critical acceptance criterion first"):
            self.invoke(verification.accept, item_id=job["item_id"], reason="green only")
        self.assertIsNone(self.db.execute("SELECT accepted_at FROM work_items").fetchone()[0])

    def test_terminal_gate_in_each_mode_and_immutable_requirements(self):
        spec = dict(obligations=[dict(id="future", step="missing")])
        self.run_task(acceptance=spec)
        row = life.state(self.db, self.task)
        # Keep the terminal gate real, isolate it from unrelated review and handoff prerequisites.
        with (patch.object(life, "inspect_bound", side_effect=lambda state: state["workspace"]),
              patch.object(workflow, "_review"), patch.object(workflow, "_implementation"),
              patch.object(verification, "require_index")):
            self.call("config", *self.flags, "--scope", "local", "--value",
                      json.dumps(dict(steps=[dict(name="missing", cmd="true")])))
            result = self.invoke(verification.verify)
            self.assertTrue(result["green"])
            self.assertEqual(result["acceptance"]["criteria"][0]["status"], "unverified")
            for mode, order in workflow.ORDERS.items():
                with self.subTest(mode=mode):
                    self.db.execute("UPDATE tasks SET mode=?", (mode,))
                    self.db.execute("DELETE FROM steps")
                    for i, name in enumerate(order):
                        status = "done" if name != order[-1] else "in_progress"
                        self.db.execute("INSERT INTO steps(id,run_id,task_id,name,status,position) VALUES(?,?,?,?,?,?)",
                                        (name, row["run_id"], self.task, name, status, i))
                    with self.assertRaisesRegex(ValueError, "critical acceptance"):
                        self.end(order[-1])
            self.db.execute("UPDATE tasks SET details=json_remove(details,'$.acceptance')")
            with self.assertRaisesRegex(ValueError, "requirements digest"):
                self.invoke(verification.verify)

    def test_legacy_findings_and_duplicate_conflicts_require_individual_verdicts(self):
        self.run_task()
        self.begin("4")
        with patch.object(life, "inspect_bound", side_effect=lambda state: state["workspace"]):
            def finding(severity, **extra):
                return self.invoke(workflow.finding, severity=severity, summary="test", **extra)["finding_id"]

            def disposition(key, verdict="advisory", reason="reviewed"):
                return self.invoke(workflow.verdict, finding_id=key, verdict=verdict, reason=reason)

            self.db.execute("INSERT INTO findings(id,task_id,status,severity) VALUES('old',?,'open','minor')",
                            (self.task,))
            with self.assertRaises(ValueError):
                disposition("old")
            disposition("old", "rejected")
            for severity in ("major", "critical", "blocker"):
                with self.assertRaises(ValueError):
                    finding(severity, suggestion=True)
            root = finding("major")
            with self.assertRaises(ValueError):
                finding("minor", duplicate_of=root)
            with self.assertRaises(ValueError):
                finding("major", duplicate_of="unknown")
            other = finding("critical", duplicate_of=root)
            groups = workflow.stage_report(self.registry, self.task)["finding_groups"]
            self.assertEqual(groups, [dict(root=root, severity="critical", members=[
                dict(id=root, status="open"), dict(id=other, status="open")])])
            disposition(root, "rejected")
            with self.assertRaisesRegex(ValueError, "open findings"):
                self.end("4")
            disposition(other, "confirmed")
            with self.assertRaises(ValueError):
                disposition(other)
            disposition(other, "rejected")
            advisory = finding("minor", suggestion=True)
            with self.assertRaises(ValueError):
                disposition(advisory, reason=" ")
            disposition(advisory)
            proof = verification.snapshot(self.registry, self.task)
            workflow.require_findings(self.db, self.task, proof)
            for field in ("config", "plan_id", "run_id", "head", "fingerprint", "workspace_id", "layers"):
                with self.assertRaisesRegex(ValueError, "stale advisory"):
                    workflow.require_findings(self.db, self.task, dict(proof, **{field: "changed"}))
            self.call("config", *self.flags, "--scope", "local", "--value", '{"timeout_s":5}')
            self.invoke(verification.verify)
            with self.assertRaisesRegex(ValueError, "stale advisory"):
                self.end("4")
            disposition(advisory, "rejected")
            self.end("4")
