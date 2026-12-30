"""Exercise the installed command contract without opening a registry."""
from contextlib import redirect_stdout, redirect_stderr
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from pipeline import cli, mutations


class MutationTests(unittest.TestCase):
    def test_real_cli_regression_and_trivial_suites(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder) / "never-created"
            for alias, suite, code, expected in (("evals", "regression", 0, "detected"),
                                                  ("eval", "trivial", 1, "survived")):
                out = StringIO()
                with redirect_stdout(out):
                    self.assertEqual(cli.main(["--home", str(home), alias, "mutate", "--suite", suite]), code)
                result = json.loads(out.getvalue())
                self.assertEqual(result["control"], "pass")
                self.assertEqual(result["variants"], [dict(variant=name, status=expected)
                                                      for name in ("currency", "access")])
            with redirect_stderr(StringIO()):
                self.assertEqual(cli.main(["evals", "mutate", "--cmd", "true"]), 2)
            self.assertFalse(home.exists())

    def test_only_pinned_single_safe_changes(self):
        source = mutations._SOURCE
        path, old, new = mutations._VARIANTS["currency"]
        for args in ((source + b" ", path, old, new), (source, path, b"absent", new),
                     (source, "../subject.py", old, new), (source, path, old, old),
                     (source, path, b"return", new), (source, path, old, b"42")):
            with self.assertRaises(ValueError):
                mutations._replace(*args)
        with self.assertRaises(SyntaxError):
            mutations._replace(source, path, old, b"(")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            target = root / "original.py"
            target.write_bytes(source)
            link = root / path
            link.symlink_to(target)
            with self.assertRaises((ValueError, OSError)):
                mutations._read(root, path)
            with self.assertRaises(ValueError):
                mutations._check(root, "regression", "currency")
            self.assertEqual(target.read_bytes(), source)
            self.assertEqual(mutations._SOURCE, source)

    def test_drift_and_unsafe_variants_never_launch(self):
        with (patch.dict(mutations.SUITES, regression=b"raise RuntimeError"),
              patch.object(mutations.checks, "run_checks") as runner):
            self.assertEqual(mutations.run()["control"], "invalid")
            runner.assert_not_called()
        for edit in (("../subject.py", b"100", b"10"), ("subject.py", b"100", b"("),
                     ("subject.py", b"100", b"999"), ("subject.py", b"absent", b"10")):
            with (tempfile.TemporaryDirectory() as folder,
                  patch.dict(mutations._VARIANTS, currency=edit),
                  patch.object(mutations.checks, "run_checks") as runner):
                with self.assertRaises((ValueError, SyntaxError)):
                    mutations._check(Path(folder).resolve(), "regression", "currency")
                runner.assert_not_called()
                self.assertEqual(list(Path(folder).iterdir()), [])

    def test_bad_control_and_inconclusive_variants(self):
        with patch.object(mutations, "_check", return_value={"inventory": None}) as check:
            result = mutations.run()
            check.assert_called_once()
            self.assertEqual(result["control"], "invalid")
            self.assertFalse(result["success"])
            self.assertTrue(all(row["status"] == "invalid" for row in result["variants"]))
        with tempfile.TemporaryDirectory() as directory:
            row = mutations._check(Path(directory).resolve(), "regression", "access")
        self.assertEqual(mutations._outcome(row, "regression"), "detected")
        for changes in (dict(skipped=1), dict(executed=0), dict(tests=[]), dict(cached=True),
                        dict(truncated=True), dict(complete=False)):
            changed = dict(row, inventory=dict(row["inventory"], **changes))
            self.assertEqual(mutations._outcome(changed, "regression"), "invalid")
        for text in ("SyntaxError", "ERROR: fixture\nAssertionError"):
            self.assertEqual(mutations._outcome(dict(row, output=text), "regression"), "invalid")
