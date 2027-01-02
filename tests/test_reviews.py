"""Versioned review evidence against disposable workspaces and synthetic T3 replies."""
from copy import deepcopy
import hashlib
import io
import json
import os
from unittest.mock import patch

from pipeline import cli, dispatch, guidance, lifecycle as life, receipts, review_packet, reviews, usage, verification, workflow
from pipeline.artifacts import read_artifact
from pipeline.registry import Registry, active_slots, attempt_state
from tests.test_dispatch import PipelineFixture
from tests.test_t3 import capabilities, settled, task


class PacketFixture(PipelineFixture):
    def start(self, text="patch\n", **options):
        self.run_task("review-only", **options)
        self.file.write_text(text)
        self.assertTrue(self.invoke(verification.verify)["green"])
        self.begin("5")
        self.invoke(verification.review_index)

    def native(self, job):
        key = job["request_id"]
        return dict(taskId=key + "-host", clientRequestId=key, childThreadId=key + "-child", childRunId=key + "-run")

    def submit(self, job, *, metrics=None, host=None, summary=None, **reply):
        target = job["launch"]["target"]
        template = json.loads(job["launch"]["task"])["reply"]
        template.update(summary="Reviewed the changed branch and its regression coverage.")
        return self.invoke(dispatch.record, request_id=job["request_id"], structured=True,
                           host=settled(**self.native(job), changedFiles=[], **(host or {})),
                           observed=dict(target, executedModel=target["model"]), metrics=metrics,
                           summary=summary if summary is not None else json.dumps({**template, **reply}))

    def coverage(self):
        return guidance.next_action(self.registry, self.task)["coverage"]["reviewed"]

    def legacy_completion(self, job):
        # Reproduce the old terminal event and its matching reviewer binding.
        with patch.object(dispatch, "_assess_review", return_value=dict(complete=True, missing=[], legacy=True)):
            event = self.report(job, summary="I could not complete the review")
        self.assertEqual(event["status"], "completed")
        self.assertTrue(event["reviewer_v1"]["coverage"]["legacy"])

    def dependency(self, data=b"before\nhelper\nlast\n"):
        path = self.root / "lib" / "helper.go"
        path.parent.mkdir()
        path.write_bytes(data)
        self.git("add", "lib/helper.go")
        self.git("commit", "-qm", "dependency")
        return path

    def expanded(self, *ranges, role="quality", retry_reason=None):
        return self.invoke(dispatch.reserve, role=role, capabilities=capabilities(), retry_reason=retry_reason,
                           review_context=list(ranges) or [dict(path="lib/helper.go", first=2, last=2)])


class RolePacketTests(PacketFixture):
    def tracked(self, files):
        for name, data in files.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(data)
        self.git("add", *files)
        self.git("commit", "-qm", "review context fixtures")

    def transport(self, role, **options):
        return self.invoke(dispatch.reserve, role=role, capabilities=capabilities(),
                           review_transport="direct", **options)

    def test_added_calls_prefer_late_definitions_over_incidental_mentions(self):
        filler = "// unrelated\n" * 120
        self.tracked({**{f"clients/a{i}.go": "store.Fetch(key)\n" for i in range(12)},
                      "lib/unsafe.go": "func Fetch() {}\npassword: |\n  NEVER_SEND\n",
                      "lib/store.go": "// Fetch is used here\n" + filler + "func (s *Store) Fetch(key string) {}\n",
                      "lib/parse.py": "# parse_key\n" + filler + "def parse_key(key): return key\n"})
        self.start("return store.Fetch(parse_key(key))\n", thread_id="parent")
        packet = self.transport("quality")["launch"]["task"]
        excerpts = json.loads(packet)["sections"]["excerpts"]
        self.assertEqual([e["path"] for e in excerpts[:2]], ["lib/parse.py", "lib/store.go"])
        self.assertIn("def parse_key(", excerpts[0]["text"])
        self.assertIn("func (s *Store) Fetch(", excerpts[1]["text"])
        self.assertLessEqual(len(excerpts), 5)
        self.assertNotIn("NEVER_SEND", packet)

    def test_receiver_declaration_and_control_flow_do_not_select_unrelated_go_files(self):
        self.tracked({**{f"lib/a{i}.go": f"func Other{i}() {{ if (true) {{}} }}\n" for i in range(6)},
                      "tests/store_test.go": "func TestSave() { store.Save() }\n"})
        self.start("func (s *Store) Save() { if (s == nil) { return } }\n", thread_id="parent")
        excerpts = json.loads(self.transport("quality")["launch"]["task"])["sections"]["excerpts"]
        self.assertEqual([e["path"] for e in excerpts], ["tests/store_test.go"])

    def test_added_declarations_do_not_exhaust_call_budget(self):
        self.tracked({"lib/records.py": "def validate_record(): pass\n"})
        self.start("".join(f"def test_{i}(): validate_record()\n" for i in range(24)), thread_id="parent")
        excerpts = json.loads(self.transport("quality")["launch"]["task"])["sections"]["excerpts"]
        self.assertEqual([e["path"] for e in excerpts], ["lib/records.py"])

    def test_plan_symbol_selects_definition_after_mandatory_source(self):
        self.tracked({"lib/parser.go": "// parser\n" * 100 + "func ParseRecord() {}\n"})
        plan = task(1, "source") + "Use `ParseRecord` to validate input.\n"
        self.run_task("full", plan=plan, thread_id="parent")
        self.begin("0")
        self.assertTrue(self.invoke(verification.verify)["green"])
        self.end("0")
        for step in ("1", "2"):
            self.begin(step)
            self.end(step)
        self.begin("3")
        body = json.loads(self.transport("plan-review")["launch"]["task"])
        excerpts = body["sections"]["excerpts"]
        self.assertEqual([e["path"] for e in excerpts], ["source", "lib/parser.go"])
        self.assertIn("func ParseRecord(", excerpts[1]["text"])

    def test_role_selection_exact_overrides_and_legacy_packets(self):
        self.tracked({"tests/test_source.py": "from source import changed_behavior\n" + "# test context\n" * 40,
                      "docs/source.md": "# source usage\nDetails for changed_behavior\n",
                      "clients/caller.py": "from source import changed_behavior\nchanged_behavior()\n",
                      "unrelated.py": "unrelated = True\n"})
        self.start("def changed_behavior():\n    return 42\n", thread_id="parent", budgets={"max_parallel": 4})
        testing = json.loads(self.transport("testing")["launch"]["task"])["sections"]
        docs = json.loads(self.transport("documentation")["launch"]["task"])["sections"]
        legacy = json.loads(self.reserve("quality")["launch"]["task"])["sections"]
        explicit = json.loads(self.transport("simplification", review_context=[
            dict(path="clients/caller.py", first=2, last=2)])["launch"]["task"])["sections"]
        self.assertEqual(testing["excerpts"][0]["path"], "tests/test_source.py")
        self.assertEqual(docs["excerpts"][0]["path"], "docs/source.md")
        self.assertIn("clients/caller.py", [entry["path"] for entry in testing["excerpts"]])
        self.assertNotIn("unrelated.py", json.dumps(testing))
        self.assertNotIn("excerpts", legacy)
        self.assertEqual(explicit["excerpts"], [dict(path="clients/caller.py", first=2, last=2,
                                                      text="changed_behavior()\n")])

    def test_optional_context_excludes_large_private_and_untracked_sources(self):
        self.tracked({"clients/caller.py": "from source import changed_behavior\n",
                      "docs/source.md": "source usage\n" + "x" * review_packet.MAX_SOURCE_BYTES,
                      "tests/test_source.py": "from source import changed_behavior\n"
                                              "password: |\n  NEVER_SEND_PRIVATE\n"})
        self.run_task("review-only", thread_id="parent")
        self.file.write_text("def changed_behavior():\n    return 42\n")
        ignored = self.root / "untracked.py"
        ignored.write_text("from source import changed_behavior # NEVER_SEND_UNTRACKED\n")
        (self.root / ".git/info/exclude").write_text("untracked.py\n")
        self.assertTrue(self.invoke(verification.verify)["green"])
        self.begin("5")
        self.invoke(verification.review_index)
        job = self.transport("testing")
        body = json.loads(job["launch"]["task"])
        self.assertEqual(body["gaps"], [])
        self.assertEqual([e["path"] for e in body["sections"]["excerpts"]], ["clients/caller.py"])
        self.assertNotIn("NEVER_SEND", job["launch"]["task"])

    def test_client_keys_are_excluded_from_automatic_and_explicit_context(self):
        self.tracked({"client_key.txt": "source NEVER_SEND_FILE\n",
                      "cli.py": 'client_key = "NEVER_SEND_VALUE"\n',
                      "clients/caller.py": "from source import changed_behavior\n"})
        self.start(thread_id="parent")
        for name, role in (("client_key.txt", "documentation"), ("cli.py", "implementation")):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "review context"):
                self.transport(role, review_context=[dict(path=name, first=1, last=1)])
        packet = self.transport("quality")["launch"]["task"]
        self.assertNotIn("NEVER_SEND", packet)
        self.assertEqual([e["path"] for e in json.loads(packet)["sections"]["excerpts"]], ["clients/caller.py"])

    def test_missing_named_plan_source_requires_partial_review(self):
        self.run_task("full", plan=task(1, "source"), thread_id="parent")
        self.file.unlink()
        self.begin("0")
        self.assertTrue(self.invoke(verification.verify)["green"])
        self.end("0")
        for step in ("1", "2"):
            self.begin(step)
            self.end(step)
        self.begin("3")
        job = self.transport("plan-review")
        body = json.loads(job["launch"]["task"])
        self.assertIn("context", body["reply"]["missing"])
        reply = dict(body["reply"], summary="Reviewed the plan.", missing=[])
        self.assertFalse(review_packet.assess(job["review_packet_v1"], json.dumps(reply))["complete"])

    def test_check_facts_are_current_authenticated_and_free_of_logs(self):
        gofmt = self.home / "gofmt"
        gofmt.write_text("#!/bin/sh\nexit 0\n")
        gofmt.chmod(0o755)
        cli_check = "python3 -c 'import sys; print(\"RAW_STDOUT\"); print(\"RAW_STDERR\", file=sys.stderr)'"
        self.rules.write_text(json.dumps(dict(steps=[dict(name="cli-help", cmd=cli_check),
                                                     dict(name="fmt", cmd="gofmt -l .")])))
        self.git("add", ".llm")
        self.git("commit", "-qm", "run observable check")
        with patch.dict(os.environ, PATH=str(self.home) + os.pathsep + os.environ["PATH"]):
            self.start(thread_id="parent", acceptance=dict(obligations=[dict(id="help", step="cli-help")]))
        job = self.transport("quality")
        body = json.loads(job["launch"]["task"])
        checks = body["sections"]["checks"]
        self.assertEqual(checks["steps"], [
            dict(name="cli-help", status="pass", exit_code=0, streams=dict(stdout=True, stderr=True)),
            dict(name="fmt", status="pass", exit_code=0, streams=dict(stdout=False, stderr=False),
                 format=dict(tool="gofmt", clean=True))])
        self.assertEqual(checks["criteria"], [dict(id="help", step="cli-help", item=None,
                                                 critical=True, status="verified")])
        self.assertNotIn("gofmt -l", job["launch"]["task"])
        self.assertNotIn("RAW_", job["launch"]["task"])
        self.assertIn("reply.packet", body["rules"])
        self.assertNotIn("reinforced_reply", job["review_packet_v1"])
        wrong = dict(body["reply"], packet=body["binding"], summary="Reviewed")
        self.assertEqual(review_packet.assess(job["review_packet_v1"], json.dumps(wrong),
                                              distinguish_invalid=True)["violation"], "invalid reply")
        row = life.state(self.db, self.task)
        before = dispatch.inputs(self.registry, row)
        bound = before["review_context_v1"]["check"]
        stale = review_packet._checks(self.registry, self.task, bound, before=dict(before, fingerprint="stale"))
        self.assertEqual(stale, dict(status="unavailable"))
        self.db.execute("UPDATE verifications SET details=json_set(details,'$.after.head','forged')")
        with self.assertRaisesRegex(ValueError, "mismatched review verification evidence"):
            review_packet._checks(self.registry, self.task, bound, before=before)


class PacketTests(PacketFixture):
    def test_backoff_counts_all_consecutive_verified_ranges(self):
        self.dependency()
        self.start(budgets={"max_retries": 4})
        first, second, third = [dict(path="lib/helper.go", first=n, last=n) for n in (1, 2, 3)]
        reason = "Include another line of the helper"
        for excerpt in (first, second):
            job = self.expanded(excerpt)
            self.assertEqual(self.submit(job, missing=["context"])["status"], "partial")
            self.discard(job)
            if excerpt == first:
                original = job
        for same in (first, dict(first, last=2)):
            with self.assertRaisesRegex(ValueError, "repeated blocker"):
                self.expanded(same, retry_reason=reason)
        self.db.execute("UPDATE agents SET details=json_set(details,'$.launch.task','{}') WHERE request_id=?",
                        (original["request_id"],))
        with self.assertRaisesRegex(ValueError, "repeated blocker"):
            self.expanded(third, retry_reason=reason)
        self.db.execute("UPDATE agents SET details=json_set(details,'$.launch.task',?) WHERE request_id=?",
                        (original["launch"]["task"], original["request_id"]))
        retry = self.expanded(third, retry_reason=reason)
        self.assertEqual(retry["attempt"], 3)
        self.assertEqual(self.submit(retry, missing=["context"])["status"], "partial")
        self.discard(retry)
        with self.assertRaisesRegex(ValueError, "retry budget exhausted for missing_evidence"):
            self.expanded(first, retry_reason=reason)

    def test_repeated_partial_review_requires_new_verified_excerpts_and_reason(self):
        self.dependency()
        self.start()
        ranges = [dict(path="lib/helper.go", first=n, last=n) for n in (1, 2, 3)]
        for _ in range(2):
            job = self.expanded(*ranges[:2])
            self.assertEqual(self.submit(job, missing=["context"])["status"], "partial")
            self.discard(job)
        reason = "Include the final line of the helper"
        for same in (ranges[:2], ranges[1::-1], [dict(ranges[0], last=2)]):
            with self.subTest(ranges=same), self.assertRaisesRegex(ValueError, "repeated blocker"):
                self.expanded(*same, retry_reason=reason)
        with self.assertRaisesRegex(ValueError, "repeated blocker"):
            self.expanded(*ranges)
        with self.assertRaisesRegex(ValueError, "repeated blocker"):
            self.invoke(dispatch.reserve, role="quality", capabilities=capabilities(), retry_reason=reason)
        with self.assertRaisesRegex(ValueError, "incomplete review context"):
            self.expanded(dict(ranges[-1], last=4), retry_reason=reason)
        request = job["request_id"]
        self.db.execute("UPDATE agents SET details=json_set(details,'$.launch.task','{}') WHERE request_id=?",
                        (request,))
        with self.assertRaisesRegex(ValueError, "repeated blocker"):
            self.expanded(*ranges, retry_reason=reason)
        self.db.execute("UPDATE agents SET details=json_set(details,'$.launch.task',?) WHERE request_id=?",
                        (job["launch"]["task"], request))
        retry = self.expanded(*ranges, retry_reason=reason)
        self.assertEqual((retry["attempt"], retry["retry_reason"]), (3, reason))
        self.assertEqual(self.submit(retry)["status"], "completed")

    def test_repeated_partial_review_can_add_first_parent_selected_context(self):
        self.dependency()
        self.start()
        for _ in range(2):
            job = self.reserve("quality")
            self.assertEqual(self.submit(job, missing=["context"])["status"], "partial")
            self.discard(job)
        retry = self.expanded(retry_reason="Add the missing helper")
        self.assertEqual(self.submit(retry, missing=["context"])["status"], "partial")
        self.discard(retry)
        with self.assertRaisesRegex(ValueError, "retry budget"):
            self.expanded(dict(path="lib/helper.go", first=1, last=3), retry_reason="Include all lines")

    def test_excerpts_are_exact_required_and_bound_on_initial_and_amended_review(self):
        self.dependency(b"omit me\r\nhelper\r\nskip me\r\nlast")
        self.start("".join(f"line {n}\n" for n in range(6200)))
        ranges = [dict(path="lib/helper.go", first=n, last=n) for n in (4, 2)]
        job = self.expanded(*ranges)
        body = json.loads(job["launch"]["task"])
        self.assertEqual(body["sections"]["excerpts"], [dict(ranges[0], text="last"),
                                                       dict(ranges[1], text="helper\r\n")])
        self.assertNotIn("omit me", job["launch"]["task"])
        self.assertIn("+line 6199", body["sections"]["diff"])
        self.assertTrue(job["review_packet_v1"]["expanded"])
        self.assertLess(review_packet.INITIAL_BYTES, len(job["launch"]["task"].encode()))
        self.assertLessEqual(len(job["launch"]["task"].encode()), review_packet.MAX_BYTES)
        reply = body.pop("reply")
        self.assertEqual(reply["packet"], review_packet.layers_digest(body))
        self.assertIn("excerpts", reply["covered"])
        reply["covered"].remove("excerpts")
        result = self.submit(job, covered=reply["covered"])
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["review_result_v1"]["missing"], ["excerpts"])
        self.discard(job)
        with self.assertRaisesRegex(ValueError, "parent-selected"):
            self.reserve("quality")
        retry = self.expanded(*ranges)
        self.assertEqual(retry["attempt"], 2)
        self.assertEqual(json.loads(retry["launch"]["task"])["requested"], ["excerpts"])
        self.assertNotEqual(retry["review_packet_v1"]["digest"], reply["packet"])
        self.assertEqual(self.submit(retry)["status"], "completed")
        self.assertEqual(self.coverage(), ["quality"])
        with self.assertRaisesRegex(ValueError, "duplicate"):
            self.expanded(ranges[0])

    def test_review_context_rejects_invalid_paths_ranges_and_hidden_or_untracked_files(self):
        self.dependency()
        self.run_task("review-only")
        (self.root / "alias").symlink_to("lib")
        (self.root / "link").symlink_to("lib/helper.go")
        (self.root / "untracked").write_text("untracked\n")
        self.file.write_text("edited\n")
        self.invoke(verification.verify)
        self.begin("5")
        self.invoke(verification.review_index)
        valid = dict(path="lib/helper.go", first=1, last=2)
        invalid = [dict(valid, path=p) for p in (
            ".git/config", ".GIT/config", ".llm/verify.json", ".hidden", "lib/.private", "secret.txt",
            "api_key.txt", "../source", str(self.file), "lib//helper.go", "lib/./helper.go", "lib/*",
            "alias/helper.go", "link", "untracked", "missing", "source", "lib", None)]
        invalid.extend([None, {}, dict(valid, tools=[]), dict(valid, first=0), dict(valid, first=True),
                        dict(valid, first="1"), dict(valid, last=1.0), dict(valid, last=4), dict(valid, first=3)])
        for spec in invalid:
            with self.subTest(spec=spec), self.assertRaises(ValueError):
                self.expanded(spec)
        with self.assertRaisesRegex(ValueError, "overlapping"):
            self.expanded(valid, dict(valid, first=2))
        with self.assertRaisesRegex(ValueError, "ranges"):
            self.expanded(*([valid] * (review_packet.MAX_RANGES + 1)))
        self.assertFalse(self.db.execute("SELECT 1 FROM agents").fetchone())

    def test_sensitive_binary_and_large_sources_fail_before_reservation(self):
        files = {"private.txt": b"-----BEGIN PRIVATE KEY-----\nNEVER_STORE\n-----END PRIVATE KEY-----",
                 "config.txt": b"visible\npassword=NEVER_STORE\n", "binary": b"ok\n\x00\n",
                 "config.yaml": b"client_key: &example |\n  NEVER_STORE\n",
                 "invalid": b"ok\n\xff\n", "large": b"x" * (review_packet.MAX_SOURCE_BYTES + 1),
                 "long": b"x" * review_packet.MAX_BYTES}
        for name, data in files.items():
            (self.root / name).write_bytes(data)
        self.git("add", *files)
        self.git("commit", "-qm", "fixtures")
        self.start()
        for name in files:
            with self.subTest(name=name), self.assertRaises(ValueError) as error:
                line = 2 if name in ("private.txt", "config.yaml") else 1
                self.expanded(dict(path=name, first=line, last=line))
            self.assertNotIn("NEVER_STORE", str(error.exception))
        self.assertFalse(self.db.execute("SELECT 1 FROM agents").fetchone())

    def test_snapshot_and_directory_swap_during_context_capture(self):
        path = self.dependency()
        self.start()
        original = review_packet._source
        saved = self.root / "saved"
        outside = self.home / "outside"
        outside.mkdir()
        (outside / path.name).write_bytes(path.read_bytes())

        def swap(*args):
            path.parent.rename(saved)
            path.parent.symlink_to(outside)
            try:
                return original(*args)
            finally:
                path.parent.unlink()
                saved.rename(path.parent)

        def drift(*args):
            result = original(*args)
            path.write_text("changed\n")
            return result

        with patch.object(review_packet, "_source", swap), self.assertRaisesRegex(ValueError, "unavailable"):
            self.expanded()
        with patch.object(review_packet, "_source", drift), self.assertRaisesRegex(ValueError, "inputs changed"):
            self.expanded()
        with self.assertRaisesRegex(ValueError, "verification"):
            self.expanded()
        self.assertFalse(self.db.execute("SELECT 1 FROM agents").fetchone())

    def test_inventory_counts_exclude_output_case_names_and_packages(self):
        self.configure("python3 -B -m unittest -v test_example")
        (self.root / "test_example.py").write_text(
            "import unittest\nclass Example(unittest.TestCase):\n"
            "    def test_private_case(self):\n        print('/private/NEVER_STORE')\n")
        self.git("add", ".llm/verify.json", "test_example.py")
        self.git("commit", "-qm", "inventory")
        self.start()
        task_text = self.reserve("testing")["launch"]["task"]
        evidence = json.loads(task_text)["sections"]["checks"]["steps"][0]["inventory"]
        self.assertEqual((evidence["runner"], evidence["passed"], evidence["executed"]), ("unittest", 1, 1))
        self.assertNotIn("NEVER_STORE", task_text)
        self.assertNotIn("test_private_case", task_text)

    def test_context_requires_current_tracked_content_even_with_fresh_verification(self):
        path = self.dependency()
        self.run_task("review-only")
        path.write_text("edited\nhelper\n")
        self.git("add", "lib/helper.go")
        path.write_text("before\nhelper\nlast\n")
        self.invoke(verification.verify)
        self.begin("5")
        self.invoke(verification.review_index)
        with self.assertRaisesRegex(ValueError, "changed or untrusted"):
            self.expanded()

    def test_context_rejects_gaps_and_never_truncates_changed_material(self):
        self.dependency()
        self.start("".join(f"line {n}\n" for n in range(12000)))
        with self.assertRaisesRegex(ValueError, "oversized"):
            self.expanded()
        self.assertFalse(self.db.execute("SELECT 1 FROM agents").fetchone())

    def test_context_does_not_grant_access_to_non_review_roles(self):
        self.run_task("quick")
        self.begin("4")
        item = dispatch.ready(self.registry, self.task)[0]["item_id"]
        with self.assertRaisesRegex(ValueError, "packet review"):
            self.invoke(dispatch.reserve, role="implementer", capabilities=capabilities(), item_id=item,
                        files=["source"], review_context=[dict(path="source", first=1, last=1)])
        self.assertFalse(self.db.execute("SELECT 1 FROM agents").fetchone())

    def test_explicit_context_cannot_use_legacy_attestation_even_with_correct_json(self):
        self.dependency()
        self.start()
        job = self.expanded()
        reply = dict(json.loads(job["launch"]["task"])["reply"], summary="Checked the helper.")
        result = self.report(job, summary=json.dumps(reply))
        self.assertEqual(result["status"], "partial")
        self.assertNotIn("reviewer_v1", result)
        self.discard(job)
        self.assertEqual(self.coverage(), [])

    def start_plan_review(self):
        plan = task(1, "source")
        self.run_task("full", plan=plan, constraints=["Preserve stable output."],
                      restrictions={"instructions": ["Keep the public signature."]})
        self.begin("0")
        self.invoke(verification.verify)
        self.end("0")
        for step in ("1", "2"):
            self.begin(step)
            self.end(step)
        self.begin("3")
        return plan

    def test_uncredited_plan_lens_can_be_replaced_on_same_plan(self):
        self.start_plan_review()
        self.legacy_completion(self.reserve("plan-review"))
        hint = guidance.next_action(self.registry, self.task)
        self.assertEqual(hint["next_action"], "dispatch")
        self.assertEqual((hint["brief"]["lens"], hint["brief"]["attempt"]), ("completeness", 2))
        retry = self.reserve("plan-review")
        self.assertEqual((retry["lens"], retry["attempt"]), ("completeness", 2))
        other = self.reserve("plan-review")
        self.assertEqual((other["lens"], other["attempt"]), ("scope", 1))
        with self.assertRaisesRegex(ValueError, "duplicate plan-review"):
            self.reserve("plan-review")
        self.submit(retry)
        self.submit(other)
        self.assertEqual(self.coverage(), ["plan-review/completeness", "plan-review/scope"])
        with self.assertRaisesRegex(ValueError, "duplicate plan-review"):
            self.reserve("plan-review")

    def test_plan_constraints_and_independent_lens_acknowledgements(self):
        plan = self.start_plan_review()
        first = self.expanded(dict(path="source", first=1, last=1), role="plan-review")
        second = self.reserve("plan-review")
        packet = json.loads(first["launch"]["task"])
        self.assertEqual(packet["lens"], "completeness")
        self.assertEqual(packet["sections"]["plan"], plan)
        self.assertIn("Preserve stable output.", first["launch"]["task"])
        self.assertIn("Keep the public signature.", first["launch"]["task"])
        self.assertEqual(self.submit(first)["status"], "completed")
        wrong = self.submit(second, packet=packet["reply"]["packet"])
        self.assertEqual(wrong["status"], "partial")
        self.assertNotIn("reviewer_v1", wrong)
        self.discard(second)
        self.assertEqual(self.coverage(), ["plan-review/completeness"])

    def test_packet_lifetime_and_reverification_of_same_tree(self):
        self.start(acceptance={"obligations": [dict(id="validate-change", step="test")]})
        job = self.reserve("quality")
        body = json.loads(job["launch"]["task"])
        parts = body["sections"]
        self.assertEqual(parts["files"], ["source"])
        self.assertIn("-base", parts["diff"])
        self.assertIn("+patch", parts["diff"])
        self.assertEqual(parts["criteria"]["obligations"][0]["id"], "validate-change")
        self.assertEqual(parts["checks"]["steps"], [dict(name="test", status="pass")])
        self.assertNotIn("git diff --check", job["launch"]["task"])
        self.assertEqual(self.submit(job)["status"], "completed")
        self.assertEqual(self.coverage(), ["quality"])
        self.invoke(verification.verify)
        self.assertEqual(self.coverage(), [])
        fresh = self.reserve("quality")
        self.assertEqual(self.submit(fresh, packet=body["reply"]["packet"])["status"], "partial")

    def test_packet_mutation_at_launch_and_after_completion(self):
        self.start()
        job = self.reserve("testing")
        self.db.execute("UPDATE agents SET details=json_remove(details,'$.review_packet_v1')")
        with self.assertRaisesRegex(ValueError, "route"):
            self.submit(job)
        self.db.execute("UPDATE agents SET details=json_set(details,'$.review_packet_v1',json(?))",
                        (json.dumps(job["review_packet_v1"]),))
        self.assertEqual(self.submit(job)["status"], "completed")
        self.db.execute("UPDATE agents SET details=json_set(details,'$.launch.task','changed')")
        self.assertEqual(self.coverage(), [])

    def test_stale_check_artifact_blocks_native_result(self):
        self.start()
        job = self.reserve("quality")
        path, = self.db.execute("SELECT path FROM artifacts WHERE kind='check'").fetchone()
        (self.registry.root / path).write_text("{}")
        event = self.submit(job)
        self.assertIn("changed inputs", event["problems"])
        self.assertNotIn("reviewer_v1", event)

    def test_older_frozen_policy_retains_its_original_receipt_contract(self):
        original = life._record

        def legacy(registry, db, row, kind, details, current=None):
            if kind == "new":
                details["routing_v1"].pop("review_packet_v1")
            original(registry, db, row, kind, details, current)

        with patch.object(life, "_record", legacy):
            self.start()
        with self.assertRaisesRegex(ValueError, "packet review"):
            self.expanded()
        job = self.reserve("testing")
        self.assertNotIn("task", job["launch"])
        self.assertEqual(self.report(job)["status"], "completed")
        self.assertEqual(self.coverage(), ["testing"])

    def test_packet_flag_alone_requires_authentication_of_historical_receipts(self):
        original = life._record

        def without_policy(registry, db, row, kind, details, current=None):
            if kind == "new":
                details.pop("review_policy")
            original(registry, db, row, kind, details, current)

        with patch.object(life, "_record", without_policy):
            self.start()
        job = self.reserve("testing")
        # The old unbound JSON path stored complete=True without a legacy marker.
        reply = self.packet_receipt(job)["summary"]
        with patch.object(dispatch, "_assess_review", return_value=dict(complete=True, missing=[])):
            self.assertEqual(self.report(job, summary=reply)["status"], "completed")
        self.assertEqual(self.coverage(), [])
        self.assertEqual(self.report(self.reserve("quality"))["status"], "completed")
        self.assertEqual(self.coverage(), ["quality"])

    def test_missing_coverage_retries_with_bounded_expansion(self):
        self.start("".join(f"line {n}\n" for n in range(6200)))
        first = self.reserve("testing")
        self.assertLessEqual(len(first["launch"]["task"].encode()), review_packet.INITIAL_BYTES)
        self.assertEqual(first["review_packet_v1"]["gaps"], ["diff"])
        event = self.submit(first, missing=[])
        self.assertEqual(event["review_result_v1"], dict(complete=False, missing=["diff"]))
        self.assertEqual(event["status"], "partial")
        self.assertFalse(attempt_state(self.db.execute("SELECT * FROM agents").fetchone()).creditable)
        self.assertFalse(active_slots(self.db, self.task))
        self.discard(first)
        self.db.execute("""UPDATE agents SET details=json_set(details,'$.review_result_v1.missing',
                           json('["NEVER_TRANSFER"]'))""")
        hint = guidance.next_action(self.registry, self.task)
        self.assertEqual(hint["brief"]["review_packet_v1"]["missing"], ["diff"])
        fresh = self.reserve("testing")
        self.assertNotIn("NEVER_TRANSFER", fresh["launch"]["task"])
        self.assertLessEqual(len(fresh["launch"]["task"].encode()), review_packet.MAX_BYTES)
        self.assertIn("+line 6199", fresh["launch"]["task"])
        self.assertEqual(fresh["review_packet_v1"]["gaps"], [])
        self.assertEqual(self.submit(fresh)["status"], "completed")
        self.assertEqual(self.coverage(), ["testing"])

    def test_large_unchanged_context_keeps_distant_changes_and_amends_from_index(self):
        lines = [f"source line {n}\n" for n in range(9000)]
        self.file.write_text("".join(lines))
        self.git("add", "source")
        self.git("commit", "-qm", "context")
        lines[20] = "first edit\n"
        lines[-20] = "last edit\n"
        self.start("".join(lines))
        first = self.reserve("quality")
        text = first["launch"]["task"]
        for line in ("+first edit", "+last edit", "source line 21", "source line 8979"):
            self.assertIn(line, text)
        self.assertNotIn("source line 40", text)
        self.assertEqual(self.submit(first, missing=["context"])["status"], "partial")
        self.discard(first)
        retry = self.reserve("quality")
        self.assertIn("source line 40", retry["launch"]["task"])
        self.assertEqual(self.submit(retry)["status"], "completed")

    def test_missing_sections_count_against_retry_quota(self):
        self.start(budgets={"max_retries": 0})
        job = self.reserve("testing")
        result = self.submit(job, covered=["diff"])
        self.assertIn("criteria", result["review_result_v1"]["missing"])
        self.discard(job)
        with self.assertRaisesRegex(ValueError, "retry budget"):
            self.reserve("testing")
        self.assertEqual(self.coverage(), [])

    def test_untrusted_tools_and_non_packet_results_never_count(self):
        self.start()
        for role, args in zip(dispatch.REVIEW["5"], (
                dict(tools=["shell"]), dict(metrics={"tools": 1}), dict(summary="checked"),
                dict(host={"permissionWaits": [{"runId": "wrong"}]}), dict(missing=["../../other"]))):
            job = self.invoke(dispatch.reserve, role=role, capabilities=dict(capabilities(), tools=["shell", "read"]))
            self.assertIn("packet-only", job["launch"]["task"])
            self.assertEqual(self.submit(job, **args)["status"], "partial")
            self.discard(job)
        self.assertEqual(self.coverage(), [])

    def test_bound_parent_cannot_bypass_packet_acknowledgement_with_legacy_prose(self):
        self.start(thread_id="parent")
        job = self.reserve("quality")
        event = self.report(job, summary="No defects found")
        self.assertEqual(event["status"], "partial")
        self.assertNotIn("reviewer_v1", event)
        self.discard(job)
        self.assertEqual(self.coverage(), [])

    def test_unbound_parent_requires_packet_coverage_and_complete_receipt(self):
        self.start()
        job = self.reserve("quality")
        prose = "I could not complete the review"
        self.assertFalse(review_packet.assess(job["review_packet_v1"], prose, legacy=True)["complete"])
        event = self.report(job, summary=prose)
        self.assertEqual(event["status"], "partial")
        self.assertNotIn("reviewer_v1", event)
        self.discard(job)
        retry = self.reserve("quality")
        reply = dict(json.loads(retry["launch"]["task"])["reply"], summary="Reviewed the comparison.")
        event = self.report(retry, summary=json.dumps(reply))
        self.assertEqual(event["status"], "partial")
        self.assertNotIn("reviewer_v1", event)
        self.discard(retry)
        self.assertEqual(self.coverage(), [])

    def test_packet_reply_requires_both_native_bindings_and_execution(self):
        self.start()
        for role, missing in (("testing", "childRunId"), ("quality", "executedModel")):
            job = self.reserve(role)
            receipt = self.packet_receipt(job)
            field = "observed" if missing == "executedModel" else "host"
            del receipt[field][missing]
            event = self.typed(job, receipt, status="completed")
            self.assertEqual(event["status"], "partial")
            self.assertNotIn("reviewer_v1", event)
            self.discard(job)
        self.assertEqual(self.coverage(), [])

    def external_step(self):
        self.dependency(("helper\n" + "line \U00010400\n" * 7600).encode())
        self.start(thread_id="parent")
        for step in ("5", "6"):
            for role in dispatch.REVIEW[step]:
                job = self.reserve(role)
                self.assertNotIn("arrival", json.loads(job["launch"]["task"]))
                self.assertEqual(self.submit(job)["status"], "completed")
            self.end(step)
            self.begin(str(int(step) + 1))
            self.invoke(verification.review_index)

    def external(self):
        self.external_step()
        job = self.expanded(dict(path="lib/helper.go", first=1, last=7601), role="external-review")
        self.assertTrue(job["launch"]["task"].startswith('{"arrival":'))
        return job

    def typed(self, job, payload, **options):
        with patch("sys.stdin", io.StringIO(json.dumps(payload))):
            return self.invoke(receipts.submit, request_id=job["request_id"], **options)

    def read_receipt(self, job, *, bind=True):
        native = self.native(job)
        thread, run = native["childThreadId"], native["childRunId"]
        item = dict(position=3, itemId="opaque%3A+item", messageId="sent-message")
        if bind:
            self.typed(job, dict(host=dict(native, status="running", reviewDelivery=item)), status="running")
        task_text = job["launch"]["task"]
        summary = json.dumps(dict(json.loads(task_text)["reply"], tools=["t3_thread_read"], summary="Reviewed."))
        items = [dict(item, runId=run, type="user_message", createdBy="agent", creationSource="mcp",
                      senderThreadId="parent", sha256=hashlib.sha256(task_text.encode()).hexdigest())]
        data = task_text.encode("utf-16-le")
        self.assertTrue(120000 < len(data) <= 160000)
        for n in range(4):
            request = dict(threadId=thread, itemId=item["itemId"], maxCharsPerItem=20000)
            if n:
                request.update(textOffset=n * 20000)
            page = dict(item, threadId=thread, runId=run, type="user_message",
                        sha256le=hashlib.sha256(data[n*40000:(n+1)*40000]).hexdigest(),
                        nextTextOffset=(n+1)*20000 if n < 3 else None)
            items.append(dict(position=4+n, runId=run, itemId=f"call-{n}", type="dynamic_tool",
                              toolName="t3-code.t3_thread_read", input=request, page=page))
        for pos, kind, text in ((8, "assistant_message", summary), (9, "checkpoint", "[]")):
            items.append(dict(position=pos, runId=run, itemId=kind, type=kind,
                              sha256=hashlib.sha256(text.encode()).hexdigest()))
        proof = dict(threadId=thread, latestRunId=run, parentThreadId="parent", status="completed",
                     pendingRequestCount=0, clientRequestId=job["request_id"], itemCount=10, items=items)
        target = job["launch"]["target"]
        return dict(host=settled(**native, permissionWaits=[], changedFiles=[], runtimeMode="auto",
                                 interactionMode="plan", reviewActivity=proof),
                    observed=dict(target, executedModel=target["model"]), summary=summary,
                    metrics=dict(tools=4, toolsWithoutEdits=4))

    def test_external_review_exact_incoming_pages_only(self):
        job = self.external()
        receipt = self.read_receipt(job)
        event = self.typed(job, receipt)
        self.assertEqual(event["status"], "completed", event)
        self.assertEqual(event["reviewer_v1"]["coverage"]["delivery_reads"], 4)
        self.assertEqual(self.coverage(), ["external-review"])
        self.assertNotIn("sha256le", json.dumps(event))
        with self.assertRaisesRegex(ValueError, "replayed"):
            self.typed(job, receipt)
        self.end("7")

    def test_external_review_bound_delivery_with_zero_tools(self):
        job = self.external()
        payload = self.read_receipt(job)
        proof = payload["host"]["reviewActivity"]
        payload["summary"] = json.dumps(dict(json.loads(payload["summary"]), tools=[]))
        payload["metrics"] = dict(tools=0, toolsWithoutEdits=0)
        proof.update(itemCount=5, items=[proof["items"][0], dict(
            proof["items"][-2], position=4, sha256=hashlib.sha256(payload["summary"].encode()).hexdigest())])
        event = self.typed(job, payload)
        self.assertEqual(event["status"], "completed", event)
        self.assertNotIn("delivery_reads", event["review_result_v1"])

    def test_explicit_partial_cannot_credit_even_complete_delivery(self):
        job = self.external()
        event = self.typed(job, self.read_receipt(job), status="partial", settle=True)
        self.assertEqual(event["status"], "partial")
        self.assertEqual(event["review_result_v1"], dict(complete=False, missing=[], delivery_reads=4))
        self.assertNotIn("reviewer_v1", event)
        self.discard(job)
        self.assertEqual(self.coverage(), [])

    def test_explicit_partial_validates_bound_pages_without_credit(self):
        job = self.external()
        payload = self.read_receipt(job)
        payload["summary"] = json.dumps(dict(json.loads(payload["summary"]), missing=["context"]))
        proof = payload["host"]["reviewActivity"]
        proof["items"][-2]["sha256"] = hashlib.sha256(payload["summary"].encode()).hexdigest()
        event = self.typed(job, payload, status="partial", settle=True)
        self.assertEqual(event["status"], "partial")
        self.assertEqual(event["review_result_v1"], dict(complete=False, missing=["context"], delivery_reads=4))
        self.assertNotIn("reviewer_v1", event)
        self.discard(job)
        self.assertEqual(self.coverage(), [])
        retry = self.expanded(dict(path="lib/helper.go", first=1, last=7601), role="external-review")
        payload = self.read_receipt(retry)
        payload["host"]["reviewActivity"]["items"][1]["page"]["sha256le"] = "0" * 64
        event = self.typed(retry, payload, status="partial", settle=True)
        self.assertEqual(event["review_result_v1"]["violation"], "tool use")
        self.discard(retry)
        self.assertEqual(self.coverage(), [])

    def test_external_review_cannot_add_delivery_at_settlement_or_claim_reads(self):
        job = self.external()
        receipt = self.read_receipt(job, bind=False)
        self.assertEqual(self.typed(job, receipt)["status"], "partial")
        self.discard(job)
        retry = self.expanded(role="external-review")
        self.assertEqual(self.submit(retry, tools=["t3_thread_read"])["status"], "partial")
        self.discard(retry)
        self.assertEqual(self.coverage(), [])

    def test_external_review_rejects_incomplete_and_extra_page_reads(self):
        job = self.external()
        for calls in (1, 5):
            with self.subTest(calls=calls):
                payload = self.read_receipt(job)
                proof = payload["host"]["reviewActivity"]
                items = proof["items"]
                if calls == 1:
                    del items[2:5]
                else:
                    items.insert(5, dict(items[4], itemId="extra-call"))
                for position, entry in enumerate(items, start=items[0]["position"]):
                    entry["position"] = position
                proof["itemCount"] = items[-1]["position"] + 1
                payload["metrics"] = dict(tools=calls, toolsWithoutEdits=calls)
                result = self.typed(job, payload)
                self.assertEqual(result["status"], "partial")
                self.assertEqual(result["review_result_v1"]["violation"], "tool use")
                self.discard(job)
                if calls == 1:
                    job = self.expanded(dict(path="lib/helper.go", first=1, last=7601), role="external-review")
        self.assertEqual(self.coverage(), [])

    def test_delivery_and_activity_require_native_external_review(self):
        self.start(thread_id="parent")
        job = self.reserve("quality")
        native = self.native(job)
        item = dict(position=3, itemId="request", messageId="message")
        with self.assertRaisesRegex(ValueError, "external review launch"):
            self.typed(job, dict(native, status="running", reviewDelivery=item), status="running")
        with self.assertRaisesRegex(ValueError, "external review settlement"):
            self.typed(job, settled(**native, reviewActivity={}))
        self.assertEqual(self.submit(job)["status"], "completed")

    def test_external_review_requires_bound_delivery_and_parent_without_adoption(self):
        job = self.external()
        native = self.native(job)
        item = dict(position=3, itemId="opaque%3A+item", messageId="sent-message")
        for invalid in (None, dict(item, position=True), dict(item, position=0), dict(item, itemId=""),
                        dict(item, messageId=" "), dict(item, threadId="foreign")):
            with self.subTest(item=invalid), self.assertRaisesRegex(ValueError, "invalid T3 review delivery"):
                self.typed(job, dict(native, status="running", reviewDelivery=invalid), status="running")
        with self.assertRaisesRegex(ValueError, "external review launch"):
            self.typed(job, dict(native, status="running", reviewDelivery=item), status="running", adopt=True)
        payload = self.read_receipt(job)
        with self.assertRaisesRegex(ValueError, "external review settlement"):
            self.typed(job, payload, adopt=True)
        payload["host"]["reviewActivity"]["parentThreadId"] = "other"
        self.assertEqual(self.typed(job, payload)["status"], "partial")
        self.discard(job)
        self.assertEqual(self.coverage(), [])

    def test_external_review_rejects_pages_for_a_different_delivery(self):
        job = self.external()
        item = dict(position=3, itemId="another-item", messageId="sent-message")
        self.typed(job, dict(self.native(job), status="running", reviewDelivery=item), status="running")
        result = self.typed(job, self.read_receipt(job, bind=False))
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["review_result_v1"]["violation"], "tool use")
        self.discard(job)
        self.assertEqual(self.coverage(), [])

    def test_external_review_rejects_ambiguous_activity_and_missing_evidence(self):
        job = self.external()
        payload = self.read_receipt(job)
        row = self.db.execute("SELECT * FROM agents WHERE request_id=?", (job["request_id"],)).fetchone()
        details = json.loads(row["details"])
        details.update(summary=payload["summary"])
        self.assertIsNone(review_packet.transport(self.db, row, details, payload["host"],
                                                  payload["metrics"], native=False))
        self.assertFalse(review_packet.assess(job["review_packet_v1"], json.dumps(
            dict(json.loads(payload["summary"]), tools=[])), reads=4)["complete"])
        for change in (
            lambda h, p, a, m: h.pop("permissionWaits"),
            lambda h, p, a, m: h.update(permissionWaits=[{}]),
            lambda h, p, a, m: h.pop("changedFiles"),
            lambda h, p, a, m: h.update(reviewActivity=True),
            lambda h, p, a, m: p.update(latestRunId="old"),
            lambda h, p, a, m: p.update(clientRequestId="other"),
            lambda h, p, a, m: p.update(threadId="foreign"),
            lambda h, p, a, m: p.update(parentThreadId="foreign"),
            lambda h, p, a, m: p.update(itemCount=11),
            lambda h, p, a, m: p.update(pendingRequestCount=False),
            lambda h, p, a, m: a[0].update(sha256="0"*64),
            lambda h, p, a, m: a[0].update(messageId="other"),
            lambda h, p, a, m: a[0].update(senderThreadId="other"),
            lambda h, p, a, m: a[0].update(type="assistant_message"),
            lambda h, p, a, m: a[1].update(toolName="shell"),
            lambda h, p, a, m: a[1]["input"].update(textOffset=0),
            lambda h, p, a, m: a[1]["input"].update(view="activity"),
            lambda h, p, a, m: a[1]["input"].update(threadId="other"),
            lambda h, p, a, m: a[1]["input"].update(itemId="other"),
            lambda h, p, a, m: a[1]["input"].update(maxCharsPerItem=20000.0),
            lambda h, p, a, m: a[2]["input"].update(textOffset=40000),
            lambda h, p, a, m: a[2].update(runId="old"),
            lambda h, p, a, m: a[2].update(itemId=a[1]["itemId"]),
            lambda h, p, a, m: a[2]["page"].update(sha256le="0"*64),
            lambda h, p, a, m: a[2]["page"].update(nextTextOffset=None),
            lambda h, p, a, m: a[3].update(type="command_execution"),
            lambda h, p, a, m: a[4].update(output="raw"),
            lambda h, p, a, m: a[5].update(sha256="1"*64),
            lambda h, p, a, m: (a.pop(2), p.update(itemCount=9)),
            lambda h, p, a, m: (a.append(a[1]), p.update(itemCount=11)),
            lambda h, p, a, m: m.pop("tools"),
            lambda h, p, a, m: m.update(toolsWithoutEdits=3),
            lambda h, p, a, m: m.update(repeats=1),
        ):
            bad = deepcopy(payload)
            host = bad["host"]
            proof = host["reviewActivity"]
            change(host, proof, proof["items"], bad["metrics"])
            with self.subTest(line=change.__code__.co_firstlineno):
                self.assertIsNone(review_packet.transport(self.db, row, details, host, bad["metrics"], native=True))
        payload["host"].pop("reviewActivity")
        payload["metrics"] = dict(tools=0, toolsWithoutEdits=0)
        payload["summary"] = json.dumps(dict(json.loads(payload["summary"]), tools=[]))
        self.assertEqual(self.typed(job, payload)["status"], "partial")
        self.discard(job)
        self.assertEqual(self.coverage(), [])

    def test_sensitive_file_omitted_across_layers_and_retry(self):
        removed = self.root / "removed.yaml"
        context = self.root / "context.yaml"
        removed.write_text("db:\n  password: >-\n    FAKE_REMOVED\n")
        block = "db:\n  password: |\n" + "    filler\n" * 60 + "    FAKE_CONTEXT\n"
        context.write_text(block + "ordinary: old\n")
        self.git("add", "removed.yaml", "context.yaml")
        self.git("commit", "-qm", "synthetic configuration")
        self.run_task("review-only", review_policy="standard")
        removed.write_text("ordinary: FAKE_STAGED\n")
        context.write_text(block + "ordinary: FAKE_EDIT\n")
        added = self.root / "added.yaml"
        added.write_text("ordinary: FAKE_EARLIER_LAYER\n")
        self.git("add", "removed.yaml", "added.yaml")
        removed.write_text("ordinary: FAKE_LATER_LAYER\n")
        added.write_text("db:\n  password: |\n    FAKE_ADDED\n")
        (self.root / "new.yaml").write_text("password: synthetic FAKE_TAIL\nordinary: FAKE_OTHER\n")
        self.file.write_text("safe independent change\n")
        self.assertTrue(self.invoke(verification.verify)["green"])
        self.begin("5")
        index = self.invoke(verification.review_index, impacts=["logic"])
        stored = read_artifact(self.registry, index["artifact_id"])
        first = self.reserve("quality")
        self.assertFalse("FAKE_" in first["launch"]["task"])
        self.assertFalse("FAKE_" in stored)
        self.assertEqual(index["risk"], "critical")
        self.assertEqual({entry["path"] for entry in json.loads(stored)["comparison"]["omitted"]},
                         {"removed.yaml", "context.yaml", "added.yaml", "new.yaml"})
        self.assertEqual(self.submit(first, missing=["context"])["status"], "partial")
        self.discard(first)
        retry = self.reserve("quality")
        for job in (first, retry):
            body = json.loads(job["launch"]["task"])
            self.assertFalse("FAKE_" in job["launch"]["task"])
            self.assertIn("+safe independent change", body["sections"]["diff"])
            self.assertEqual(body["gaps"], ["diff"])
            self.assertNotIn("diff", body["reply"]["covered"])
        self.assertTrue(retry["review_packet_v1"]["expanded"])
        event = self.submit(retry, covered=retry["review_packet_v1"]["required"], missing=[])
        self.assertEqual(event["status"], "partial")
        self.assertEqual(event["review_result_v1"]["missing"], ["diff"])

    def test_old_redacted_comparison_is_checked_before_compaction(self):
        self.start()
        row = life.state(self.db, self.task)
        requirements = life.requirements(self.registry, self.task)
        before = dict(review_context_v1=review_packet.context(self.registry, row, requirements))
        step = dict(dispatch.active(self.db, self.task))
        details = json.loads(step["details"])
        index = details["index"]
        original = json.loads(read_artifact(self.registry, index["artifact_id"]))

        def legacy_artifact(registry, task, artifact_id, *, kind):
            if kind == "index":
                return json.dumps(original)
            return read_artifact(registry, artifact_id)

        for warning in ("[REDACTED]", "password: [REDACTED]", "password: |"):
            original["comparison"]["patch"] = (
                "diff --git a/source b/source\n@@ -1,64 +1,64 @@\n "
                + warning + "\n" + "   filler\n" * 60 + "   FAKE_CONTEXT\n-old\n+new\n")
            index["index_digest"] = review_packet.layers_digest(original)
            step["details"] = json.dumps(details)
            with self.subTest(warning=warning), patch.object(
                    review_packet, "read_task_artifact", side_effect=legacy_artifact):
                for expanded in (False, True):
                    parts, gaps = review_packet._material(self.registry, row, step, requirements, before, expanded)
                    self.assertEqual(parts["diff"], "")
                    self.assertIn("diff", gaps)

    def test_sensitive_diff_never_reaches_external_pages(self):
        self.external_step()
        (self.root / "config.yaml").write_text("db:\n  password: |\n    FAKE_EXTERNAL\n")
        self.file.write_text("safe line\n" * 6000)
        self.assertTrue(self.invoke(verification.verify)["green"])
        self.invoke(verification.review_index)
        first = self.reserve("external-review")
        self.assertFalse("FAKE_EXTERNAL" in first["launch"]["task"])
        self.assertEqual(self.submit(first, missing=[])["status"], "partial")
        self.discard(first)
        job = self.reserve("external-review")
        text = job["launch"]["task"]
        self.assertEqual(job["review_packet_v1"]["delivery_v1"], "t3_thread_read")
        self.assertFalse("FAKE_EXTERNAL" in text)
        self.assertEqual(json.loads(text)["gaps"], ["diff"])
        event = self.typed(job, self.read_receipt(job))
        self.assertEqual(event["status"], "partial")
        self.assertEqual(event["review_result_v1"], dict(complete=False, missing=["diff"], delivery_reads=4))

    def test_sensitive_gaps_and_profile_isolation(self):
        self.dependency()
        peer = Registry(self.product, "other")
        self.addCleanup(peer.close)
        peer.db.execute("INSERT INTO tasks(id,title,status) VALUES('AL-001','NEVER_STORE','completed')")
        self.run_task("review-only")
        (self.root / ".env").write_text("NEVER_STORE\n")
        self.file.write_text("password=synthetic NEVER_STORE\n")
        self.invoke(verification.verify)
        self.begin("5")
        self.invoke(verification.review_index)
        with self.assertRaisesRegex(ValueError, "incomplete or unsafe"):
            self.expanded()
        job = self.reserve("testing")
        self.assertNotIn(".env", job["launch"]["task"])
        self.assertNotIn("NEVER_STORE", job["launch"]["task"])
        self.assertNotIn(str(self.product), job["launch"]["task"])
        self.assertEqual(self.submit(job, missing=[])["status"], "partial")
        self.discard(job)
        with patch.object(self.registry, "profile", "other"), self.assertRaisesRegex(ValueError, "profile"):
            self.reserve("testing")


class ReviewTests(PacketFixture):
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

    def test_carry_excludes_changed_excerpt_sources(self):
        self.start_review()
        job = self.expanded(dict(path="helper.py", first=1, last=1), role="documentation")
        self.assertEqual(self.submit(job)["status"], "completed")
        self.assertEqual(self.submit(self.reserve("simplification"))["status"], "completed")
        self.revise()
        with self.assertRaises(ValueError):
            self.carry()
        self.carry("simplification")
        self.assertEqual(self.coverage(), ["simplification"])

    def test_previously_completed_legacy_packet_cannot_count_or_carry(self):
        self.start_review()
        job = self.reserve("documentation")
        self.legacy_completion(job)
        self.assertEqual(self.coverage(), [])
        self.revise()
        with self.assertRaisesRegex(ValueError, "reviewer evidence"):
            self.carry()

    def test_uncredited_packet_can_be_replaced_on_same_inputs(self):
        self.start_review()
        self.legacy_completion(self.reserve("documentation"))
        for role in ("testing", "implementation", "quality"):
            self.submit(self.reserve(role))
        hint = guidance.next_action(self.registry, self.task)
        self.assertEqual(hint["next_action"], "dispatch")
        self.assertEqual((hint["brief"]["role"], hint["brief"]["attempt"]), ("documentation", 2))
        retry = self.reserve("documentation")
        self.assertEqual(retry["attempt"], 2)
        with self.assertRaisesRegex(ValueError, "duplicate attempt"):
            self.reserve("documentation")
        self.submit(retry)
        self.assertIn("documentation", self.coverage())
        with self.assertRaisesRegex(ValueError, "duplicate attempt"):
            self.reserve("documentation")

    def test_uncredited_packet_still_spends_retry_budget(self):
        self.start(budgets={"max_retries": 0})
        self.legacy_completion(self.reserve("testing"))
        self.assertEqual(guidance.next_action(self.registry, self.task)["next_action"], "checkpoint_budget_exhausted")
        with self.assertRaisesRegex(ValueError, "retry budget"):
            self.reserve("testing")

    def test_carry_requires_proof_for_each_unchanged_excerpt_source(self):
        self.dependency()
        self.start_review()
        job = self.expanded(role="documentation")
        self.assertEqual(self.submit(job)["status"], "completed")
        self.revise()
        self.carry()
        self.assertEqual(self.coverage(), ["documentation"])
        self.db.execute("UPDATE agents SET details=json_remove(details,'$.launch.task')")
        self.assertEqual(self.coverage(), [])

    def test_carry_rejects_excerpt_absent_from_both_dependency_indexes(self):
        self.dependency()
        classify = reviews.classify

        def incomplete(registry, row, index, impacts, tree):
            classify(registry, row, index, impacts, [entry for entry in tree if entry[0] != "lib/helper.go"])

        with patch.object(reviews, "classify", incomplete):
            self.start_review()
            self.assertEqual(self.submit(self.expanded(role="documentation"))["status"], "completed")
            self.revise()
        with self.assertRaisesRegex(ValueError, "unproven review excerpt"):
            self.carry()

    def test_late_reviewer_model_mismatch_revokes_current_and_carried_evidence(self):
        self.start_review()
        original = self.reserve("documentation")
        self.report(original, host=dict(self.native(original), taskId="doc", childThreadId="doc-thread",
                                        changedFiles=[]))
        self.revise()
        self.carry()
        current = self.reserve("testing")
        self.report(current, host=dict(self.native(current), taskId="tests", childThreadId="test-thread"))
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
                details["routing_v1"].pop("review_packet_v1")
            original(registry, db, row, kind, details, current)

        with patch.object(life, "_record", legacy):
            self.start_review("strict")
        job = self.reserve("documentation")
        self.assertNotIn("review_packet_v1", job)
        self.assertEqual(self.report(job, summary="Checked")["status"], "completed")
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

    def test_code_regexes_and_placeholders_are_not_falsely_flagged_and_redacted_gaps_do_not_deadlock(self):
        # Code files with regex patterns, code assignments, switch cases, and doc placeholders
        # must remain reviewable both in diffs and via --review-context.
        validator = self.root / "validator.go"
        validator.write_text(
            'package service\n'
            'var idTokenPattern = regexp.MustCompile(`\\b(?:finding-\\d+)\\b`)\n'
            'var secretPatterns = []*regexp.Regexp{\n'
            '\tregexp.MustCompile(`Bearer [A-Za-z0-9._-]{20,}`),\n'
            '}\n'
            'func norm(token string) string {\n'
            '\tswitch token {\n'
            '\tcase "token", "tokens":\n'
            '\t\treturn "token"\n'
            '\t}\n'
            '\ttoken = strings.TrimSpace(token)\n'
            '\treturn token\n'
            '}\n'
        )
        self.git("add", "validator.go")
        self.git("commit", "-qm", "add validator")
        self.run_task("review-only", review_policy="strict")
        # Change a safe code file AND a file containing synthetic credentials (omitted by privacy).
        self.file.write_text("safe production change\n")
        (self.root / "config_fixture.yaml").write_text("password: synthetic FAKE_SECRET_VALUE\n")
        self.assertTrue(self.invoke(verification.verify)["green"])
        self.begin("5")
        self.invoke(verification.review_index, impacts=["behavior"])

        # Default dispatch sees redaction gap on diff and still refuses to silently pass.
        first = self.reserve("testing")
        self.assertEqual(first["review_packet_v1"]["gaps"], ["diff"])
        self.assertEqual(first["review_packet_v1"]["redaction_gaps"], ["diff"])
        self.assertNotIn("FAKE_SECRET_VALUE", first["launch"]["task"])
        self.assertEqual(self.submit(first, missing=["diff"])["status"], "partial")
        self.discard(first)
        hint = guidance.next_action(self.registry, self.task)
        self.assertEqual(hint["brief"]["review_packet_v1"]["redaction_gaps"], ["diff"])

        # Explicit --allow-redacted-gaps combined with --review-context on validator.go succeeds,
        # never leaks secrets, and lets Step 5 complete cleanly.
        for role in ("testing", "implementation", "quality", "documentation", "simplification"):
            job = self.invoke(
                dispatch.reserve, role=role, capabilities=capabilities(),
                review_context=[dict(path="validator.go", first=1, last=12)],
                allow_redacted_gaps=True,
            )
            self.assertNotIn("FAKE_SECRET_VALUE", job["launch"]["task"])
            self.assertEqual(job["review_packet_v1"]["acknowledged_gaps"], ["diff"])
            self.assertIn("Bearer [A-Za-z0-9._-]{20,}", job["launch"]["task"])
            # Reviewer still cannot skip non-redacted context; missing=["context"] stays partial.
            if role == "quality":
                reply = json.loads(job["launch"]["task"])["reply"]
                self.assertFalse(review_packet.assess(
                    job["review_packet_v1"],
                    json.dumps(dict(reply, missing=["diff", "context"], summary="Missing extra context.")),
                )["complete"])
            event = self.submit(job, missing=["diff"])
            self.assertEqual(event["status"], "completed")
            self.assertEqual(event["review_result_v1"]["acknowledged_gaps"], ["diff"])
        self.end("5")

    def test_allow_redacted_gaps_cannot_bypass_size_truncation(self):
        self.start("".join(f"line {n}\n" for n in range(6200)))
        with self.assertRaisesRegex(ValueError, "no redacted review gaps"):
            self.invoke(dispatch.reserve, role="testing", capabilities=capabilities(), allow_redacted_gaps=True)


class AdaptiveReviewTests(PacketFixture):
    def initial(self, roles=dispatch.REVIEW["5"], *, risk="ordinary", opaque=False, docs_only=False):
        self.file.unlink()  # Remove the fixture's unrelated extensionless file.
        self.docs = self.root / "docs/notes.md"
        self.tests = self.root / "tests/test_double.py"
        self.code = self.root / "_helper.py"
        self.opaque = self.root / "src/foo.go"
        self.docs.parent.mkdir()
        self.tests.parent.mkdir()
        if opaque:
            self.opaque.parent.mkdir()
            self.opaque.write_text("package foo\nfunc value() int { return 0 }\n")
        self.docs.write_text("# Usage\nOld notes.\n")
        self.tests.write_text("from _helper import _double\ndef test_value():\n    assert _double(1) == 2\n")
        self.code.write_text("def _double(value):\n    return value + value\n")
        self.git("add", ".")
        self.git("commit", "-qm", "baseline")
        self.new("--mode", "review-only", "--review-policy", "adaptive")
        if opaque:
            self.opaque.write_text("package foo\nfunc value() int { return 1 }\n")
        elif not docs_only:
            self.code.write_text("def _double(value):\n    return value * 2\n")
            self.tests.write_text("from _helper import _double\ndef test_value():\n    assert _double(2) == 4\n")
        self.docs.write_text("# Usage\nDouble the value.\n")
        self.assertTrue(self.invoke(verification.verify)["green"])
        self.begin("5")
        self.prior = self.index("docs") if docs_only else self.index("logic", "docs", "tests")
        self.assertEqual(self.prior["risk"], risk)
        for role in roles:
            self.assertEqual(self.report(self.reserve(role))["status"], "completed")

    def index(self, *impacts):
        self.assertTrue(self.invoke(verification.verify)["green"])
        return self.invoke(verification.review_index, impacts=list(impacts))

    def carry(self, role):
        return cli.execute(cli.parser().parse_args(["--home", str(self.product), "carry", *self.flags,
                                                   "--role", role, "--reason", "Verified unchanged scope"]))

    def matrix(self, *fresh):
        expected = set(dispatch.REVIEW["5"]) - set(fresh)
        advice = guidance.next_action(self.registry, self.task)["coverage"]
        self.assertEqual(set(advice["eligible_carries"]), expected)
        self.assertEqual(set(advice["fresh_required"]), set(fresh))
        for role in fresh:
            with self.assertRaises(ValueError):
                self.carry(role)
        for role in expected:
            self.assertEqual(self.carry(role)["role"], role)
        with self.assertRaisesRegex(ValueError, "missing fresh"):
            self.end("5")
        for role in fresh:
            self.report(self.reserve(role))
        self.assertEqual(self.end("5")["next_step"], "6")

    def test_docs_only_and_no_transfer_to_later_stages(self):
        self.initial()
        self.docs.write_text("# Usage\nDouble an integer.\n")
        self.index("docs")
        state = cli.execute(cli.parser().parse_args(["--home", str(self.product), "review-next", self.task]))
        self.assertEqual(state["fresh_required"], ["documentation"])
        self.matrix("documentation")
        self.begin("6")
        self.index("docs")
        with self.assertRaisesRegex(ValueError, "policy"):
            self.carry("testing")
        with self.assertRaisesRegex(ValueError, "smells"):
            self.end("6")

    def test_tests_only(self):
        self.initial(docs_only=True)
        self.tests.write_text("from _helper import _double\ndef test_more():\n    assert _double(3) == 6\n")
        self.index("tests")
        self.matrix("testing")

    def repair_docs(self, severity):
        reviewer = self.db.execute("SELECT id FROM agents WHERE role='documentation'").fetchone()[0]
        finding = self.invoke(workflow.finding, severity=severity, agent_id=reviewer,
                              summary="Missing integer constraint", path="docs/notes.md")["finding_id"]
        self.invoke(workflow.verdict, finding_id=finding, verdict="confirmed", reason="Confirmed in examples")
        fixer = self.reserve("fixer", files=["docs/notes.md"])
        self.docs.write_text("# Usage\nDouble an integer.\n")
        self.assertEqual(self.finish_writer(fixer, changedFiles=["docs/notes.md"])["status"], "completed")
        self.assertEqual(self.db.execute("SELECT status FROM verifications ORDER BY rowid DESC LIMIT 1")
                         .fetchone()[0], "stale")
        with self.assertRaisesRegex(ValueError, "fresh full"):
            self.invoke(verification.review_index, impacts=["docs"])
        self.assertTrue(self.invoke(verification.verify)["green"])
        return finding

    def test_verified_fixer_allows_carry_only_after_resolution(self):
        self.initial()
        finding = self.repair_docs("major")
        self.invoke(verification.review_index, impacts=["docs"])
        with self.assertRaisesRegex(ValueError, "reassessment"):
            self.carry("testing")
        self.invoke(workflow.verdict, finding_id=finding, verdict="fixed", reason="Verified the correction")
        self.matrix("documentation")

    def test_fixed_critical_finding_still_requires_every_role(self):
        self.initial(("documentation", "testing"))
        finding = self.repair_docs("critical")
        self.invoke(workflow.verdict, finding_id=finding, verdict="fixed", reason="Verified the correction")
        self.invoke(verification.review_index, impacts=["docs"])
        with self.assertRaises(ValueError):
            self.carry("testing")

    def test_fixed_finding_must_match_current_verification(self):
        self.initial(("documentation", "testing"))
        finding = self.repair_docs("minor")
        self.invoke(workflow.verdict, finding_id=finding, verdict="fixed", reason="Verified the correction")
        self.invoke(verification.review_index, impacts=["docs"])
        self.assertEqual(self.carry("testing")["role"], "testing")
        self.assertTrue(self.invoke(verification.verify)["green"])
        with self.assertRaisesRegex(ValueError, "reassessment"):
            self.carry("testing")

    def test_unchanged_public_reexport_is_critical(self):
        (self.root / "service.py").write_text("from _helper import _double as double\n")
        self.initial(("documentation",), risk="critical")
        self.code.write_text("def _double(value):\n    return 2 * value\n")
        self.assertEqual(self.index("refactor")["risk"], "critical")
        with self.assertRaises(ValueError):
            self.carry("documentation")

    def test_unchanged_test_named_module_cannot_export_helper(self):
        (self.root / "test_bridge.py").write_text("from _helper import _double as double\n")
        self.initial((), risk="critical")

    def wrapper(self, name):
        (self.root / name).write_text("#!/bin/sh\npython3 -c 'from _helper import _double; print(_double(2))'\n")
        self.initial(("documentation",), risk="critical")
        self.code.write_text("def _double(value):\n    return 3 * value\n")
        self.assertEqual(self.index("logic")["risk"], "critical")
        with self.assertRaises(ValueError):
            self.carry("documentation")

    def test_unchanged_shell_wrapper_is_critical(self):
        self.wrapper("double.sh")

    def test_unchanged_extensionless_wrapper_is_critical(self):
        self.wrapper("double")

    def assert_caller_blocks_carry(self, filename, caller, changed):
        health = self.root / "test_health.py"
        health.write_text("def test_health():\n    assert 1 == 1\n")
        (self.root / filename).write_text(caller)
        self.initial(("documentation",), docs_only=True, risk="critical")
        health.write_text(changed)
        self.assertEqual(self.index("tests")["risk"], "critical")
        with self.assertRaises(ValueError):
            self.carry("documentation")

    def test_unchanged_cli_calls_renamed_test(self):
        self.assert_caller_blocks_carry(
            "health", "#!/bin/sh\npython3 -c 'import test_health; test_health.test_health()'\n",
            "def test_renamed():\n    assert 1 == 1\n")

    def test_unchanged_python_caller_uses_changed_assertion(self):
        self.assert_caller_blocks_carry(
            "health.py", "import test_health\ndef health():\n    test_health.test_health()\n",
            "def test_health():\n    assert 1 == 2\n")

    def assert_unproven_rounds(self, path, versions, impact):
        self.file.unlink()
        path.parent.mkdir(exist_ok=True)
        path.write_text(versions[0])
        self.git("add", ".")
        self.git("commit", "-qm", "baseline")
        self.new("--mode", "review-only", "--review-policy", "adaptive")
        path.write_text(versions[1])
        self.assertTrue(self.invoke(verification.verify)["green"])
        self.begin("5")
        first = self.invoke(verification.review_index, impacts=[impact])
        for role in dispatch.REVIEW["5"]:
            self.assertEqual(self.report(self.reserve(role))["status"], "completed")
        path.write_text(versions[2])
        second = self.index(impact)
        self.assertEqual((first["risk"], second["risk"]), ("critical", "critical"))
        self.assertFalse(guidance.next_action(self.registry, self.task)["coverage"]["eligible_carries"])
        with self.assertRaises(ValueError):
            self.carry("quality")

    def test_unchanged_cli_reads_changed_markdown(self):
        (self.root / "cli.py").write_text('from pathlib import Path\nprint(Path("docs/banner.md").read_text())\n')
        self.assert_unproven_rounds(self.root / "docs/banner.md", ("Alpha\n", "Beta\n", "Gamma\n"), "docs")

    def test_unchanged_exec_import_cannot_authorize_arbitrary_test_code(self):
        versions = [f'from builtins import exec\ndef test_value():\n    assert exec("{body}") is None\n'
                    for body in ("x = 0", "x = 1", "print(42)")]
        self.assert_unproven_rounds(self.root / "test_value.py", versions, "tests")

    def test_import_must_resolve_to_the_verified_helper_symbol(self):
        (self.root / "test_other.py").write_text(
            "from _helper import _other\ndef test_other():\n    assert _other(1) == 1\n")
        self.initial((), risk="critical")

    def test_helper_call_requires_matching_arity(self):
        self.initial(("quality",))
        self.tests.write_text("from _helper import _double\ndef test_value():\n    assert _double(1, 2) == 2\n")
        self.assertEqual(self.index("tests")["risk"], "critical")

    def test_prose_can_change_alongside_verified_stable_sources(self):
        self.initial(("quality",), opaque=True)
        self.docs.write_text("Updated notes.\n")
        self.assertEqual(self.index("docs")["risk"], "ordinary")
        self.assertEqual(self.carry("quality")["role"], "quality")

    def test_mixed_testing_and_docs_even_with_understated_label(self):
        self.initial()
        self.tests.write_text("from _helper import _double\ndef test_more():\n    assert _double(3) == 6\n")
        self.docs.write_text("Notes on doubling.\n")
        self.index("docs")
        self.matrix("testing", "documentation")

    def test_internal_refactor(self):
        self.initial()
        self.code.write_text("def _double(value):\n    total = value * 2\n    return total\n")
        self.index("refactor")
        self.matrix("quality", "implementation")

    def test_logic_despite_refactor_claim(self):
        self.initial()
        self.code.write_text("def _double(value):\n    return 2 * value\n")
        self.index("refactor")
        self.matrix("testing", "quality", "implementation")

    def test_changed_dependency_and_critical_scope_stick(self):
        self.initial(("quality",), opaque=True)
        self.opaque.write_text("package foo\nfunc value() int { return 3 }\n")
        self.assertEqual(self.index("docs")["risk"], "critical")
        self.docs.write_text("Clarified.\n")
        self.assertEqual(self.index("docs")["risk"], "critical")
        self.assertFalse(guidance.next_action(self.registry, self.task)["coverage"]["eligible_carries"])
        with self.assertRaises(ValueError):
            self.carry("quality")

    def test_new_public_contract_is_critical(self):
        self.initial(("simplification",))
        self.code.write_text("def double(value):\n    return 2 * value\n")
        self.assertEqual(self.index("refactor")["risk"], "critical")
        with self.assertRaises(ValueError):
            self.carry("simplification")

    def test_unsupported_docs_features_do_not_count_as_prose(self):
        self.initial(("testing",))
        self.docs.write_text(".. include:: instructions.rst\n")
        self.assertEqual(self.index("docs")["risk"], "critical")
        with self.assertRaises(ValueError):
            self.carry("testing")

    def test_missing_receipts_no_second_hop_and_stale_check(self):
        self.initial(("testing",))
        self.docs.write_text("Updated.\n")
        self.index("docs")
        with self.assertRaises(ValueError):
            self.carry("quality")
        self.carry("testing")
        self.assertEqual(self.coverage(), ["testing"])
        self.invoke(verification.verify)
        self.assertEqual(self.coverage(), [])
        self.docs.write_text("Corrected.\n")
        self.index("docs")
        with self.assertRaises(ValueError):
            self.carry("testing")

    def test_consumption_rechecks_original_check_and_agent_scope(self):
        self.initial(("testing",))
        self.docs.write_text("Clarified.\n")
        self.index("docs")
        self.carry("testing")
        for role in dispatch.REVIEW["5"]:
            if role != "testing":
                self.report(self.reserve(role))
        self.db.execute("UPDATE agents SET details=json_set(details,'$.scope',json('[1]')) WHERE role='testing'")
        with self.assertRaisesRegex(ValueError, "missing fresh.*testing"):
            self.end("5")
        self.db.execute("UPDATE agents SET details=json_set(details,'$.scope',json('[]')) WHERE role='testing'")
        self.assertIn("testing", self.coverage())
        self.db.execute("UPDATE verifications SET details='{}' WHERE fingerprint=?", (self.prior["fingerprint"],))
        with self.assertRaisesRegex(ValueError, "missing fresh.*testing"):
            self.end("5")

    def test_eval_and_benchmark_protected(self):
        for options in (("--mode", "eval"), ("--benchmark",)):
            with self.assertRaisesRegex(ValueError, "adaptive"):
                self.new(*options, "--review-policy", "adaptive")

    def test_excerpt_dependency_invalidates_only_its_reviewer(self):
        path = self.root / "README.md"
        path.write_text("Overview.\n")
        self.git("add", path.name)
        self.git("commit", "-qm", "overview")
        self.initial(("simplification",))
        self.submit(self.expanded(dict(path=path.name, first=1, last=1), role="implementation"))
        path.write_text("Expanded overview.\n")
        self.index("docs")
        with self.assertRaisesRegex(ValueError, "excerpt"):
            self.carry("implementation")
        self.carry("simplification")
        self.assertEqual(self.coverage(), ["simplification"])

    def test_changed_test_import_is_critical(self):
        self.initial(("quality",))
        self.tests.write_text("from other import _double\ndef test_more():\n    assert _double(3) == 6\n")
        self.assertEqual(self.index("tests")["risk"], "critical")
        with self.assertRaises(ValueError):
            self.carry("quality")
