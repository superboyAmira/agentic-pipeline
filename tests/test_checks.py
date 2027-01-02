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

from pipeline.checks import _filter_keys, change_index, review_facts, run_checks
from pipeline.privacy import redact


def step(name, cmd="true", **kwargs):
    return dict(name=name, cmd=cmd, **kwargs)


class Checks(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.config = {"steps": [step("first"), step("second")]}

    def test_protected_check_rejects_filtered_or_skipped_required_case_at_exit_zero(self):
        from pipeline.config import resolve_config

        suite = self.root / "test_report.py"
        suite.write_text("import unittest\nclass T(unittest.TestCase):\n"
                         " def test_smoke(self): pass\n"
                         " def test_content(self): self.skipTest('disabled')\n")
        for selection in ("", " -k smoke"):
            spec = step("report", "python3 -B -m unittest -v" + selection,
                        inventory=dict(tests=["test_report.T.test_content"], allow_skips=True),
                        protected_inputs=["test_report.py"])
            config = resolve_config(self.root, restrictions=dict(steps=[spec]))
            result = run_checks(self.root, config)
            row = next(row for row in result["steps"] if row["name"] == "report")
            self.assertEqual(row["exit_code"], 0, row)
            self.assertEqual(row["inventory"]["skipped"], int(not selection))
            self.assertIn("mandatory test", row["reason"])
            self.assertFalse(result["green"])

    def test_protected_check_rehashes_before_and_after_its_own_command(self):
        from pipeline.config import resolve_config

        suite = self.root / "test_report.py"
        data = self.root / "input.txt"
        data.write_text("original")
        suite.write_text("import unittest\nfrom pathlib import Path\nclass T(unittest.TestCase):\n"
                         " def test_content(self): Path('input.txt').write_text('changed')\n")
        spec = step("report", "python3 -B -m unittest -v test_report",
                    inventory=dict(tests=["test_report.T.test_content"]),
                    protected_inputs=["test_report.py", "input.txt"])
        config = resolve_config(self.root, restrictions=dict(steps=[spec]))
        for code in (0, None):
            result = run_checks(self.root, config, only="report")
            row = result["steps"][0]
            self.assertEqual(row["exit_code"], code)
            self.assertEqual(row["status"], "fail")
            self.assertIn("protected verification inputs", row["reason"])
            self.assertNotIn("protected_digest", row)

    def test_git_evidence_timeout_is_bounded(self):
        with patch("pipeline.checks.subprocess.run", side_effect=subprocess.TimeoutExpired("git", 1)) as run:
            with self.assertRaisesRegex(ValueError, "timed out"):
                change_index(self.root)
        self.assertTrue(0 < run.call_args.kwargs["timeout"] <= 60)

    def test_invalid_timeouts_rejected_before_launch(self):
        with patch("pipeline.checks.subprocess.Popen") as launch:
            for value in (True, False, 0, -1, None, "2", float("nan"), float("inf"), float("-inf")):
                for config in (dict(self.config, timeout_s=value), dict(steps=[step("bad", timeout=value)]),
                               dict(steps=[step("bad", timeout_s=value)])):
                    with self.subTest(config=config), self.assertRaisesRegex(ValueError, "positive timeouts"):
                        run_checks(self.root, config)
            launch.assert_not_called()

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
        self.assertEqual(result["steps"][0]["streams"], {"stdout": True, "stderr": False})
        time.sleep(0.55)
        self.assertFalse(marker.exists())

    def test_check_observations_capture_both_descriptors_without_copying_output(self):
        script = "import sys; print('stdout text'); print('stderr text', file=sys.stderr); sys.exit(7)"
        cmd = [sys.executable, "-c", script]
        observations = run_checks(self.root, {"steps": [step("failure", cmd)]})["steps"][0]
        self.assertEqual(review_facts(observations), dict(exit_code=7, streams=dict(stdout=True, stderr=True)))
        self.assertEqual(observations["output"], "")
        self.assertEqual(observations["failed_hints"], [
            "Mixed stdout and stderr withheld to protect sensitive values.",
            "Inspect the failing check in a private terminal."])
        self.assertNotIn("stdout text", json.dumps(observations))
        self.assertNotIn("stderr text", json.dumps(observations))

    def test_mixed_formatter_failure_reports_only_allowlisted_details(self):
        black = self.root / "black"
        black.write_text("#!/bin/sh\nprintf 'password='\nprintf 'NEVER_SHOW' >&2\nexit 1\n")
        black.chmod(0o755)
        result = run_checks(self.root, {"steps": [step("format", [str(black), "--check", "."])]})["steps"][0]
        self.assertNotIn("NEVER_SHOW", json.dumps(result))
        self.assertIn("The formatting check reported differences.", result["failed_hints"])
        self.assertEqual(review_facts(result), dict(exit_code=1, streams=dict(stdout=True, stderr=True),
                                                    format=dict(tool="black", clean=False)))

    def test_gofmt_listing_observations_do_not_change_gates(self):
        tool = self.root / "gofmt"
        tool.write_text("#!/bin/sh\ncase \"$2\" in\n"
                        "dirty) echo PRIVATE_PATH;;\nwarning) echo warning >&2;;\nerror) exit 2;;\nesac\n")
        tool.chmod(0o755)
        steps = [step(name, ["gofmt", "-l", name]) for name in ("clean", "dirty", "warning", "error")]
        with patch.dict(os.environ, PATH=str(self.root) + os.pathsep + os.environ["PATH"]):
            clean, dirty, warning, error = run_checks(self.root, {"steps": steps})["steps"]
        self.assertEqual(review_facts(clean)["format"], dict(tool="gofmt", clean=True))
        self.assertEqual(review_facts(dirty)["format"], dict(tool="gofmt", clean=False))
        self.assertEqual(dirty["status"], "pass")
        self.assertNotIn("PRIVATE_PATH", json.dumps(review_facts(dirty)))
        for row in (warning, error):
            self.assertNotIn("format", review_facts(row))
        for streams in (dirty["streams"], warning["streams"], dict(stdout=None, stderr=None)):
            with self.assertRaisesRegex(ValueError, "formatter"):
                review_facts(dict(clean, streams=streams))

    def test_gofmt_ignores_ambiguous_invocations(self):
        tool = self.root / "gofmt"
        tool.write_text("#!/bin/sh\nexit 0\n")
        tool.chmod(0o755)
        commands = ("gofmt -l . > /dev/null", "gofmt -l . 2>/dev/null", "gofmt -l . | cat",
                    "gofmt -l -s .", "gofmt -l", "env gofmt -l .", "echo gofmt -l .", "./gofmt -l .",
                    "gofmt -l 'main.go'", ["gofmt", "-l", "file name.go"])
        for command in commands:
            with self.subTest(command=command), patch.dict(os.environ, PATH=str(self.root) + ":" + os.environ["PATH"]):
                row = run_checks(self.root, {"steps": [step("fmt", command)]})["steps"][0]
                self.assertEqual(row["status"], "pass")
                self.assertNotIn("format", review_facts(row))

    def test_mixed_streams_retain_test_inventory(self):
        (self.root / "test_mixed.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n    def test_case(self): print('diagnostic')\n")
        cmd = [sys.executable, "-B", "-m", "unittest", "-v", "test_mixed"]
        result = run_checks(self.root, {"steps": [step("tests", cmd)]})["steps"][0]
        self.assertEqual(result["streams"], dict(stdout=True, stderr=True))
        self.assertEqual(result["output"], "")
        self.assertEqual(result["status"], "pass")
        self.assertEqual(result["inventory"]["tests"], [
            dict(package="", name="test_mixed.T.test_case", status="pass")])

    def test_split_credentials_never_reach_output_or_hints(self):
        for chunks in ((b"password=", b"NEVER_SHOW\n"),
                       (b"password=", b"NEVER_SHOW", b"\n"),
                       (b"pass", b"word=", b"NEVER_SHOW\n")):
            for first in (1, 2):
                with self.subTest(first=first, chunks=chunks):
                    writes = list(zip((first, 3 - first, first), chunks))
                    script = f"import os\nfor fd, part in {writes!r}: os.write(fd, part)\nraise SystemExit(1)"
                    cmd = [sys.executable, "-c", script]
                    result = run_checks(self.root, {"steps": [step("private", cmd)]})["steps"][0]
                    self.assertEqual(result["streams"], dict(stdout=True, stderr=True))
                    self.assertNotIn("NEVER_SHOW", json.dumps(result))

    def test_separate_stream_capture_masks_private_key_and_other_stream_body(self):
        script = ("import os,time; os.write(1,b'-----BEGIN OPENSSH '); time.sleep(0.02); "
                  "os.write(1,b'PRIVATE KEY-----\\n'); os.write(2,b'NEVER_SHOW\\n'); "
                  "os.write(2,b'-----END OPENSSH PRIVATE KEY-----\\n')")
        cmd = [sys.executable, "-c", script]
        result = run_checks(self.root, {"steps": [step("private", cmd)]})["steps"][0]
        self.assertEqual(review_facts(result), dict(exit_code=0, streams=dict(stdout=True, stderr=True)))
        self.assertNotIn("NEVER_SHOW", json.dumps(result))

    def test_grounded_coverage_reports_exclude_raw_output(self):
        go = self.root / "go"
        go.write_text("#!/bin/sh\nprintf 'ok  \\tsynthetic/private-path\\t0.001s\\tcoverage: 83.4%% of statements\\n'\n"
                      "printf 'ok  \\tsynthetic/other\\t0.004s\\tcoverage: 99.99%% of statements\\n'\n")
        go.chmod(0o755)
        steps = [step("coverage", [str(go), "test", "-cover", "./..."]),
                 step("unrecognized", [str(go), "test", "./..."]),
                 step("compound", shlex.join([str(go), "test", "-cover"]) + " && true")]
        results = run_checks(self.root, {"steps": steps})["steps"]
        self.assertEqual(review_facts(results[0])["coverage"], dict(
            tool="go-test-cover", reports=2, min_basis_points=8340, max_basis_points=9999))
        self.assertNotIn("private-path", json.dumps(review_facts(results[0])))
        self.assertNotIn("coverage", review_facts(results[1]))
        self.assertNotIn("coverage", review_facts(results[2]))
        with self.assertRaisesRegex(ValueError, "invalid review coverage"):
            review_facts(dict(results[0], coverage={**results[0]["coverage"], "output": "private"}))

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

    def test_git_diff_check_records_actual_formatter_status(self):
        (self.root / "first.py").write_text("whitespace  \n")
        steps = [step("working", "git diff --check"), step("staged", "git diff --cached --check"),
                 step("path", ["git", "diff", "--", "--check"])]
        bad, good, unrelated = (review_facts(row) for row in run_checks(self.root, {"steps": steps})["steps"])
        self.assertEqual(bad["exit_code"], 2)
        self.assertEqual(bad["format"], dict(tool="git-diff-check", clean=False))
        self.assertEqual(good["format"], dict(tool="git-diff-check", clean=True))
        self.assertNotIn("format", unrelated)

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

    def test_index_batches_listing_and_detects_replacement_with_preserved_mtime(self):
        self.git("config", "core.trustctime", "false")
        self.git("config", "core.checkStat", "minimal")
        path = self.root / "first.py"
        before = change_index(self.root)
        meta = path.stat()
        replacement = self.root / "replacement"
        replacement.write_text("other\n")
        os.utime(replacement, ns=(meta.st_atime_ns, meta.st_mtime_ns))
        replacement.replace(path)
        with patch("pipeline.checks.subprocess.run", wraps=subprocess.run) as run:
            after = change_index(self.root, previous=before)
        self.assertEqual(sum("ls-files" in call.args[0] for call in run.call_args_list), 1)
        self.assertIn("first.py", after["since_previous"])
        self.assertIn("+other", after["comparison"]["patch"])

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


class InventoryTests(unittest.TestCase):
    def evidence(self, events, *, runner="go-json"):
        from pipeline.checks import Inventory

        stream = Inventory([runner])
        text = events if isinstance(events, str) else "\n".join(json.dumps(event) for event in events)
        data = text.encode()
        for start in range(0, len(data), 137):
            stream.feed(data[start:start+137])
        return stream.finish()

    def test_go_stream_requires_consistent_named_execution(self):
        from pipeline.acceptance import inventory_error

        def event(action, name=None, **extra):
            return dict(Package="project", Action=action, **({"Test": name} if name else {}), **extra)

        start, finish = event("start"), event("pass")
        run, passed, skipped = [event(action, "TestPay") for action in ("run", "pass", "skip")]
        nested = [event(action, "TestPay/EUR") for action in ("run", "pass")]
        long = event("output", Output="." * 18000)
        success = [start, run, *nested, passed, long, finish]
        inventory = self.evidence(success)
        self.assertTrue(inventory["valid"])
        self.assertEqual((inventory["collected"], inventory["executed"], inventory["passed"]), (2, 2, 2))
        spec = dict(tests=["TestPay"], subtests=["project::TestPay/EUR"])
        self.assertFalse(inventory_error(spec, inventory))
        for invalid in ([start, finish], [start, run, skipped, finish], [start, passed, finish],
                        [start, run, passed, skipped, finish], [start, run, run, passed, finish],
                        [start, run, *nested, finish], [start, *nested, finish],
                        [start, run, nested[0], event("skip", "TestPay/EUR"), passed, finish],
                        [start, run, passed, event("fail")], success[:-1], success + [passed]):
            self.assertFalse(self.evidence(invalid)["valid"], invalid[:2])
        mixed = [start, run, passed, event("run", "TestOther"), event("skip", "TestOther"), finish]
        cached = self.evidence([*success[:-1], event("output", Output="ok project (cached)"), finish])
        self.assertTrue(cached["cached"])
        self.assertTrue(inventory_error(spec, cached))
        self.assertTrue(inventory_error(spec, self.evidence(mixed)))
        self.assertFalse(inventory_error(dict(tests=["TestPay"], allow_skips=True), self.evidence(mixed)))
        self.assertTrue(inventory_error(dict(tests=["TestOther"], allow_skips=True), self.evidence(mixed)))
        self.assertTrue(inventory_error(dict(subtests=["TestPay/USD"]), inventory))
        for changed in (dict(executed=0), dict(passed=1), dict(skipped=1), dict(tests=[]),
                        dict(complete=False), dict(truncated=True), dict(failed=1), dict(valid=False)):
            self.assertTrue(inventory_error(spec, dict(inventory, **changed)))

    def test_verbose_docstrings_retain_only_method_names_and_match_summary(self):
        from io import StringIO
        from pipeline.acceptance import inventory_error

        class Example(unittest.TestCase):
            def test_documented(self):
                """First line with PRIVATE text.
                The runner uses the first line only.
                """

            def test_plain(self):
                pass

        suite = unittest.defaultTestLoader.loadTestsFromTestCase(Example)
        names = [case.id() for case in suite]
        stream = StringIO()
        unittest.TextTestRunner(stream=stream, verbosity=2).run(suite)
        evidence = self.evidence(stream.getvalue(), runner="unittest")
        self.assertTrue(evidence["valid"], evidence)
        self.assertEqual(evidence["passed"], 2)
        self.assertEqual([case["name"] for case in evidence["tests"]], names)
        self.assertFalse(inventory_error(dict(tests=names), evidence))
        self.assertNotIn("PRIVATE", json.dumps(evidence))

        header = "test_real (case.T.test_real)\n"
        summary = "Ran 1 test in 0.001s\nOK\n"
        for text in (header + summary, header + "test_fake (case.T.test_fake) ... ok\n" + summary,
                     header + "first ... FAIL\n" + summary, header + "first ... skipped 'off'\n" + summary,
                     header + "first ... FAIL ... ok\n" + summary, "FAILED (fake)\n" + summary,
                     header + "interrupted\nfirst ... ok\n" + summary,
                     header + "first ... ok\n" + header + "second ... ok\n" + summary,
                     summary + header + "late ... ok\n"):
            with self.subTest(text=text):
                self.assertFalse(self.evidence(text, runner="unittest")["valid"])

    def test_python_contradictory_or_incomplete_summaries(self):
        from pipeline.acceptance import inventory_error
        from pipeline.checks import _runners

        self.assertEqual(list(_runners("env go test ./... -json")), ["go-json"])
        self.assertEqual(list(_runners("bash -c 'go test -json=true .'")), ["go-json"])
        self.assertFalse(list(_runners("echo 'go test -json'")))
        line = "test_a (case.T.test_a) ... ok\n"
        summary = "Ran 1 test in 0.001s\nOK\n"
        for data in ("", line, summary * 2, "Ran 1 test in 0.001s\n", line + line + summary,
                     line + summary.replace("OK", "OK (skipped=1)"), summary.replace("OK", "OK (errors=1)"),
                     summary.replace("1 test", "0 tests"), line + summary.replace("1 test", "2 tests")):
            self.assertFalse(self.evidence(data, runner="unittest")["valid"], data)
        for data in (summary, "x" * 70000 + "\n" + line + summary):
            evidence = self.evidence(data, runner="unittest")
            self.assertTrue(evidence["valid"])
            self.assertTrue(inventory_error(dict(tests=["case.T.test_a"]), evidence))
        subtest = "test_a (case.T.test_a) (x=1) ... skipped 'disabled'\n"
        evidence = self.evidence(subtest + summary.replace("OK", "OK (skipped=1)"), runner="unittest")
        self.assertFalse(evidence["valid"])
        self.assertEqual(evidence["subtests"][0]["name"], "case.T.test_a (x=1)")

    def test_real_python_skips_verbose_names_and_unavailable_subtests(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            fixture = root / "test_suite.py"
            skipped = "import unittest\nclass T(unittest.TestCase):\n def test_a(self): self.skipTest('x')\n"
            fixture.write_text(skipped)
            command = "python3 -B -m unittest discover"
            for args in ("", " -v", " -q; printf '%20000s' x"):
                result = run_checks(root, dict(steps=[step("test", command + args)]))
                self.assertFalse(result["green"])
                self.assertEqual(result["steps"][0]["inventory"]["executed"], 0)
            fixture.write_text(skipped + " def test_b(self):\n  with self.subTest(n=1): pass\n")
            required = dict(tests=["test_suite.T.test_b"], allow_skips=True)
            for spec, expected in ((required, True), (dict(required, subtests=["test_suite.T.test_b (n=1)"]), False),
                                   (dict(required, allow_skips=False), False)):
                result = run_checks(root, dict(steps=[step("test", command + " -v; printf '%20000s' x",
                                                           inventory=spec)]))
                self.assertEqual(result["green"], expected, result)
                self.assertTrue(result["steps"][0]["truncated"])
            for cmd in ("true", command):
                self.assertFalse(run_checks(root, dict(steps=[step("test", cmd, inventory=required)]))["green"])
