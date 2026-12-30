"""Creation pins, check evidence and real workflow gates on private fixtures."""
import json
import unittest
from unittest.mock import patch

from pipeline import acceptance, cli, lifecycle as life, settings, verification, workflow
from pipeline.registry import Registry
from tests.test_dispatch import PipelineFixture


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
        self.assertFalse(life.requirements(self.registry, self.task)["verified"])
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
