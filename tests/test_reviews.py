"""Versioned review evidence against disposable workspaces and synthetic T3 replies."""
import json
import os
from unittest.mock import patch

from pipeline import cli, dispatch, guidance, lifecycle as life, reviews, usage, verification, workflow
from tests.test_dispatch import PipelineFixture


class ReviewTests(PipelineFixture):
    def start_review(self, level="standard", *, impact="logic", filename="helper.py"):
        self.helper = self.root / filename
        self.helper.write_text("# Existing note\nvalue = 42\n")
        self.git("add", filename)
        self.git("commit", "-qm", "helper")
        args = cli.parser().parse_args(["--home", str(self.product), "new", str(self.root),
                                       "--owner", "one", "--goal", "patch", "--mode", "review-only",
                                       "--review-policy", level])
        cli.execute(args)
        self.file.write_text("patch\n")
        self.assertTrue(self.invoke(verification.verify)["green"])
        self.begin("5")
        self.old = self.invoke(verification.review_index, impacts=[impact] if impact else [])

    def revise(self, text="# Clarified note\nvalue = 42\n", impact="comment"):
        self.helper.write_text(text)
        self.assertTrue(self.invoke(verification.verify)["green"])
        self.latest = self.invoke(verification.review_index, impacts=[impact])

    def carry(self, role="documentation"):
        return self.invoke(reviews.carry, role=role, reason="Only independent helper prose changed")

    def test_late_reviewer_model_mismatch_revokes_current_and_carried_evidence(self):
        self.start_review()
        original = self.reserve("documentation")
        self.report(original, host=dict(taskId="doc", childThreadId="doc-thread", changedFiles=[]))
        self.revise()
        self.carry()
        current = self.reserve("testing")
        self.report(current, host=dict(taskId="tests", childThreadId="test-thread"))
        before = guidance.next_action(self.registry, self.task)["coverage"]
        self.assertEqual(before["reviewed"], ["documentation", "testing"])
        self.assertEqual(before["carried"], ["documentation"])

        def turns(database, thread):
            return [dict(thread=thread, turn="one", started=1, ended=2, model="foreign",
                         inputTokens=1, outputTokens=None, cachedInputTokens=None)]

        with patch("pipeline.t3.projection", return_value=self.home), patch.object(usage, "turns", turns):
            writes = self.db.total_changes
            live = guidance.next_action(self.registry, self.task)["coverage"]
            self.assertEqual(live["reviewed"], [])
            self.assertEqual(live["carried"], [])
            self.assertEqual(self.db.total_changes, writes)
            with self.assertRaisesRegex(ValueError, "reviewer evidence"):
                self.carry()
            with self.assertRaisesRegex(ValueError, "documentation.*testing"):
                self.end("5")
            self.assertEqual(self.invoke(usage.refresh)["changed"], 2)
        after = guidance.next_action(self.registry, self.task)["coverage"]
        self.assertEqual(after["reviewed"], [])
        self.assertEqual(after["carried"], [])
        with self.assertRaisesRegex(ValueError, "reviewer evidence"):
            self.carry()
        with self.assertRaisesRegex(ValueError, "documentation.*testing"):
            self.end("5")

    def test_standard_carry_does_not_relabel_or_replace_other_lenses(self):
        self.start_review()
        for role in ("documentation", "simplification"):
            self.report(self.reserve(role))
        self.revise()
        original = self.db.execute("SELECT details FROM agents ORDER BY rowid").fetchall()
        args = cli.parser().parse_args(["--home", str(self.product), "carry", *self.flags,
                                       "--role", "documentation", "--reason", "Independent comment only"])
        record = cli.execute(args)
        self.assertEqual(record["old_proof"]["artifact_id"], self.old["artifact_id"])
        self.assertEqual(record["new_proof"]["artifact_id"], self.latest["artifact_id"])
        self.assertEqual(record["scope"], ["source"])
        self.assertEqual(record["policy"]["version"], 1)
        self.assertTrue(record["reviewer"]["t3_task_id"])
        with self.assertRaisesRegex(ValueError, "duplicate review carry"):
            self.carry()
        self.assertEqual(self.db.execute("SELECT count(*) FROM events WHERE kind='review_carried'").fetchone()[0], 1)
        self.carry("simplification")
        self.assertEqual(original, self.db.execute("SELECT details FROM agents ORDER BY rowid").fetchall())
        for role in ("testing", "quality", "implementation"):
            with self.subTest(role=role), self.assertRaises(ValueError):
                self.carry(role)
        result = guidance.next_action(self.registry, self.task)
        self.assertEqual(result["coverage"]["reviewed"], ["documentation", "simplification"])
        self.assertEqual(result["coverage"]["carried"], ["documentation", "simplification"])
        self.assertEqual(result["brief"]["role"], "testing")
        with self.assertRaisesRegex(ValueError, "implementation, quality, testing"):
            self.end("5")
        for role in ("testing", "quality", "implementation"):
            self.report(self.reserve(role))
        self.assertEqual(self.end("5")["next_step"], "6")

    def test_extended_and_provenance_rechecked_at_consumption(self):
        self.start_review("extended")
        self.report(self.reserve("documentation"))
        self.report(self.reserve("simplification"))
        self.revise()
        with self.assertRaisesRegex(ValueError, "policy"):
            self.carry("simplification")
        self.carry()
        def check(expected):
            current = guidance.next_action(self.registry, self.task)
            self.assertEqual("documentation" in current["coverage"]["reviewed"], expected)
        check(True)
        host = self.db.execute("SELECT t3_task_id FROM agents WHERE role='documentation'").fetchone()[0]
        self.db.execute("UPDATE agents SET t3_task_id='forged' WHERE role='documentation'")
        check(False)
        self.db.execute("UPDATE agents SET t3_task_id=? WHERE role='documentation'", (host,))
        self.decision("impact", "disputed")
        check(False)
        self.resume()
        self.assertEqual(guidance.next_action(self.registry, self.task)["next_action"], "verify")
        with self.assertRaises(ValueError):
            self.carry()

    def test_critical_risk_is_sticky_and_policy_tampering_fails_closed(self):
        self.start_review(impact="financial")
        self.assertEqual(self.old["risk"], "critical")
        self.report(self.reserve("documentation"))
        self.revise()
        with self.assertRaisesRegex(ValueError, "provenance"):
            self.carry()
        self.db.execute("""UPDATE tasks SET details=json_set(details,'$.review_policy.level','standard',
                           '$.review_policy.version',2)""")
        with self.assertRaisesRegex(ValueError, "requirements"):
            self.invoke(verification.verify)

    def test_unclassified_or_forged_evidence_cannot_transfer(self):
        self.start_review(impact=None)
        self.assertEqual(self.old["risk"], "critical")
        self.report(self.reserve("documentation"))
        self.revise()
        self.registry.event(self.task, "review_carried", dict(role="documentation", new_proof=self.latest),
                            run_id=self.latest["run_id"])
        row = life.state(self.db, self.task)
        current = dispatch.inputs(self.registry, row)
        self.db.execute("UPDATE agents SET details=json_set(details,'$.before',json(?))", (json.dumps(current),))
        self.assertEqual(workflow.review_coverage(self.registry, row, dispatch.active(self.db, self.task), current),
                         set())

    def test_changed_dependency_and_test_comment_cannot_transfer(self):
        self.start_review(filename="tests_helper.py")
        self.report(self.reserve("documentation"))
        self.revise()
        with self.assertRaisesRegex(ValueError, "unproven"):
            self.carry()
        self.assertFalse(reviews._unchanged_code(self.root, "tests_helper.py", "", ""))

    def test_code_changes_rejected_even_with_comment_claim(self):
        self.start_review()
        self.report(self.reserve("documentation"))
        self.revise("# Existing note\nvalue = 43\n")
        with self.assertRaisesRegex(ValueError, "unproven"):
            self.carry()

    def test_prose_evidence_requires_same_safe_mode_and_code(self):
        helper = self.root / "helper.py"
        original = "# Existing note\nvalue = 42\n"
        revised = "# Clarified note\nvalue = 42\n"
        helper.write_text(original)
        helper.chmod(0o644)
        self.git("add", helper.name)

        def evidence(text, mode):
            helper.write_text(text)
            helper.chmod(mode)
            return dict(dispatch._tree(self.root))[helper.name]

        for mode, other in ((0o600, 0o644), (0o640, 0o600), (0o644, 0o640)):
            with self.subTest(mode=oct(mode)):
                old = evidence(original, mode)
                new = evidence(revised, mode)
                self.assertTrue(reviews._unchanged_code(self.root, helper.name, old, new))
                changed_mode = evidence(revised, other)
                self.assertFalse(reviews._unchanged_code(self.root, helper.name, old, changed_mode))
                self.assertFalse(reviews._unchanged_code(self.root, helper.name, old, new))
                code = evidence("# Clarified note\nvalue = 43\n", mode)
                self.assertFalse(reviews._unchanged_code(self.root, helper.name, old, code))

        for mode in (0o654, 0o1644):
            with self.subTest(mode=oct(mode)):
                old = evidence(original, mode)
                new = evidence(revised, mode)
                self.assertFalse(reviews._unchanged_code(self.root, helper.name, old, new))

    def test_prose_evidence_rejects_links_and_special_files(self):
        helper = self.root / "helper.py"
        helper.write_text("# Existing note\nvalue = 42\n")
        self.git("add", helper.name)
        old = dict(dispatch._tree(self.root))[helper.name]
        helper.write_text("# Clarified note\nvalue = 42\n")
        new = dict(dispatch._tree(self.root))[helper.name]
        self.assertTrue(reviews._unchanged_code(self.root, helper.name, old, new))
        target = self.root / "target"
        helper.rename(target)
        helper.hardlink_to(target)
        self.assertFalse(reviews._unchanged_code(self.root, helper.name, old, new))
        helper.unlink()
        helper.symlink_to(target)
        self.assertFalse(reviews._unchanged_code(self.root, helper.name, old, new))
        helper.unlink()
        os.mkfifo(helper)
        self.assertFalse(reviews._unchanged_code(self.root, helper.name, old, new))

    def test_risk_classifier_and_policy_matrix(self):
        self.run_task(review_policy="standard")
        row = life.state(self.db, self.task)
        for name in ("payments.py", "authz.py", "migrations/v2.sql", "api/handler.py", "public.ts",
                     "contract.proto", "critical.py", "uncertain.py"):
            index = dict(files={name: "M"}, comparison=dict(patch="", omitted=[]), impacts=["logic"])
            reviews.classify(self.registry, row, index, ["logic"], [])
            self.assertEqual(index["risk"], "critical", name)
        for level in ("strict", "critical"):
            with patch.object(reviews, "selected", return_value=reviews.policy(level, "full")):
                with self.assertRaisesRegex(ValueError, "policy"):
                    reviews._record(self.registry, row, dict(name="5"), {}, "documentation", "external note")
        for step in ("3", "6", "7", "8"):
            with self.assertRaisesRegex(ValueError, "policy"):
                reviews._record(self.registry, row, dict(name=step), {}, "documentation", "external note")

    def test_legacy_strict_receipts_remain_usable_without_reuse(self):
        original = life._record

        def legacy(registry, db, row, kind, details, current=None):
            if kind == "new":
                details = {k: v for k, v in details.items() if k != "review_policy"}
            original(registry, db, row, kind, details, current)

        with patch.object(life, "_record", legacy):
            self.start_review("strict")
        self.report(self.reserve("documentation"))
        row = life.state(self.db, self.task)
        self.assertIsNone(reviews.selected(self.registry, row))
        self.assertEqual(guidance.next_action(self.registry, self.task)["coverage"]["reviewed"], ["documentation"])
        self.revise()
        with self.assertRaisesRegex(ValueError, "policy"):
            self.carry()
        with self.assertRaisesRegex(ValueError, "documentation"):
            self.end("5")

    def test_material_and_configuration_changes_revoke_carry(self):
        self.start_review()
        self.report(self.reserve("documentation"))
        self.revise()
        self.carry()
        self.call("reviews", *self.flags, "--name", "additional", "--content", "new evidence")
        self.assertFalse(guidance.next_action(self.registry, self.task)["coverage"]["carried"])
        self.call("config", *self.flags, "--scope", "local", "--value", '{"timeout_s":30}')
        self.assertEqual(guidance.next_action(self.registry, self.task)["next_action"], "verify")
        with self.assertRaisesRegex(ValueError, "review index"):
            self.carry()

    def test_cosmetic_only_round_and_grouped_confirmed_fixes(self):
        self.start_review("strict")
        self.assertEqual(self.old["risk"], "ordinary")
        key = self.invoke(workflow.finding, severity="info", summary="spelling", suggestion=True)["finding_id"]
        self.invoke(workflow.verdict, finding_id=key, verdict="advisory", reason="optional")
        with self.assertRaisesRegex(ValueError, "cosmetic"):
            self.invoke(workflow.bump, counter="review_rounds", reason="style")
        with self.assertRaisesRegex(ValueError, "cosmetic"):
            self.reserve("fixer", files=["source"])
        with self.assertRaisesRegex(ValueError, "cosmetic"):
            self.invoke(verification.review_index)
        confirmed = []
        for summary in ("first change", "second change"):
            finding = self.invoke(workflow.finding, severity="major", summary=summary, path="source")
            confirmed.append(finding["finding_id"])
            self.invoke(workflow.verdict, finding_id=confirmed[-1], verdict="confirmed", reason="required")
        self.assertEqual(workflow.fix_groups(self.db, self.task), [dict(path="source", findings=confirmed)])
        self.assertEqual(self.invoke(workflow.bump, counter="review_rounds", reason="fix")["value"], 1)
