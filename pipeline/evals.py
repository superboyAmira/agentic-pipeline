"""Offline evaluation of a fixed base or a committed descendant.

Only trusted repository checks and explicit acceptance checks are run. A disposable
clone and clean environment isolate normal build tools, not hostile executables.
Passing checks never creates a workflow completion or grants a task approval.
"""
from collections import defaultdict
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
from uuid import uuid4

from . import checks, config, policy, workspace
from .legacy import read_text
from .privacy import redact, safe_json, sensitive_name


def _label(value):
    if (not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", value)
            or sensitive_name(value)):
        raise ValueError("invalid evaluation identifier")
    return value


def _commit(root, ref):
    if not isinstance(ref, str) or not ref.strip() or ref.startswith("-"):
        raise ValueError("invalid evaluation ref")
    return workspace._text(root, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}")


def _source(registry, path):
    try:
        root = path.expanduser().resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ValueError("missing evaluation project") from exc
    home = registry.home.resolve()
    if (root.is_relative_to(home) or home.is_relative_to(root) or redact(str(root)) != str(root)
            or Path(workspace._text(root, "rev-parse", "--show-toplevel")).resolve() != root):
        raise ValueError("expected separate Git project root")
    return root


def _validate(commands):
    if not isinstance(commands, (list, tuple)) or len(commands) > 64:
        raise ValueError("expected a list of acceptance commands")
    for cmd in commands:
        if (policy.check_command(cmd) or len(cmd) > 4096 or redact(cmd) != cmd
                or re.search(r"\b(?:gh|glab|t3|curl|wget|ssh|scp|publish)\b", cmd)):
            raise ValueError("unsafe evaluation command")


def record(registry, path: Path, name, *, base="HEAD", plan=None, acceptance=()):
    root = _source(registry, path)
    name = _label(name)
    _validate(acceptance)
    case = dict(case=name, repo=str(root), base_sha=_commit(root, base), acceptance=list(acceptance))
    if plan is not None:
        rel = plan.relative_to(root) if plan.is_absolute() else plan
        if rel.suffix != ".md" or any(sensitive_name(part) for part in rel.parts):
            raise ValueError("invalid plan name")
        try:
            text = read_text(root, rel)
        except OSError as exc:
            raise ValueError("missing or unsafe evaluation plan") from exc
        if not text.strip() or redact(text) != text:
            raise ValueError("invalid or sensitive plan")
        case.update(plan_path=str(rel), plan=text)
    with registry.transaction() as db:
        if db.execute("SELECT 1 FROM evals WHERE name=? AND status='case'", (name,)).fetchone():
            raise ValueError("case already exists")
        db.execute("INSERT INTO evals(id,name,status,details) VALUES(?,?,'case',?)",
                   (uuid4().hex, name, safe_json(case)))
    return _summary(case)


def _summary(case):
    return {k: v for k, v in case.items() if k != "plan"}


def cases(registry):
    return [_summary(json.loads(row[0])) for row in registry.db.execute(
        "SELECT details FROM evals WHERE status='case' ORDER BY name")]


def _environment(home):
    path = os.pathsep.join(p for p in os.get_exec_path() if Path(p).is_absolute())
    return dict(HOME=str(home), TMPDIR=str(home), PATH=path,
                GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0",
                GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="file", GIT_OPTIONAL_LOCKS="0",
                PYTHONDONTWRITEBYTECODE="1", CI="true")


def _checkout(root, source, sha, env):
    def git(*args):
        subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *args], cwd=root, env=env,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       check=True, timeout=60)

    if not (root / ".git").exists():
        git("init", "--quiet", "--template=")
    # Local transfer through upload-pack, with no worktree registration, shared objects or remote.
    git("fetch", "--quiet", "--depth=1", "--no-tags", "--no-recurse-submodules", str(source), sha)
    git("checkout", "--quiet", "--detach", sha)
    if _commit(root, "HEAD") != sha:
        raise ValueError("checkout mismatch")
    # Do not let a tracked link point a check or a build cache at the original.
    for entry in workspace._git(root, "ls-files", "--stage", "-z").split(b"\0"):
        if entry.startswith(b"120000 "):
            path = root / os.fsdecode(entry.split(b"\t", 1)[1])
            try:
                if not path.resolve().is_relative_to(root.resolve()):
                    raise ValueError("evaluation link escapes checkout")
            except RuntimeError as exc:
                raise ValueError("invalid evaluation link") from exc


def _check(root, steps, timeout, env):
    if not steps:
        return None, []
    _validate([s["cmd"] for s in steps])
    prefix = ["/usr/bin/env", "-i", *(f"{k}={v}" for k, v in env.items()), "bash", "-o", "pipefail", "-c"]
    prepared = [dict(s, cmd=[*prefix, s["cmd"]], timeout=min(s.get("timeout", timeout), timeout))
                for s in steps]
    report = checks.run_checks(root, {"steps": prepared})
    evidence = [{k: row[k] for k in ("name", "status", "exit_code", "duration_s")} for row in report["steps"]]
    if any(r["status"] == "fail" and r["exit_code"] is not None for r in evidence):
        return False, evidence
    if not report["green"] or any(r["status"] not in ("pass", "skipped") for r in evidence):
        return None, evidence
    return True, evidence


def _evaluate(registry, case, result, candidate, timeout):
    source = _source(registry, Path(case["repo"]))
    base = case["base_sha"]
    sha = _commit(source, candidate if candidate is not None else base)
    if sha != base and workspace._text(source, "merge-base", base, sha) != base:
        raise ValueError("candidate does not descend from base")
    result["candidate_sha"] = sha
    with tempfile.TemporaryDirectory(dir=registry.root) as tmp:
        env = _environment(Path(tmp))
        root = Path(tmp) / "checkout"
        root.mkdir()
        _checkout(root, source, base, env)
        rules = config.resolve_config(root)
        commands = case["acceptance"]
        _validate(commands)
        acceptance_inputs = set(config._script_inputs(root, commands))

        def check_inputs():
            if (config.resolve_config(root)["digest"] != rules["digest"]
                    or set(config._script_inputs(root, commands)) != acceptance_inputs):
                raise ValueError("verification inputs changed")

        if sha != base:
            _checkout(root, source, sha, env)
            check_inputs()
        before = workspace.inspect_workspace(root)
        if before["dirty"]:
            raise ValueError("unclean checkout")
        result["verify_pass"], result["verification"] = _check(
            root, rules["steps"], min(timeout, rules["timeout_s"]), env)
        check_inputs()
        steps = [dict(name=f"acceptance-{i}", cmd=cmd) for i, cmd in enumerate(commands, 1)]
        result["acceptance_pass"], result["acceptance"] = _check(root, steps, timeout, env)
        check_inputs()
        if workspace.inspect_workspace(root) != before:
            raise ValueError("checks changed inputs")


def run(registry, name, label, *, candidate=None, timeout=900):
    if type(timeout) is not int or not 1 <= timeout <= 86400:
        raise ValueError("invalid timeout")
    row = registry.db.execute("SELECT details FROM evals WHERE status='case' AND name=?", (_label(name),)).fetchone()
    if not row:
        raise ValueError("unknown evaluation case")
    case = json.loads(row[0])
    result = dict(id=uuid4().hex, case=name, label=_label(label), base_sha=case["base_sha"],
                  verify_pass=None, acceptance_pass=None, success=None, cost=None, wall_s=None)
    registry.check_storage()
    with registry.transaction() as db:
        db.execute("INSERT INTO evals(id,name,status,details) VALUES(?,?,'running',?)",
                   (result["id"], name, safe_json(result)))
    start = time.monotonic()
    try:
        _evaluate(registry, case, result, candidate, timeout)
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        result["error"] = str(exc)[:256] if isinstance(exc, ValueError) else "checkout or check unavailable"
        status = "error"
    else:
        outcomes = (result["verify_pass"], result["acceptance_pass"])
        if False in outcomes:
            status, result["success"] = "failed", False
        elif None in outcomes:
            status = "incomplete"
        else:
            status, result["success"] = "passed", True
    result.update(status=status, wall_s=round(time.monotonic() - start, 3))
    with registry.transaction() as db:
        db.execute("UPDATE evals SET status=?,score=?,details=? WHERE id=? AND status='running'",
                   (status, result["success"], safe_json(result), result["id"]))
    return redact(result)


def report(registry, label=None):
    rows = [dict(json.loads(r["details"]), status=r["status"]) for r in registry.db.execute(
        """SELECT status,details FROM evals WHERE task_id IS NULL AND status!='case'
           AND (? IS NULL OR json_extract(details,'$.label')=?) ORDER BY rowid""", (label, label))]
    return dict(summarize(rows, label), results=rows)


def summarize(rows, label=None):
    passed = sum(r.get("success") is True for r in rows)
    measured = sum(isinstance(r.get("success"), bool) for r in rows)
    missing = {k: sum(r.get(k) is None for r in rows) for k in
               ("verify_pass", "acceptance_pass", "wall_s", "cost")}
    missing["success"] = len(rows) - measured
    return dict(label=label, runs=len(rows), measured=measured, passed=passed, missing=missing,
                coverage="unknown" if not measured else "complete" if measured == len(rows) else "incomplete",
                success_rate=passed / measured if measured else None)


def compare(registry, left, right):
    reports = [report(registry, _label(label)) for label in (left, right)]
    groups = defaultdict(lambda: ([], []))
    for index, group in enumerate(reports):
        for row in group["results"]:
            groups[row["case"]][index].append(row)
    comparisons = []
    for name, sides in sorted(groups.items()):
        before, after = (summarize(rows) for rows in sides)
        a, b = before["success_rate"], after["success_rate"]
        comparisons.append(dict(case=name, left=a, right=b, delta=None if a is None or b is None else b - a,
                                left_measured=before["measured"], right_measured=after["measured"],
                                left_missing=before["missing"]["success"], right_missing=after["missing"]["success"]))
    return dict(left=reports[0], right=reports[1], comparisons=comparisons)
