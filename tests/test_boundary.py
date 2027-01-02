"""Opt-in boundary verification using a disposable project adapter and oracle."""
import json
import subprocess
from unittest.mock import patch

from pipeline import boundary, checks, cli, config, settings, verification
from pipeline.artifacts import read_task_artifact
from tests.test_dispatch import PipelineFixture


# This sample project rejects conflicts, coalesces duplicates and serializes
# distinct keys in sorted order. The source selects real defects in those rules.
ADAPTER = r'''
import json, sys, time
from pathlib import Path

mode = Path("source").read_text().strip()

def render(rows, fail_output):
    if fail_output:
        try:
            raise OSError("closed output")
        except OSError:
            return "io-error"
    if any(len(pair) != 2 for pair in rows):
        return "invalid"
    result = {}
    for key, value in rows:
        if key in result and mode != "broken":
            if result[key] != value:
                return "conflict"
            continue
        if mode == "broken":
            value = result.get(key, "") + value.replace("\x00", "")
        result[key] = value
    if len(result) > 100:
        return len(result)
    return sorted(result.items())

if mode == "timeout":
    time.sleep(20)
if mode == "oversize":
    print(" " * 200000)
if mode == "noisy":
    print("private stderr data", file=sys.stderr)
if mode == "malformed":
    print("private stdout data")
    sys.exit(0)
results = [render(case["rows"], case["fail_output"]) for case in json.load(sys.stdin)]
if mode == "unstable":
    results[-1].reverse()
if mode == "leak":
    results[-1] = "private response data"
print(json.dumps(results))
'''
EXPECTED = dict(conflict="conflict", duplicate=[["a", "1"]], overlap=[["a", "1"], ["a/b", "2"]],
                escaping=[["a|b", '"\\\t\n\r\0\x1b']], empty=[], invalid="invalid", large=1024,
                output_failure="io-error", repeat=[["a", "1"], ["b", "2"]])


class BoundaryTests(PipelineFixture):
    def configure_suite(self, **options):
        self.adapter = self.root / "adapter.py"
        self.adapter.write_text(ADAPTER)
        self.oracle = self.root / "oracle.json"
        self.oracle.write_text(json.dumps(EXPECTED))
        step = dict(name="edges", cmd="python3 -B adapter.py", blocking=True, boundary="oracle.json")
        step.update(options)
        self.rules.write_text(json.dumps(dict(steps=[step, dict(name="test", cmd="git diff --check")])))

    def start_task(self):
        self.configure_suite()
        self.git("add", ".")
        self.git("commit", "-qm", "boundary rules")
        self.run_task()

    def test_concrete_mismatches_block_step_and_replay_only_when_authorized(self):
        self.start_task()
        self.begin("4")
        job = self.reserve()
        self.report(job)
        self.assertTrue(self.invoke(verification.verify)["green"])
        self.invoke(verification.accept, item_id=job["item_id"], reason="checked")
        self.end("4")
        self.begin("4.5")
        self.file.write_text("broken\n")
        before = self.git("status", "--porcelain")
        result = self.invoke(verification.verify)
        self.assertEqual(result["status"], "fail")
        self.assertEqual(result["not_run"], ["test"])
        self.assertEqual(result["steps"][0]["boundary"]["mismatches"], ["conflict", "duplicate", "escaping"])
        self.assertFalse(self.db.execute("SELECT 1 FROM artifacts WHERE kind='regression'").fetchone())
        with self.assertRaisesRegex(ValueError, "fresh full"):
            self.end("4.5")
        args = cli.parser().parse_args(["verify", *self.flags, "--save-regressions"])
        saved = args.handler(self.registry, args)
        key = saved["steps"][0]["boundary"]["regression"]
        data = read_task_artifact(self.registry, self.task, key, kind="regression",
                                  name=f"regression-{saved['verification_id']}.json")
        self.assertEqual(data.encode(), boundary.INPUT)
        replay = subprocess.run(["python3", "-B", "adapter.py"], cwd=self.root, input=data.encode(),
                                capture_output=True, check=True, timeout=5)
        self.assertEqual(boundary.compare(replay.stdout, EXPECTED), result["steps"][0]["boundary"])
        self.assertEqual(before, self.git("status", "--porcelain"))
        self.file.write_text("base\n")
        self.assertTrue(self.invoke(verification.verify, save_regressions=True)["green"])
        self.end("4.5")

    def test_exact_repeat_and_invalid_output_fail_closed_without_logs(self):
        self.configure_suite(timeout=1)
        cfg = config.resolve_config(self.root)
        batch = cli.execute(cli.parser().parse_args(["boundary-cases"]))
        self.assertEqual(batch, json.loads(boundary.INPUT))
        self.assertEqual(batch[0], batch[-1])
        self.assertEqual(len(batch[-3]["rows"]), 1024)
        for mode in ("unstable", "leak", "malformed", "noisy", "oversize", "timeout"):
            with self.subTest(mode=mode):
                self.file.write_text(mode)
                result = checks.run_checks(self.root, cfg)
                row = result["steps"][0]
                self.assertEqual(result["failed"], ["edges"])
                self.assertEqual(row["output"], "")
                self.assertNotIn("private", json.dumps(result))
                if mode in ("unstable", "leak"):
                    self.assertEqual(row["boundary"]["mismatches"], ["repeat"])
                if mode == "timeout":
                    self.assertIsNone(row["exit_code"])

    def test_mandatory_oracle_script_and_cases_pinned_to_check(self):
        self.start_task()
        result = self.invoke(verification.verify)
        proof = verification.snapshot(self.registry, self.task)
        cfg = settings.effective_config(self.registry, self.task)
        self.assertTrue(result["green"])
        row = result["steps"][0]
        for key in ("protected_digest", "boundary"):
            value = row.pop(key)
            self.assertEqual(verification._verdict(result, "full", cfg), "fail")
            row[key] = value
        for path in (self.oracle, self.adapter):
            original = path.read_text()
            path.write_text(original + "\n")
            with self.assertRaisesRegex(ValueError, "mandatory"):
                verification.require_green(self.registry, proof)
            self.assertEqual(checks.run_checks(self.root, cfg)["status"], "fail")
            path.write_text(original)
        with patch.object(boundary, "SUITE", "changed"):
            with self.assertRaisesRegex(ValueError, "mandatory"):
                verification.require_green(self.registry, proof)
        self.assertEqual(self.invoke(verification.verify, only="test")["status"], "partial")
        with self.assertRaisesRegex(ValueError, "fresh full"):
            verification.require_green(self.registry, proof)

    def test_invalid_configuration_or_oracle_rejected(self):
        for options in (dict(optional=True), dict(blocking=False), dict(boundary="../unsafe"),
                        dict(protected_inputs=["adapter.py"]), dict(boundary=".env"),
                        dict(cmd="git push"), dict(inventory=dict(tests=["fake"]))):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.configure_suite(**options)
                config.resolve_config(self.root)
        self.configure_suite()
        for data in ("{}", "NaN", json.dumps(dict(EXPECTED, repeat=float("nan"))),
                     '{"repeat":1,' + json.dumps(EXPECTED)[1:], " " * 16385 + json.dumps(EXPECTED)):
            with self.subTest(data=data[:10]), self.assertRaisesRegex(ValueError, "oracle"):
                self.oracle.write_text(data)
                config.resolve_config(self.root)
        self.oracle.unlink()
        self.oracle.symlink_to(self.file)
        with self.assertRaisesRegex(ValueError, "symlink"):
            config.resolve_config(self.root)

    def test_strict_json_responses(self):
        values = [EXPECTED[name] for name in boundary.NAMES]
        valid = json.dumps(values).encode()
        for bad in (b"", b"[]", valid + b"{}", valid.replace(b"1024", b"NaN"),
                    valid.replace(b"1024", b'{"id":1,"id":2}'), valid.replace(b"1024", b'"\xff"')):
            with self.subTest(output=bad), self.assertRaisesRegex(ValueError, "invalid boundary"):
                boundary.compare(bad, EXPECTED)
        self.assertEqual(boundary.compare(valid.replace(b"1024", b"1024.0"), EXPECTED)["mismatches"], ["large"])

    def test_no_implicit_boundary_runs_or_saves(self):
        self.run_task()
        with patch.object(boundary, "stdin", side_effect=AssertionError):
            self.assertTrue(self.invoke(verification.verify)["green"])
        with self.assertRaisesRegex(ValueError, "boundary step"):
            self.invoke(verification.verify, save_regressions=True)

    def test_stale_mismatch_does_not_save(self):
        self.start_task()
        self.file.write_text("broken\n")
        original = checks.run_checks

        def changed(*args, **kwargs):
            result = original(*args, **kwargs)
            self.file.write_text("edited\n")
            return result

        with patch.object(checks, "run_checks", side_effect=changed):
            self.assertEqual(self.invoke(verification.verify, save_regressions=True)["status"], "stale")
        self.assertFalse(self.db.execute("SELECT 1 FROM artifacts WHERE kind='regression'").fetchone())
