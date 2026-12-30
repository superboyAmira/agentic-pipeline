"""Offline sensitivity checks. Only these bundled sources and edits can execute."""
import hashlib
import os
from pathlib import Path
import stat
import sys
import tempfile

from . import checks

_SOURCE = b"""def cents(amount):
    return amount * 100


def can_read(owner, actor):
    return owner == actor
"""
_SUITE = b"""import unittest
from subject import cents, can_read


class Regression(unittest.TestCase):
    def test_currency(self):
        self.assertEqual(cents(7), 700)

    def test_access(self):
        self.assertFalse(can_read('owner', 'guest'))
"""
_TRIVIAL = b"""import unittest
from subject import cents, can_read


class Smoke(unittest.TestCase):
    def test_import(self):
        self.assertTrue(callable(cents) and callable(can_read))
"""
SUITES = {"regression": _SUITE, "trivial": _TRIVIAL}
_VARIANTS = {
    "currency": ("subject.py", b"amount * 100", b"amount * 10"),
    "access": ("subject.py", b"owner == actor", b"owner != actor"),
}
# Keep reviewed digests independent of the editable fixture literals.
_PINS = {
    "source": "8d152173c5d875ef22fb6b4402eb130f9e0ccf1a37a04bd4f110e968183116e0",
    "regression": "42be2a35e87c312682e34ac964bda54ffe84e7cc50622563077d80e5bf46ba51",
    "trivial": "2f38f3913f2b6c6ee0895084cd359f3789b07472d5369a0a5b0d85cc7c8495af",
    "currency": "fb473cd8922b23b9d5ce09c1706a7ac90810880e5033daa28e95affcb58488e7",
    "access": "69c5bab7d4eede570811901295317125adab8ba8d8737bc9d6d04440bf96e1dd",
}


def _pinned(name, content):
    return 0 < len(content) <= 4096 and hashlib.sha256(content).hexdigest() == _PINS.get(name)


def _read(root, name):
    if name not in ("subject.py", "test_subject.py") or root.resolve(strict=True) != root:
        raise ValueError("unsafe fixture path")
    path = root / name
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 4096:
            raise ValueError("unsafe fixture file")
        return stream.read(4097)


def _replace(source, name, old, new):
    if (name != "subject.py" or not _pinned("source", source)
            or not old or old == new or source.count(old) != 1 or len(new) > 256):
        raise ValueError("stale or invalid replacement")
    changed = source.replace(old, new, 1)
    compile(changed, name, "exec")
    if (name, old, new) not in _VARIANTS.values():
        raise ValueError("unapproved replacement")
    return changed


def _check(root, suite, variant):
    if (root.is_symlink() or root.resolve(strict=True) != root or stat.S_IMODE(root.stat().st_mode) != 0o700
            or any(root.iterdir()) or any((p / ".git").exists() for p in (root, *root.parents))):
        raise ValueError("unsafe fixture directory")
    if not _pinned("source", _SOURCE) or not _pinned(suite, SUITES[suite]):
        raise ValueError("stale fixture inputs")
    expected = {"subject.py": _SOURCE, "test_subject.py": SUITES[suite]}
    if variant:
        expected["subject.py"] = _replace(_SOURCE, *_VARIANTS[variant])
        if not _pinned(variant, expected["subject.py"]):
            raise ValueError("unapproved variant")
    for name, content in expected.items():
        with (root / name).open("xb") as file:
            file.write(content)

    def intact():
        return (set(p.name for p in root.iterdir()) == expected.keys()
                and all(_read(root, name) == content for name, content in expected.items()))

    if not intact():
        raise ValueError("stale fixture inputs")
    command = ["/usr/bin/env", "-i", f"HOME={root}", f"TMPDIR={root}", sys.executable, "-I", "-B", "-S",
               "-m", "unittest", "discover", "-v"]
    row = checks.run_checks(root, {"steps": [dict(name="fixture", cmd=command, timeout=10)]})["steps"][0]
    if not intact():
        raise ValueError("fixture inputs changed")
    return row


def _outcome(row, suite):
    evidence = row.get("inventory")
    if (not checks.consistent(evidence, "unittest") or evidence["cached"] or evidence["skipped"]
            or not evidence["complete"] or evidence["subtests"] or row["truncated"]
            or "background process" in row.get("reason", "")):
        return "invalid"
    expected = ({"test_subject.Regression.test_currency", "test_subject.Regression.test_access"}
                if suite == "regression" else {"test_subject.Smoke.test_import"})
    if {test["name"] for test in evidence["tests"]} != expected:
        return "invalid"
    if row["exit_code"] == 0 and row["status"] == "pass" and not evidence["failed"]:
        return "survived"
    if (row["exit_code"] == 1 and row["status"] == "fail" and evidence["failed"]
            and "AssertionError" in row["output"] and "ERROR:" not in row["output"]):
        return "detected"
    return "invalid"


def run(suite="regression"):
    if suite not in SUITES:
        raise ValueError("unknown mutation fixture")
    # gettempdir() itself probes the directory with a write, before we can check it.
    parent = Path(os.environ.get("TMPDIR") or "/tmp").resolve(strict=True)
    if any((p / ".git").exists() for p in (parent, *parent.parents)):
        raise ValueError("temporary directory inside checkout")

    def measure(variant):
        try:
            with tempfile.TemporaryDirectory(dir=parent) as directory:
                return _outcome(_check(Path(directory), suite, variant), suite)
        except (OSError, SyntaxError, ValueError, RuntimeError):
            return "invalid"

    clean = measure(None) == "survived"
    outcomes = [{"variant": name, "status": measure(name) if clean else "invalid"} for name in _VARIANTS]
    return dict(suite=suite, control="pass" if clean else "invalid", variants=outcomes,
                success=clean and all(item["status"] == "detected" for item in outcomes))
