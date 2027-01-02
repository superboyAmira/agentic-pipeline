"""Immutable review policy and narrowly bounded, single-hop step 5 reuse."""
import hashlib
import json
import os
from pathlib import Path
import re
import stat

from . import batch, checks, lifecycle as life, review_impact, review_packet, settings, t3, usage, workspace
from .artifacts import _directory, read_task_artifact
from .privacy import REDACTED, redact, safe_json

POLICIES = ("strict", "standard", "extended", "critical", "adaptive")
_ALLOWED = {"standard": ("documentation", "simplification"), "extended": ("documentation",),
            "adaptive": checks.LENSES}
_RISK = re.compile(
    r"financ|payment|money|billing|ledger|invoice|bank|currency|pricing|balance|accounting|payroll|"
    r"auth|permission|access.control|security|privilege|credential|rbac|acl\b|migrat|schema|"
    r"public|contract|\bapi\b|openapi|\.proto\b|graphql|\.d\.ts\b|critical|uncertain|disput|"
    r"платеж|платёж|финанс|авторизац|доступ|миграц|контракт|критич|неопредел", re.I)
_UNSAFE = re.compile(r"test|spec|config|setup|fixture|\.ci|build|conftest|settings|__init__|generated", re.I)


def policy(level, mode):
    return dict(version=1, level=level, mode=mode)


def selected(registry, row):
    requirements = life.requirements(registry, row["task_id"])
    requested = requirements.get("review_policy")
    creation = registry.db.execute("SELECT details FROM events WHERE task_id=? AND kind='new'",
                                   (row["task_id"],)).fetchone()
    saved = json.loads(creation[0]).get("review_policy") if creation else None
    if not saved and requested is None:
        # Packet-enabled tasks must authenticate receipts even without a separate policy.
        if requirements.get("routing_v1", {}).get("review_packet_v1"):
            return policy("strict", row["mode"])
        return None  # Legacy strict, without versioned receipts.
    expected = requested or policy("strict", row["mode"])
    if (saved != expected or expected.get("level") not in POLICIES
            or expected != policy(expected["level"], row["mode"])):
        raise ValueError("inconsistent review policy")
    if expected["level"] == "adaptive" and (
            row["mode"] == "eval" or requirements.get("routing_v1", {}).get("fixed") is not False):
        raise ValueError("adaptive review requires ordinary task routes")
    return expected


def classify(registry, row, index, impacts, tree):
    """An uncertain assessment or critical scope is sticky for the task."""
    spec = selected(registry, row)
    if not spec:
        return
    previous, prior_critical = registry.db.execute("""SELECT count(*),
        max(json_extract(details,'$.risk') IS NOT 'ordinary') FROM events
        WHERE task_id=? AND kind='review_index'""", (row["task_id"],)).fetchone()
    risk = "critical" if prior_critical else "ordinary"
    if spec["level"] in _ALLOWED and tree is not None:
        patch = index["comparison"]
        inputs = [row["details"]["goal"], row["details"]["constraints"], row["details"]["restrictions"],
                  list(index["files"]), patch["patch"]]
        if row["plan_path"]:
            from .dispatch import plan_text
            inputs.append(plan_text(registry, row))
        adaptive = spec["level"] == "adaptive"
        allowed = {"logic", "behavior", "refactor", "docs", "tests" if adaptive else "comment"}
        if (not impacts or set(index["impacts"]) - allowed
                or patch["omitted"] or not index["files"] or REDACTED in safe_json(inputs)
                or redact(index) != index or _RISK.search(json.dumps(inputs, ensure_ascii=False))
                or any(e.get("critical", True) for e in
                       row["details"].get("acceptance", {}).get("obligations", []))):
            risk = "critical"
        # Hash names too. Unchanged unrelated paths never become artifact metadata.
        index["dependencies"] = sorted([settings.layers_digest(path), digest] for path, digest in tree)
        if adaptive and risk == "ordinary":
            try:
                index["adaptive_v1"] = review_impact.snapshot(
                    Path(row["path"]), index, dict(index["dependencies"]), tree, first=not previous)
            except (KeyError, ValueError, OSError, SyntaxError, RecursionError, OverflowError):
                risk = "critical"
    elif spec["level"] == "critical":
        risk = "critical"
    index["review_policy"] = spec
    index["risk"] = risk


def cosmetic_only(db, step):
    if step["name"] not in ("5", "6", "7", "8"):
        return False
    findings = db.execute("""SELECT f.status,json_extract(e.details,'$.suggestion') FROM findings f
        JOIN events e ON e.task_id=f.task_id AND json_extract(e.details,'$.finding_id')=f.id
        WHERE e.kind='finding' AND e.task_id=? AND e.id>(SELECT max(id) FROM events
            WHERE task_id=e.task_id AND kind='review_index' AND json_extract(details,'$.step_id')=?)""",
        (step["task_id"], step["id"])).fetchall()
    return bool(findings) and all(suggestion and status in ("open", "advisory", "rejected")
                                  for status, suggestion in findings)


def request_digest(step_id, role, details):
    fields = [step_id, role, details["launch"], details["before"], details.get("lens"), details.get("plan_id")]
    if "review_packet_v1" in details:
        fields.append(details["review_packet_v1"])
    return settings.layers_digest(fields)


def reviewer(job, details):
    """Fields bound by the immutable terminal event, independent of later metering."""
    result = {k: job[k] for k in ("id", "task_id", "step_id", "role", "request_id", "generation",
                                  "run_id", "t3_task_id", "thread_id", "environment_id", "t3_run_id",
                                  "provider", "model")}
    result.update(target=details["launch"]["target"], observed=details["observed"],
                  inputs=settings.layers_digest(details["before"]), lens=details.get("lens"),
                  plan_id=details.get("plan_id"), summary_digest=settings.layers_digest(details["summary"]))
    if "review_packet_v1" in details:
        result.update(packet=details["review_packet_v1"]["digest"], coverage=details["review_result_v1"])
    return result


def _reserved(db, job, details):
    reservations = db.execute("""SELECT details FROM events WHERE task_id=? AND run_id=? AND generation=?
        AND kind='dispatch_pending' AND json_extract(details,'$.request_id')=?""",
        (job["task_id"], job["run_id"], job["generation"], job["request_id"])).fetchall()
    if len(reservations) != 1:
        return False
    pending = json.loads(reservations[0][0])
    return (pending.get("agent_id") == job["id"] and pending.get("role") == job["role"]
            and pending.get("review_packet_v1") == details.get("review_packet_v1")
            and pending.get("review_request_v1") == request_digest(job["step_id"], job["role"], details))


def adds_context(db, history, details):
    """Count only source lines absent from the entire matching retry sequence."""
    def lines(request):
        for excerpt in review_packet.excerpts(request):
            for line in range(excerpt["first"], excerpt["last"] + 1):
                yield excerpt["path"], line

    covered = set()
    for job, previous in history:
        if not previous.get("review_packet_v1") or not _reserved(db, job, previous):
            return False
        covered.update(lines(previous))
    return any(line not in covered for line in lines(details))


def authenticated(db, row, job, details):
    if (job["task_id"] != row["task_id"] or job["run_id"] != row["run_id"]
            or job["generation"] != row["generation"] or not job["t3_task_id"]
            or job["status"] != "completed" or details.get("scope") != []
            or details.get("result") != "completed" or details.get("problems") != []):
        return False
    events = db.execute("""SELECT details FROM events WHERE task_id=? AND run_id=? AND generation=?
        AND kind='agent_result' AND json_extract(details,'$.request_id')=?
        AND json_extract(details,'$.status')='completed'""",
        (row["task_id"], row["run_id"], row["generation"], job["request_id"])).fetchall()
    try:
        if len(events) != 1 or not _reserved(db, job, details):
            return False
        event = json.loads(events[0][0])
        binding = reviewer(job, details)
        executed = t3.validate_observed(binding["target"], binding["observed"])
        if "review_context_v1" in details["before"]:
            # Older packet journals could mark prose or an unbound JSON reply complete.
            result = details.get("review_result_v1")
            if (not executed or not usage._completed_settlement(job, event.get("settlement_v1"))
                    or not details.get("review_packet_v1")
                    or details.get("review_permission_v1") or details.get("cancel_requested_v1")
                    or not isinstance(result, dict) or result.get("legacy")
                    or result.get("complete") is not True or result.get("missing") != []
                    or not review_packet.assess(details["review_packet_v1"], details["summary"],
                                                reads=result.get("delivery_reads", 0))["complete"]):
                return False
        return (event.get("reviewer_v1") == binding
                and binding["target"]["model"] == job["model"]
                and binding["target"]["providerInstanceId"] == job["provider"])
    except (KeyError, TypeError, ValueError):
        return False


def _unchanged_code(root, path, old, new):
    """Only an ordinary leading Python prose comment may change.

    Check both raw blobs against the saved index+content hashes. Reject mode,
    staging, filters, directives, encodings, tests, package and config changes.
    """
    if (not re.fullmatch(r"(?:[a-zA-Z0-9_]+/)*[a-zA-Z0-9_]+\.py", path)
            or _UNSAFE.search(path) or _RISK.search(path) or not batch.valid_path(root, path)):
        return False
    raw = os.fsencode(path)
    entry = workspace._git(root, "ls-files", "-v", "--stage", "-z", "--", path)
    if not re.fullmatch(rb"H 100644 (?:[a-f0-9]{40}|[a-f0-9]{64}) 0\t" + re.escape(raw) + rb"\0", entry):
        return False
    meta = entry.split(b"\t")[0]
    original = workspace._git(root, "cat-file", "blob", meta.split()[2].decode())
    relative = Path(path)
    try:
        with _directory(root, relative.parts[:-1]) as directory:
            fd = os.open(relative.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(fd)
                mode = stat.S_IMODE(info.st_mode)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or mode & ~0o666:
                    return False
                changed = stream.read()
    except OSError:
        return False

    def digest(data):
        return workspace.writer_digest(meta, workspace.file_content(mode, hashlib.sha256(data).digest()))

    def prose(line):
        return (re.fullmatch(rb"# [A-Za-z][A-Za-z ,.'-]{1,159}", line)
                and not re.search(rb"coding|encoding|noqa|pragma|ignore|fmt|type|lint|copyright|license", line, re.I))

    left, _, body = original.partition(b"\n")
    right, _, other = changed.partition(b"\n")
    return (digest(original) == old and digest(changed) == new and body and body == other
            and prose(left) and prose(right) and left != right)


def _pair(registry, row, step, spec):
    db = registry.db
    rows = db.execute("""SELECT id,generation,run_id,details FROM events
        WHERE task_id=? AND kind='review_index' ORDER BY id DESC""", (row["task_id"],)).fetchall()
    if len(rows) < 2 or any(json.loads(r["details"]).get("risk") != "ordinary" for r in rows):
        raise ValueError("missing ordinary review provenance")
    result = []
    for event in rows[:2]:
        binding = json.loads(event["details"])
        if (binding["step_id"] != step["id"] or event["generation"] != row["generation"]
                or event["run_id"] != row["run_id"] or binding["run_id"] != row["run_id"]):
            raise ValueError("review run changed")
        material = json.loads(read_task_artifact(registry, row["task_id"], binding["artifact_id"], kind="index"))
        if (binding.get("index_digest") != settings.layers_digest(material)
                or material.get("risk") != "ordinary" or material.get("review_policy") != spec
                or not material.get("dependencies") or material["comparison"]["omitted"]):
            raise ValueError("invalid review index provenance")
        result.append((binding, material, event["id"]))
    return result


def _resolved_fixes(db, task_id, start, check_id):
    """Allow only ordinary confirmed fixes proven by the current full check."""
    if db.execute("""SELECT 1 FROM findings WHERE task_id=?
            AND (status IN ('open','confirmed') OR severity IN ('critical','blocker'))""",
                  (task_id,)).fetchone():
        return False
    pending = {}
    for kind, raw in db.execute("""SELECT kind,details FROM events WHERE task_id=? AND id>?
            AND kind IN ('finding','verdict') ORDER BY id""", (task_id, start)):
        event = json.loads(raw)
        key = event["finding_id"]
        if kind == "finding":
            if event["severity"] not in ("info", "minor", "major"):
                return False
            pending[key] = "suggestion" if event["suggestion"] else "open"
        elif key not in pending:
            return False
        elif event["verdict"] == "confirmed":
            pending[key] = "confirmed"
        elif (pending[key] == "confirmed" and event["verdict"] == "fixed"
              and event["verification_id"] == check_id):
            del pending[key]
        elif pending[key] == "suggestion" and event["verdict"] in ("rejected", "advisory"):
            del pending[key]
        else:
            return False
    return not pending


def _record(registry, row, step, current, role, reason, source=usage._AUTO):
    spec = selected(registry, row)
    if (step["name"] != "5" or not spec or role not in _ALLOWED.get(spec["level"], ())
            or not isinstance(reason, str) or not reason.strip() or len(reason) > 512
            or reason != redact(reason) or REDACTED in reason):
        raise ValueError("review policy or rationale does not permit carry")
    (new, after, end), (old, before, start) = _pair(registry, row, step, spec)
    adaptive = spec["level"] == "adaptive"
    if (new != json.loads(step["details"])["index"] or any(new[k] != old[k] for k in
            ("task_id", "run_id", "head", "plan_id", "workspace_id", "layers", "config", "comparison_base"))
            or (not adaptive and after.get("impacts") != ["comment"]) or before["staged"] != after["staged"]
            or any(new[k] != current[k] for k in ("head", "config", "fingerprint"))):
        raise ValueError("changed review context")
    db = registry.db
    if db.execute("""SELECT 1 FROM events WHERE task_id=? AND id>? AND
           (kind IN ('resume','config','plan')
            OR (NOT ? AND kind='finding' AND json_extract(details,'$.suggestion') IS NOT 1)
            OR (NOT ? AND kind='verdict' AND json_extract(details,'$.verdict') NOT IN ('rejected','advisory'))
            OR (kind='decision' AND json_extract(details,'$.scope') IN ('plan','impact','risk')))""",
                  (row["task_id"], start, adaptive, adaptive)).fetchone():
        raise ValueError("review impact requires reassessment")
    a, b = dict(before["dependencies"]), dict(after["dependencies"])
    delta = after["since_previous"]
    scope = sorted(before["files"])
    if (not scope or not delta or a.keys() != b.keys()
            or {key for key in a if a[key] != b[key]} != {settings.layers_digest(p) for p in delta}
            or any(before["fingerprints"][p] != after["fingerprints"].get(p) for p in scope if p not in delta)):
        raise ValueError("changed review scope or dependencies")
    extra = {}
    if adaptive:
        from . import verification
        required = review_impact.required(before, after, a)
        if role in required or "review_context_v1" not in current:
            raise ValueError("adaptive policy requires fresh review")
        if not _resolved_fixes(db, row["task_id"], start, current["review_context_v1"]["check"]["id"]):
            raise ValueError("review impact requires reassessment")
        extra["adaptive_v1"] = dict(delta=delta, fresh_required=required)
    else:
        for path in delta:
            key = settings.layers_digest(path)
            if (path in scope or after["unstaged"].get(path) != "M" or path in after["staged"]
                    or not _unchanged_code(Path(row["path"]), path, a[key], b[key])):
                raise ValueError("unproven comment-only impact")
    jobs = db.execute("""SELECT * FROM agents WHERE step_id=? AND task_id=? AND role=?
        AND status='completed' ORDER BY rowid DESC""", (step["id"], row["task_id"], role)).fetchall()
    material = [pair for pair in current["material"] if pair[0] != new["artifact_id"]]
    expected = dict(current, material=material, fingerprint=old["fingerprint"])
    matches = []
    if source is usage._AUTO:
        source = usage.observations(registry, row["task_id"])
    for job in jobs:
        details = json.loads(job["details"])
        original = details.get("before")
        if "review_context_v1" in expected:
            # Carry matches the original check independently of the new verification.
            check = original["review_context_v1"]["check"]
            expected = dict(expected, review_context_v1=dict(expected["review_context_v1"], check=check))
        if (original == expected and authenticated(db, row, job, details)
                and not usage.current_mismatch(registry, job, details.get("metrics", {}), source=source)
                and db.execute("""SELECT 1 FROM events WHERE task_id=? AND id>? AND id<?
                    AND kind='agent_result' AND json_extract(details,'$.reviewer_v1.id')=?""",
                    (row["task_id"], start, end, job["id"])).fetchone()):
            if "review_context_v1" in original:
                if adaptive:
                    if details["review_packet_v1"]["gaps"]:
                        raise ValueError("incomplete original review scope")
                    verification.require_original_check(registry, old, check)
                for excerpt in review_packet.excerpts(details):
                    key = settings.layers_digest(excerpt["path"])
                    if not a.get(key) or a[key] != b.get(key):
                        raise ValueError("changed or unproven review excerpt source")
            matches.append(reviewer(job, details))
    if len(matches) != 1:
        raise ValueError("missing unique original reviewer evidence")
    return dict(task_id=row["task_id"], step=step["name"], step_id=step["id"], mode=row["mode"],
                policy=spec, generation=row["generation"], run_id=row["run_id"], role=role,
                reviewer=matches[0], old_proof=old, new_proof=new, scope=scope,
                scope_digest=settings.layers_digest(before["fingerprints"]),
                stable_dependencies=settings.layers_digest(sorted((k, v) for k, v in a.items() if b[k] == v)),
                dependencies=settings.layers_digest(before["dependencies"]),
                new_dependencies=settings.layers_digest(after["dependencies"]),
                inputs=settings.layers_digest(current), reason=reason, **extra)


def _carry_events(registry, row, step, role):
    index = json.loads(step["details"]).get("index", {})
    return registry.db.execute("""SELECT details FROM events WHERE task_id=? AND run_id=? AND generation=?
        AND kind='review_carried' AND json_extract(details,'$.role')=?
        AND json_extract(details,'$.new_proof.artifact_id')=?""",
        (row["task_id"], row["run_id"], row["generation"], role, index.get("artifact_id"))).fetchall()


def carried(registry, row, step, current, role, source, *, eligible=None):
    rows = _carry_events(registry, row, step, role)
    try:
        if not rows and eligible is not None:
            _record(registry, row, step, current, role, "Preview", source)
            eligible.append(role)
        if len(rows) != 1:
            return False
        saved = json.loads(rows[0][0])
        return saved == _record(registry, row, step, current, role, saved["reason"], source)
    except (OSError, ValueError, KeyError, TypeError):
        return False


def carry(registry, task_id, owner, generation, *, role, reason):
    from . import dispatch, verification
    row = life.state(registry.db, task_id)
    proof = verification.snapshot(registry, task_id)
    source = usage.observations(registry, task_id)
    event = {}
    with life.guard(registry, task_id, owner, generation, kind="review_carried", details=event,
                    expected_fingerprint=proof["fingerprint"]) as (db, _):
        verification.unchanged(db, row)
        step = dispatch.active(db, task_id)
        verification.require_index(registry, step, proof)
        dispatch.require_idle(db, task_id)
        verification.require_green(registry, proof)
        current = dispatch.review_inputs(registry, row, proof)
        try:
            event.update(_record(registry, row, step, current, role, reason, source))
        except (KeyError, TypeError) as exc:
            raise ValueError("invalid review provenance") from exc
        if _carry_events(registry, row, step, role):
            raise ValueError("duplicate review carry")
        return event
