"""Offline checks and reviewer evidence on temporary workspaces."""
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from pipeline.checks import _filter_keys, change_index, run_checks
from pipeline.privacy import redact


def step(name, cmd="true", **kwargs):
    return dict(name=name, cmd=cmd, **kwargs)


class Checks(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.config = {"steps": [step("first"), step("second")]}

    def test_scope_and_full_verdict(self):
        full = run_checks(self.root, self.config)
        self.assertTrue(full["green"])
        self.assertFalse(full["partial"])
        self.assertEqual([r["exit_code"] for r in full["steps"]], [0, 0])
        for scope in ({"only": "first"}, {"only": ["first", "second"]}, {"local": True}):
            result = run_checks(self.root, self.config, **scope)
            self.assertEqual(result["status"], "pass")
            self.assertTrue(result["partial"])
            self.assertFalse(result["green"])
        self.assertEqual(len(run_checks(self.root, self.config, only="second")["steps"]), 1)
        for scope in ({"only": ""}, {"only": []}, {"only": "first,other"}, {"only": "first", "local": True}):
            with self.assertRaises(ValueError):
                run_checks(self.root, self.config, **scope)
        for config in ({"steps": []}, {"steps": [step("bad", timeout=0)]}):
            with self.assertRaises(ValueError):
                run_checks(self.root, config)
        with self.assertRaises(ValueError):
            run_checks(self.root / "missing", self.config)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_bounded_output_hints_and_blocking_failure(self):
        script = "print('X' * 500000); print('FAIL tests/example.py:3'); raise SystemExit(7)"
        cmd = shlex.join([sys.executable, "-B", "-c", script])
        config = {"steps": [step("pipeline", "false | true"), step("bad", cmd, blocking=True), step("later")]}
        result = run_checks(self.root, config)
        json.dumps(result, allow_nan=False)
        self.assertEqual(result["status"], "fail")
        self.assertEqual(result["failed"], ["pipeline", "bad"])
        self.assertEqual(result["not_run"], ["later"])
        bad = result["steps"][1]
        self.assertEqual(bad["exit_code"], 7)
        self.assertTrue(bad["truncated"])
        self.assertLess(len(bad["output"]), 20000)
        self.assertEqual(bad["failed_hints"], ["FAIL tests/example.py:3"])
        self.assertGreaterEqual(bad["duration_s"], 0)

    def test_private_key_lines_never_reach_output_or_hints(self):
        for size, closed in ((0, True), (200000, True), (200000, False)):
            with self.subTest(size=size, closed=closed):
                script = ("print('-' * 5 + 'BEGIN RSA PRIVATE KEY-----'); "
                          f"print('X' * {size}); print('FAIL synthetic-body'); "
                          + ("print('-' * 5 + 'END RSA PRIVATE KEY-----'); print('FAIL public')" if closed else "pass")
                          + "; raise SystemExit(1)")
                result = run_checks(self.root, {"steps": [step("bad", [sys.executable, "-c", script])]})
                bad = result["steps"][0]
                self.assertEqual(bad["exit_code"], 1)
                self.assertNotIn("synthetic-body", json.dumps(result))
                self.assertEqual(bad["truncated"], bool(size))
                self.assertLessEqual(len(bad["output"]), 16384)
                if closed:
                    self.assertEqual(bad["failed_hints"], ["FAIL public"])

    def test_truncation_discards_partial_lines_and_masks_complete_assignments(self):
        for prefix in ("password=", "Authorization: ", "Set-Cookie: ", "export API_KEY="):
            for size in (8, 16360, 200000):
                with self.subTest(prefix=prefix, size=size):
                    script = (f"print({prefix!r} + 'X' * {size} + ' FAIL synthetic-suffix'); "
                              "print('FAIL public'); raise SystemExit(1)")
                    result = run_checks(self.root, {"steps": [step("bad", [sys.executable, "-c", script])]})
                    self.assertNotIn("synthetic-suffix", json.dumps(result))
                    self.assertEqual(result["steps"][0]["failed_hints"], ["FAIL public"])

    def test_private_key_markers_split_between_reads(self):
        block = (b"before\n" + b"-" * 5 + b"BEGIN OPENSSH PRIVATE KEY-----\nFAIL synthetic-body\n"
                 + b"-" * 5 + b"END OPENSSH PRIVATE KEY-----\nFAIL after")
        for size in range(1, len(block) + 1):
            output, pending, inside = bytearray(), b"", False
            for offset in range(0, len(block), size):
                clean, pending, inside = _filter_keys(pending + block[offset:offset + size], inside)
                output.extend(clean)
            output.extend(_filter_keys(pending, inside, final=True)[0])
            self.assertEqual(output, b"before\n[REDACTED]\nFAIL after", size)

    def test_timeout_terminates_descendants(self):
        marker = self.root / "child-survived"
        cmd = "(sleep 0.5 && touch child-survived) & echo ready; wait"
        result = run_checks(self.root, {"timeout_s": 0.15, "steps": [step("slow", cmd)]})
        self.assertEqual(result["status"], "fail")
        self.assertIn("timeout", result["steps"][0]["reason"])
        self.assertIn("ready", result["steps"][0]["output"])
        self.assertIsNone(result["steps"][0]["exit_code"])
        time.sleep(0.55)
        self.assertFalse(marker.exists())

    def test_completed_shell_cannot_leave_a_redirected_background_process(self):
        with subprocess.Popen(["sleep", "3"], start_new_session=True) as unrelated:
            try:
                cmd = "(sleep 0.5 && echo survived > marker) >/dev/null 2>&1 & exit 0"
                result = run_checks(self.root, {"steps": [step("leak", cmd, blocking=True), step("later")]})
                self.assertFalse(result["green"])
                self.assertEqual(result["steps"][0]["exit_code"], 0)
                self.assertIn("process", result["steps"][0]["reason"])
                self.assertEqual(result["not_run"], ["later"])
                time.sleep(0.55)
                self.assertFalse((self.root / "marker").exists())
                self.assertIsNone(unrelated.poll())
            finally:
                unrelated.terminate()

    def test_unittest_discovery_needs_nonzero_observed_tests(self):
        argv = [sys.executable, "-B", "-m", "unittest", "discover"]
        for cmd in (argv, shlex.join(argv), "env python3 -Bmunittest discover -q",
                    "bash -c 'python3 -m unittest discover'",
                    "python3 -m unittest discover; printf '%20000s' x"):
            with self.subTest(cmd=cmd):
                result = run_checks(self.root, {"steps": [step("test", cmd)]})
                self.assertFalse(result["green"])
                self.assertIn("unittest", result["steps"][0]["reason"])
        (self.root / "test_fixture.py").write_text(
            "import unittest\nclass Example(unittest.TestCase):\n    def test_ok(self): pass\n")
        for cmd in (argv, "python3 -m unittest discover -q", "python3 -m unittest discover; printf '%20000s' x",
                    "echo 'Ran 0 tests in 0.001s'",
                    "python3 -c 'print(1)'", "echo 'python3 -m unittest discover'"):
            with self.subTest(cmd=cmd):
                self.assertTrue(run_checks(self.root, {"steps": [step("test", cmd)]})["green"])

    def test_missing_tools_and_all_skipped(self):
        missing = step("extra", requires="missing-tool-8904ae", optional=True)
        result = run_checks(self.root, {"steps": [missing, step("ok")]})
        self.assertEqual(result["status"], "pass")
        self.assertEqual(result["steps"][0]["status"], "skipped")
        self.assertFalse(run_checks(self.root, {"steps": [missing]})["green"])
        result = run_checks(self.root, {"steps": [dict(missing, optional=False), step("ok")]})
        self.assertEqual(result["failed"], ["extra"])


class Evidence(unittest.TestCase):
    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.root, env=self.env).decode().strip()

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.env = {"PATH": os.environ["PATH"], "HOME": str(self.root), "GIT_CONFIG_NOSYSTEM": "1"}
        self.git("init", "-q")
        for name in ("first.py", "second.txt", "deleted.py"):
            (self.root / name).write_text("before\n")
        self.git("add", ".")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "commit", "-qm", "Synthetic base")
        (self.root / "first.py").write_text("after\n")
        self.git("add", "first.py")
        (self.root / "second.txt").write_text("unstaged\n")
        (self.root / "deleted.py").unlink()
        (self.root / "-new file.py").write_text("untracked\n")

    def test_git_evidence_selection_and_commands_ignore_ambient_checkout(self):
        with tempfile.TemporaryDirectory() as folder:
            decoy = Path(folder).resolve()
            self.git("clone", "-q", "--no-local", ".", str(decoy))
            self.git("config", "core.fsmonitor", "unexpected-monitor")
            (self.root / "second.txt").write_text("trailing  \n")
            config = {"steps": [step("all", "git diff --check")],
                      "local_checks": [step("selected", "git diff --check", paths=["*"])]}
            with patch.dict(os.environ, GIT_DIR=str(decoy / ".git"), GIT_WORK_TREE=str(decoy),
                            GIT_INDEX_FILE=str(decoy / ".git/index")):
                self.assertIn("second.txt", change_index(self.root)["files"])
                self.assertEqual(run_checks(self.root, config, local=True)["failed"], ["selected"])
                self.assertEqual(run_checks(self.root, config)["failed"], ["all"])
                monitor = run_checks(self.root, {"steps": [step("monitor", "git config --get core.fsmonitor")]})
                self.assertEqual(monitor["steps"][0]["output"].strip(), "false")

    def test_local_union_or_fallback(self):
        config = {"steps": [step("all")], "local_checks": [
            step("first", paths=["first.py"]), step("second", paths=["second.*"]),
            step("deleted", paths=["deleted.py"]), step("added", paths=["-*"]), step("unused", paths=["*.js"]),
        ]}

        def names():
            result = run_checks(self.root, config, local=True)
            self.assertFalse(result["green"])
            return [r["name"] for r in result["steps"]]

        self.assertEqual(names(), ["first", "second", "deleted", "added"])
        (self.root / "extra").write_text("unmapped")
        self.assertEqual(names(), ["all"])
        config["fingerprint_exclude"] = ["extra"]
        self.assertEqual(names(), ["first", "second", "deleted", "added"])

    def test_index_patch_and_lenses(self):
        before = self.git("status", "--porcelain")
        report = change_index(self.root)
        json.dumps(report, allow_nan=False)
        self.assertEqual(report["commit"], self.git("rev-parse", "HEAD"))
        self.assertEqual(report["files"], {"first.py": "M", "second.txt": "M", "deleted.py": "D",
                                           "-new file.py": "A"})
        self.assertEqual(report["untracked"], ["-new file.py"])
        for fragment in ("-before", "+after", "+unstaged", "+untracked", "deleted file mode"):
            self.assertIn(fragment, report["comparison"]["patch"])
        self.assertEqual(len(report["suggested_lenses"]), 5)
        self.assertEqual(before, self.git("status", "--porcelain"))
        (self.root / "note.md").write_text("updated\n")
        docs = change_index(self.root, previous=report)
        self.assertEqual(docs["since_previous"], ["note.md"])
        self.assertEqual(docs["suggested_lenses"], ["documentation"])
        (self.root / "first.py").write_text("again\n")
        logic = change_index(self.root, previous=docs, impacts=["logic"])
        self.assertEqual(logic["suggested_lenses"], ["testing", "quality"])
        (self.root / "service.proto").write_text("api\n")
        contract = change_index(self.root, previous=logic)
        self.assertIn("documentation", contract["suggested_lenses"])
        self.assertIn("implementation", contract["suggested_lenses"])

    def test_hidden_index_flags_block_incomplete_review(self):
        for flag in ("assume-unchanged", "skip-worktree"):
            with self.subTest(flag=flag):
                self.git("update-index", "--" + flag, "second.txt")
                try:
                    with self.assertRaisesRegex(ValueError, "hidden"):
                        change_index(self.root)
                finally:
                    self.git("update-index", "--no-" + flag, "second.txt")

    def test_transcript_omissions_are_per_file_across_patch_layers(self):
        (self.root / "chat.txt").write_text("User: synthetic query\nAssistant: synthetic answer\n")
        (self.root / "data.json").write_text('{"messages":["synthetic message"]}')
        (self.root / "record.json").write_text('[{"role":"user","content":"synthetic content"}]')
        self.git("add", "chat.txt")
        (self.root / "chat.txt").write_text("ordinary replacement\n")
        (self.root / "second.txt").write_text("  Assistant: synthetic reply\n")
        (self.root / "ordinary.txt").write_text("regular change here\n")
        report = change_index(self.root)["comparison"]
        for comparison in (report, redact(report)):
            self.assertNotIn("synthetic", comparison["patch"])
            self.assertIn("+regular change here", comparison["patch"])
            self.assertIn("+after", comparison["patch"])
            self.assertEqual({item["path"] for item in comparison["omitted"]},
                             {"chat.txt", "data.json", "record.json", "second.txt"})

    def test_base_and_symlink(self):
        with self.assertRaises(ValueError):
            change_index(self.root, "--unknown")
        with tempfile.TemporaryDirectory() as sibling:
            target = Path(sibling) / "private"
            target.write_text("unrelated contents")
            (self.root / "link").symlink_to(target)
            patch = change_index(self.root)["comparison"]["patch"]
            self.assertNotIn("unrelated contents", patch)
            self.assertIn(str(target), patch)

    def test_staged_and_worktree_transitions_survive_cancellation(self):
        path = self.root / "first.py"
        path.write_text("before\n")
        first = change_index(self.root)
        self.assertIn("first.py", first["files"])
        self.assertIn("+after", first["comparison"]["patch"])
        self.assertIn("-after", first["comparison"]["patch"])
        path.write_text("new staged\n")
        self.git("add", "first.py")
        path.write_text("before\n")
        second = change_index(self.root, previous=first)
        self.assertEqual(second["since_previous"], ["first.py"])
        self.assertIn("+new staged", second["comparison"]["patch"])
        self.assertEqual(change_index(self.root, previous=second)["since_previous"], [])
        self.git("add", "first.py")
        restored = change_index(self.root, previous=second)
        self.assertNotIn("first.py", restored["files"])
        self.assertEqual(restored["since_previous"], ["first.py"])

    def test_staged_add_then_delete_and_staged_delete_then_recreate(self):
        self.git("add", "--", "-new file.py", "deleted.py")
        (self.root / "-new file.py").unlink()
        (self.root / "deleted.py").write_text("recreated\n")
        (self.root / "empty").touch()
        index = change_index(self.root)
        self.assertIn("-new file.py", index["files"])
        self.assertIn("deleted.py", index["files"])
        self.assertEqual(index["untracked"], ["deleted.py", "empty"])
        patch_text = index["comparison"]["patch"]
        for part in ("+untracked", "-untracked", "+recreated", "deleted file mode", "new file mode"):
            self.assertIn(part, patch_text)
        (self.root / "deleted.py").unlink()
        self.assertEqual(change_index(self.root, previous=index)["since_previous"], ["deleted.py"])

    def test_sensitive_and_binary_omitted_from_every_layer(self):
        (self.root / ".aws").mkdir()
        for name in (".netrc", ".aws/private"):
            (self.root / name).write_text("never show original\n")
        (self.root / "old.bin").write_bytes(b"\0never show original")
        self.git("add", ".netrc", ".aws", "old.bin")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.org",
                 "commit", "-qm", "Private fixtures")
        (self.root / ".netrc").write_text("never show staged\n")
        (self.root / "old.bin").unlink()
        (self.root / ".aws/private").unlink()
        (self.root / "staged.bin").write_bytes(b"\0never show staged")
        self.git("add", ".netrc", ".aws", "old.bin", "staged.bin")
        (self.root / ".netrc").write_text("never show unstaged\n")
        (self.root / ".env.local").write_text("never show untracked\n")
        (self.root / "data.bin").write_bytes(b"\0never show untracked")
        (self.root / "forced.dat").write_bytes(b"\0never show as text")
        (self.root / ".gitattributes").write_text("*.dat diff\n")
        index = change_index(self.root)
        encoded = json.dumps(index)
        for forbidden in ("never show", "GIT binary patch", "literal 0"):
            self.assertNotIn(forbidden, encoded)
        self.assertIn("+unstaged", index["comparison"]["patch"])
        omissions = {item["path"]: item["reason"] for item in index["comparison"]["omitted"]}
        for name in (".netrc", ".aws/private", ".env.local"):
            self.assertEqual(omissions[name], "sensitive")
        for name in ("old.bin", "staged.bin", "data.bin", "forced.dat"):
            self.assertEqual(omissions[name], "binary")

    def test_directory_replacing_file_does_not_include_sensitive_descendants(self):
        path = self.root / "first.py"
        path.unlink()
        path.mkdir()
        (path / ".netrc").write_text("private fixture")
        (path / "ordinary").write_text("visible fixture")
        self.git("add", "first.py")
        (path / "ordinary").write_text("new draft")
        index = change_index(self.root)
        self.assertNotIn("private fixture", json.dumps(index))
        self.assertEqual(index["files"]["first.py/ordinary"], "A")
        self.assertEqual(index["staged"]["first.py"], "D")
        self.assertEqual(index["unstaged"]["first.py/ordinary"], "M")
        self.assertIn("+visible fixture", index["comparison"]["patch"])
        self.assertIn("+new draft", index["comparison"]["patch"])
