"""Offline evaluation of a fixed base or a committed descendant.

Only trusted repository checks and explicit acceptance checks are run. A disposable
clone and clean environment isolate normal build tools, not hostile executables.
Passing checks never creates a workflow completion or grants a task approval.
"""
from collections import Counter, defaultdict
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
from uuid import uuid4

from . import checks, config, mutations, policy, workspace
from .legacy import read_text
from .privacy import redact, safe_json, sensitive_name


def mutate(suite):
    """Mutation runs have no registry, repository, command or candidate arguments."""
    return mutations.run(suite)


def mutation_report(catalogue, observations):
    """Score each defect once. A missing or ineffective injection cannot earn credit."""
    names = list(catalogue)
    if not names or len(names) != len(set(names)):
        raise ValueError("expected distinct mutation names")
    results = {}
    for row in observations:
        name = row["name"]
        if name not in names or name in results or type(row["effective"]) is not bool:
            raise ValueError("invalid mutation evidence")
        scores = {key: row.get(key) for key in ("feature", "independent")}
        if any(value is not None and type(value) is not bool for value in scores.values()):
            raise ValueError("invalid detector result")
        if not row["effective"] and any(value is not None for value in scores.values()):
            raise ValueError("ineffective mutation cannot be scored")
        results[name] = row
    effective = [name for name in names if results.get(name, {}).get("effective")]

    def detector(key):
        return dict(detected=[n for n in effective if results[n].get(key) is True],
                    missed=[n for n in effective if results[n].get(key) is False],
                    unknown=[n for n in names if results.get(n, {}).get(key) is None])

    feature, independent = detector("feature"), detector("independent")
    union = [n for n in names if n in feature["detected"] or n in independent["detected"]]
    return dict(expected=len(names), effective=effective, feature=feature, independent=independent,
                independent_only=[n for n in independent["detected"] if n in feature["missed"]],
                union=union, complete=not feature["unknown"] and not independent["unknown"])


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


@contextmanager
def _temporary(registry):
    registry.check_storage()
    path = Path(tempfile.mkdtemp(dir=registry.root))
    identity = path.lstat()
    try:
        yield path
    finally:
        registry.check_storage()
        if not os.path.samestat(identity, path.lstat()):
            raise ValueError("temporary checkout replaced, inspect offline")
        shutil.rmtree(path)


def _evaluate(registry, case, result, candidate, timeout):
    source = _source(registry, Path(case["repo"]))
    base = case["base_sha"]
    sha = _commit(source, candidate if candidate is not None else base)
    if sha != base and workspace._text(source, "merge-base", base, sha) != base:
        raise ValueError("candidate does not descend from base")
    result["candidate_sha"] = sha
    with _temporary(registry) as tmp:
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


def _timeout(timeout):
    if type(timeout) is not int or not 1 <= timeout <= 86400:
        raise ValueError("invalid timeout")


def _case(db, name):
    rows = db.execute("SELECT details FROM evals WHERE status='case' AND name=?", (_label(name),)).fetchall()
    if len(rows) != 1:
        raise ValueError("unknown or ambiguous evaluation case")
    return json.loads(rows[0][0])


def _attempt(case, label, **fields):
    return dict(id=uuid4().hex, case=case["case"], label=_label(label), base_sha=case["base_sha"],
                verify_pass=None, acceptance_pass=None, success=None, cost=None, wall_s=None,
                pid=os.getpid(), **fields)


def _insert(db, result, status):
    db.execute("INSERT INTO evals(id,name,status,details) VALUES(?,?,?,?)",
               (result["id"], result.get("case", result["label"]), status, safe_json(result)))


def _transition(db, item, previous, status):
    changed = db.execute("""UPDATE evals SET status=?,score=?,details=?
                            WHERE id=? AND status=? AND task_id IS NULL""",
                         (status, item.get("success"), safe_json(item), item["id"], previous))
    if changed.rowcount != 1:
        raise ValueError("evaluation already settled or recovered")


def _execute(registry, case, result, candidate, timeout):
    start = time.monotonic()
    try:
        _evaluate(registry, case, result, candidate, timeout)
    except (ValueError, OSError, subprocess.SubprocessError):
        status = "error"
        result["error"] = "checkout, inputs or checks unavailable"
    else:
        outcomes = (result["verify_pass"], result["acceptance_pass"])
        if any(v is False for v in outcomes):
            status, result["success"] = "failed", False
        elif all(v is True for v in outcomes):
            status, result["success"] = "passed", True
        else:
            status = "incomplete"
    result.update(status=status, wall_s=round(time.monotonic() - start, 3))
    with registry.transaction() as db:
        if result.get("suite_id"):
            # Publish scores only with the complete manifest. A crash cannot
            # expose a successful subset, including through an older reader.
            _transition(db, dict(result, success=None), "running", "provisional")
        else:
            _transition(db, result, "running", status)
    return redact(result)


def _available(db, names):
    if db.execute("""WITH requested AS (SELECT value FROM json_each(?))
                     SELECT 1 FROM evals WHERE task_id IS NULL AND (
                         (status IN ('running','queued') AND name IN requested)
                         OR (status='suite_running' AND EXISTS (
                             SELECT 1 FROM json_each(details,'$.cases') WHERE value IN requested)))""",
                  (safe_json(names),)).fetchone():
        raise ValueError("unresolved evaluation, inspect before retrying")


def run(registry, name, label, *, candidate=None, timeout=900):
    _timeout(timeout)
    registry.check_storage()
    with registry.transaction() as db:
        case = _case(db, name)
        _available(db, [name])
        if db.execute("""SELECT 1 FROM evals WHERE task_id IS NULL AND status GLOB 'suite_*'
                         AND json_extract(details,'$.label')=?""", (_label(label),)).fetchone():
            raise ValueError("suite labels are reserved")
        result = _attempt(case, label)
        _insert(db, result, "running")
    try:
        return _execute(registry, case, result, candidate, timeout)
    except BaseException:
        with registry.transaction() as db:
            _interrupt(db, result["id"], "exception")
        raise


def suite(registry, label, *, names=(), repetitions=1, order="listed", candidate=None, timeout=900):
    """Pin case order, candidate commits and attempt IDs before running any checks."""
    _timeout(timeout)
    label = _label(label)
    if (type(repetitions) is not int or not 1 <= repetitions <= 100
            or order not in ("listed", "reverse") or not isinstance(names, (list, tuple))):
        raise ValueError("invalid suite parameters")
    names = [_label(n) for n in names] or [r["case"] for r in cases(registry)]
    if not names or len(names) * repetitions > 1000 or len(set(names)) != len(names):
        raise ValueError("empty, duplicate or oversized suite")
    if order == "reverse":
        names.reverse()
    registry.check_storage()
    inputs = {name: _case(registry.db, name) for name in names}
    pins = {}
    for name, case in inputs.items():
        sha = case["base_sha"]
        if candidate is not None:
            sha = _commit(_source(registry, Path(case["repo"])), candidate)
        pins[name] = dict(candidate_sha=sha, base_sha=case["base_sha"],
                          digest=hashlib.sha256(safe_json(case).encode()).hexdigest())
    manifest = dict(id=uuid4().hex, label=label, suite_v1=True, cases=names, pins=pins, timeout=timeout,
                    order=order, repetitions=repetitions, pid=os.getpid(), success=None)
    attempts = [_attempt(inputs[name], label, suite_id=manifest["id"], repetition=i,
                         candidate_sha=pins[name]["candidate_sha"])
                for i in range(1, repetitions + 1) for name in names]
    manifest["attempts"] = [a["id"] for a in attempts]
    with registry.transaction() as db:
        _available(db, names)
        if db.execute("""SELECT 1 FROM evals WHERE task_id IS NULL AND
                         json_extract(details,'$.label')=?""", (label,)).fetchone():
            raise ValueError("use a new suite label")
        if any(_case(db, n) != inputs[n] for n in names):
            raise ValueError("evaluation case changed")
        _insert(db, manifest, "suite_running")
        for attempt in attempts:
            _insert(db, attempt, "queued")
    try:
        for result in attempts:
            with registry.transaction() as db:
                _transition(db, result, "queued", "running")
            _execute(registry, inputs[result["case"]], result, result["candidate_sha"], timeout)
        manifest["failures"] = dict(Counter(r["status"] for r in attempts if r["success"] is not True))
        status = ("incomplete" if any(r["success"] is None for r in attempts) else
                  "failed" if manifest["failures"] else "passed")
        manifest.update(status=status, success=None if status == "incomplete" else status == "passed")
        with registry.transaction() as db:
            for result in attempts:
                if status == "incomplete":
                    result["success"] = None
                _transition(db, result, "provisional", result["status"])
            _transition(db, manifest, "suite_running", "suite_" + status)
        return dict(manifest, results=redact(attempts))
    except BaseException:
        with registry.transaction() as db:
            _interrupt(db, manifest["id"], "exception")
        raise


def unresolved(registry):
    return [dict(row) for row in registry.db.execute("""SELECT id,name,status,
        json_extract(details,'$.label') label,json_extract(details,'$.pid') pid,
        json_extract(details,'$.suite_id') suite_id FROM evals WHERE task_id IS NULL
        AND status IN ('suite_running','running','queued','provisional') ORDER BY rowid""")]


def _interrupt(db, key, reason):
    row = db.execute("""SELECT status,details FROM evals WHERE id=? AND task_id IS NULL
                        AND status IN ('running','suite_running')""", (key,)).fetchone()
    if not row:
        raise ValueError("unknown or settled evaluation")
    item = json.loads(row[1])
    if item.get("suite_id"):
        raise ValueError("recover the owning suite")
    suite_run = row[0] == "suite_running"
    if suite_run:
        pending = db.execute("""SELECT id,status,details FROM evals WHERE task_id IS NULL
                           AND status IN ('running','queued','provisional') AND json_extract(details,'$.suite_id')=?""",
                             (key,)).fetchall()
        for identity, status, raw in pending:
            child = dict(json.loads(raw), id=identity, success=None, status="incomplete", interruption=reason)
            _transition(db, child, status, "incomplete")
    item.update(id=key, success=None, status="incomplete", interruption=reason)
    _transition(db, item, row[0], "suite_incomplete" if suite_run else "incomplete")
    return dict(id=key, status="incomplete")


def recover(registry, run_id, stopped):
    """Require affirmative operator evidence covering the runner and all descendants."""
    if (not isinstance(stopped, dict) or set(stopped) != {"id", "status", "source", "childrenStopped"}
            or stopped["id"] != run_id or stopped["status"] != "stopped"
            or stopped["childrenStopped"] is not True):
        raise ValueError("stopped execution evidence required")
    source = _label(stopped["source"])
    with registry.transaction() as db:
        row = db.execute("""SELECT json_extract(details,'$.pid') FROM evals
                            WHERE task_id IS NULL AND id=?""", (run_id,)).fetchone()
        if row and row[0] is not None:
            if type(row[0]) is not int or row[0] <= 0:
                raise ValueError("invalid evaluation process")
            try:
                os.kill(row[0], 0)
            except ProcessLookupError:
                pass
            else:
                raise ValueError("evaluation process may still be running")
        return _interrupt(db, run_id, dict(source=source, childrenStopped=True))


def report(registry, label=None):
    results, manifests = [], {}
    for key, status, raw in registry.db.execute(
            """SELECT id,status,details FROM evals WHERE task_id IS NULL AND status!='case'
               AND (? IS NULL OR json_extract(details,'$.label')=?) ORDER BY rowid""", (label, label)):
        row = dict(json.loads(raw), id=key, status=status)
        if status.startswith("suite_"):
            manifests[key] = row
        else:
            results.append(row)
    groups = defaultdict(list)
    for row in results:
        if row["status"] not in ("passed", "failed") or row.get("success") is not (row["status"] == "passed"):
            row["success"] = None
        if row.get("suite_id"):
            groups[row["suite_id"]].append(row)
    for key in groups.keys() | manifests.keys():
        rows, manifest = groups[key], manifests.get(key, {})
        complete = (manifest.get("status") in ("suite_passed", "suite_failed") and rows
                    and manifest.get("attempts") == [r["id"] for r in rows]
                    and all(r["success"] is not None and r.get("label") == manifest.get("label") for r in rows))
        if not complete:
            manifest["success"] = None
            manifest["coverage"] = "incomplete"
            for row in rows:
                row["success"] = None
    summary = summarize(results, label)
    if manifests:
        summary["suites"] = list(manifests.values())
    return dict(summary, results=results)
