"""Parent-only evidence. A check starts invalidating prior evidence before it runs."""
import json
from pathlib import Path
import time
from uuid import uuid4

from . import acceptance, boundary, checks, dispatch, execution, lifecycle as life, reviews, routing, settings, usage, workspace
from .artifacts import read_artifact, read_task_artifact, write_artifact
from .config import check_pins
from .privacy import redact, safe_json


def unchanged(db, row):
    if life.state(db, row["task_id"]) != row:
        raise ValueError("concurrent transition, refresh evidence")


def _capture(registry, task_id, inspect):
    row = life.state(registry.db, task_id)
    current = inspect(row)
    settings.check_pins(registry, row)
    layers = settings.load_layers(registry.db, row)
    config = settings.resolve_layers(row, layers)
    settings.check_inventory(registry.db, task_id, config)
    plan = dispatch.plan_id(registry, row) if row["plan_path"] else None
    if plan:
        read_artifact(registry, plan)
    unchanged(registry.db, row)
    proof = dict(task_id=task_id, run_id=row["run_id"], fingerprint=current["fingerprint"],
                 head=current["head"], config=config["digest"], plan_id=plan,
                 workspace_id=row["workspace_id"], layers=settings.layers_digest(layers))
    return proof, config, current, proof["layers"]


def snapshot(registry, task_id, tree=None):
    return _capture(registry, task_id, lambda row: life.bound_proof(row, tree=tree))[0]


def _current_layers(db, row):
    return settings.layers_digest(settings.load_layers(db, row))


def no_check(db, run_id):
    if db.execute("""SELECT 1 FROM verifications WHERE status='running'
                     AND task_id=(SELECT task_id FROM runs WHERE id=?)""", (run_id,)).fetchone():
        raise ValueError("parent verification running, reconcile any interruption")


def invalidate(db, task_id):
    db.execute("""UPDATE verifications SET status='stale' WHERE task_id=? AND status='pass'""", (task_id,))


def _evidence(registry, task_id, artifact_id, kind):
    return read_task_artifact(registry, task_id, artifact_id, kind=kind, label=kind)


def review_result(registry, task_id, check, before):
    """Authenticate the latest review check observations against their terminal event."""
    stored = registry.db.execute("""SELECT * FROM verifications WHERE task_id=?
        ORDER BY rowid DESC LIMIT 1""", (task_id,)).fetchone()
    if (not stored or stored["id"] != check["id"] or stored["artifact_id"] != check["artifact"]):
        raise ValueError("stale review verification evidence")
    if stored["status"] in ("running", "interrupted", "stale"):
        return None
    return _review_observation(registry, task_id, check, before, stored)


def _review_observation(registry, task_id, check, before, stored, *, original_pass=False):
    # A writer invalidates live credit without changing the original terminal event.
    status = "pass" if original_pass else stored["status"]
    details = json.loads(stored["details"])
    saved = registry.db.execute("""SELECT details FROM events WHERE task_id=? AND run_id=?
        AND kind='check_finished' AND json_extract(details,'$.verification_id')=?""",
        (task_id, stored["run_id"], stored["id"])).fetchmany(2)
    result = json.loads(_evidence(registry, task_id, check["artifact"], "check"))
    if (len(saved) != 1 or json.loads(saved[0][0]) != details or details.get("status") != status
            or not isinstance(result, dict) or result.get("verification_id") != check["id"]
            or result.get("status") != status
            or settings.layers_digest(result) != details.get("result_digest")
            or check["digest"] != details.get("result_digest")):
        raise ValueError("mismatched review verification evidence")
    after = details.get("after") or {}
    if any(after.get(key) != before[key] for key in ("head", "fingerprint", "config")):
        return None
    return result


def require_original_check(registry, index, check):
    """A later verification supersedes this pass but must never replace its evidence."""
    task_id = index["task_id"]
    stored = registry.db.execute("SELECT * FROM verifications WHERE task_id=? AND id=?",
                                 (task_id, check["id"])).fetchone()
    if (not stored or stored["name"] != "full" or stored["status"] not in ("pass", "stale")
            or stored["exit_code"] != 0
            or stored["artifact_id"] != check["artifact"]
            or any(stored[k] != index[k] for k in ("run_id", "head", "fingerprint"))):
        raise ValueError("missing original review verification")
    result = _review_observation(registry, task_id, check, index, stored, original_pass=True)
    details = json.loads(stored["details"])
    after = details["after"]
    if (not result or details["name"] != "full" or result.get("green") is not True
            or any(after[k] != index[k] for k in ("task_id", "run_id", "workspace_id", "plan_id", "layers"))):
        raise ValueError("invalid original review verification")


def require_green(registry, proof, *, gate=False, position=None):
    key, report = _green_evidence(registry, proof, gate=gate)
    if gate:
        acceptance.require(report, position)
    return key


def _green_evidence(registry, proof, *, gate):
    latest = registry.db.execute("SELECT * FROM verifications WHERE task_id=? ORDER BY rowid DESC LIMIT 1",
                                 (proof["task_id"],)).fetchone()
    details = json.loads(latest["details"]) if latest else {}
    row = life.state(registry.db, proof["task_id"])
    # Read-only dispatch supplies the workspace subset from its own concurrent input snapshot.
    context = dict(workspace_id=row["workspace_id"], layers=_current_layers(registry.db, row),
                   plan_id=dispatch.plan_id(registry, row) if row["plan_path"] else None)
    if any(proof.get(key, value) != value for key, value in context.items()):
        raise ValueError("fresh full parent verification required")
    proof = {**proof, **context}
    if (not latest or latest["status"] != "pass" or latest["name"] != "full"
            or latest["exit_code"] != 0 or not latest["artifact_id"]
            or any(latest[k] != proof[k] for k in ("head", "fingerprint", "run_id"))
            or details.get("layers") != proof["layers"]
            or details.get("config") != proof["config"] or details.get("after") != proof):
        raise ValueError("fresh full parent verification required")
    # A guard rehashes the checkout. Ignored CI files and external artifacts
    # can still change independently between the snapshot and this gate.
    if context["plan_id"]:
        read_artifact(registry, context["plan_id"])
    config = settings.checked_config(registry, row)
    if config["digest"] != proof["config"]:
        raise ValueError("fresh full parent verification required")
    result = json.loads(_evidence(registry, proof["task_id"], latest["artifact_id"], "check"))
    if (not isinstance(result, dict) or result.get("verification_id") != latest["id"]
            or result.get("status") != "pass" or result.get("green") is not True):
        raise ValueError("mismatched verification artifact")
    saved = registry.db.execute("""SELECT details FROM events WHERE task_id=? AND run_id=?
        AND kind='check_finished' AND json_extract(details,'$.verification_id')=?""",
        (row["task_id"], row["run_id"], latest["id"])).fetchone()
    if (not saved or json.loads(saved[0]) != details or details.get("status") != "pass"
            or details.get("result_digest") != settings.layers_digest(result)):
        raise ValueError("mismatched verification evidence")
    report = None
    if not gate and any("boundary" in step for step in config["steps"]) and _verdict(result, "full", config) != "pass":
        raise ValueError("incomplete or stale boundary evidence")
    if gate:
        report = acceptance.report(row["details"].get("acceptance", {}), config, result, current=True)
        if report != result.get("acceptance") or _verdict(result, "full", config) != "pass":
            raise ValueError("incomplete or stale acceptance evidence")
    return latest["id"], report


def require_repair(registry, row, position):
    """Only global criteria or those for this member justify repair on green."""
    task_id = row["task_id"]
    last = registry.db.execute("""SELECT name,status,fingerprint FROM verifications
        WHERE task_id=? ORDER BY rowid DESC LIMIT 1""", (task_id,)).fetchone()
    if last and last["name"] == "full":
        if last["status"] == "fail" and last["fingerprint"] == life.bound_proof(row)["fingerprint"]:
            return
        if last["status"] == "pass":
            _, report = _green_evidence(registry, snapshot(registry, task_id), gate=True)
            try:
                acceptance.require(report, position)
            except ValueError:
                return
    raise ValueError("isolated repair requires a failed full gate or unmet critical criterion on this tree")


def _require_active(db, row, key):
    current = db.execute("""SELECT id,run_id,status FROM verifications WHERE task_id=?
                            ORDER BY rowid DESC LIMIT 1""", (row["task_id"],)).fetchone()
    if not current or tuple(current) != (key, row["run_id"], "running"):
        raise ValueError("superseded parent verification or unknown active check")


def interrupt(registry, task_id, owner, generation, *, verification_id, reason):
    """Explicit acknowledgement after confirming the old check process has stopped."""
    event = {"verification_id": verification_id, "reason": life._text(reason)}
    row = life.state(registry.db, task_id)
    life._check_owner(row, owner, generation)
    with life._live(registry, row) as db:
        _require_active(db, row, verification_id)
        db.execute("UPDATE verifications SET status='interrupted' WHERE id=?", (verification_id,))
        life._record(registry, db, row, "check_interrupted", event)
        return event


def _verdict(result, name, config):
    if result["status"] != "pass":
        return "fail"
    if name != "full" or result["partial"]:
        return "partial"
    expected = config["steps"]
    if (not result["green"] or result["failed"] or result["not_run"]
            or len(result["steps"]) != len(expected)):
        return "fail"
    for spec, actual in zip(expected, result["steps"]):
        if spec["name"] != actual["name"]:
            return "fail"
        if spec.get("optional") and actual["status"] == "skipped":
            continue
        if "boundary" in spec and actual.get("boundary") != dict(suite=boundary.SUITE, mismatches=[]):
            return "fail"
        inventory = actual.get("inventory")
        runners = list(checks._runners(spec["cmd"]))
        if bool(runners) != (inventory is not None):
            return "fail"
        if runners and (not checks.consistent(inventory, runners[0]) or inventory["failed"]):
            return "fail"
        if acceptance.check_error(spec, actual, config):
            return "fail"
        if actual["status"] != "pass" or actual["exit_code"] != 0:
            return "fail"
    return "pass"


def verify(registry, task_id, owner, generation, *, only=None, local=False, save_regressions=False):
    row = life.state(registry.db, task_id)
    grouped = row["details"]["proposal"].get("execution_v1")
    tree = [] if grouped else None
    before, config, _, layers = _capture(registry, task_id, lambda r: life.bound_proof(r, tree=tree))
    key = uuid4().hex
    name = "local" if local else "partial" if only is not None else "full"
    if save_regressions and (name != "full" or not any("boundary" in s for s in config["steps"])):
        raise ValueError("saving regressions requires full verification with a boundary step")
    event = dict(verification_id=key, name=name, config=before["config"], layers=layers)
    pins = check_pins(config)
    if pins:
        event["inventory_pins"] = pins
    with life.guard(registry, task_id, owner, generation, kind="check_started", details=event,
                    expected_fingerprint=before["fingerprint"]) as (db, run):
        unchanged(db, row)
        if layers != _current_layers(db, row):
            raise ValueError("verification settings changed before check")
        dispatch.require_idle(db, task_id)
        if grouped:
            dispatch._check_settled_batch(db, task_id, Path(row["path"]), tree)
        no_check(db, run)
        if pins:
            life.protect_acceptance(db, row)
        db.execute("""INSERT INTO verifications(id,task_id,run_id,name,status,fingerprint,head,details)
                      VALUES(?,?,?,?,'running',?,?,?)""",
                   (key, task_id, run, name, before["fingerprint"], before["head"], safe_json(event)))

    # No transaction is open while external commands execute. A hard stop leaves
    # the latest row running, so neither old green nor a late answer can win.
    try:
        result = checks.run_checks(Path(row["path"]), config, only=only, local=local)
        status = _verdict(result, name, config)
        after_row = life.state(registry.db, task_id)
        try:
            after, _, current, after_layers = _capture(registry, task_id, life.inspect_bound)
        except (OSError, ValueError):
            after = current = after_layers = None
    except (Exception, KeyboardInterrupt):
        interrupt(registry, task_id, owner, generation, verification_id=key, reason="check aborted")
        raise
    # Lost checkouts can only produce stale evidence. Capture exactly the
    # inspected checkout from a matching pass, never a replacement at its path.
    life._check_owner(after_row, owner, generation)
    with life._live(registry, after_row) as db:
        _require_active(db, after_row, key)
        dispatch.require_idle(db, task_id)
        if before != after or layers != after_layers or layers != _current_layers(db, after_row):
            status = "stale"
        elif save_regressions and status == "fail":
            for actual in result["steps"]:
                evidence = actual.get("boundary")
                if evidence and evidence["mismatches"] and actual.get("protected_digest"):
                    # Replay the entire ordered batch, including the history between repeated inputs.
                    artifact = write_artifact(registry, task_id, f"regression-{key}.json",
                                              boundary.cases(), kind="regression", db=db)
                    evidence["regression"] = artifact["id"]
                    break
        result["acceptance"] = acceptance.report(row["details"].get("acceptance", {}), config, result,
                                                  current=status != "stale")
        event.update(status=status, after=after)
        result.update(status=status, green=status == "pass", verification_id=key)
        event["result_digest"] = settings.layers_digest(redact(result))
        artifact = write_artifact(registry, task_id, f"check-{key}.json", result, kind="check", db=db)
        db.execute("""UPDATE verifications SET status=?,artifact_id=?,exit_code=?,details=? WHERE id=?""",
                   (status, artifact["id"], {"pass": 0, "fail": 1}.get(status), safe_json(event), key))
        life._record(registry, db, after_row, "check_finished", event, current if status == "pass" else None)
        return redact(result)


def _accept_position(registry, row, step, item_id):
    if row["mode"] == "quick":
        return 1
    db, task_id = registry.db, row["task_id"]
    requirements = life.requirements(registry, task_id)
    # Before execution policies, a fixer could be the original planned writer.
    # Grandfather only a journaled completion, never another reservation.
    if (requirements["verified"] and "execution" not in requirements
            and not row["details"]["proposal"].get("execution_v1")):
        job = db.execute("""SELECT a.*, i.position FROM work_items i JOIN agents a
            ON a.work_item_id=i.id AND a.step_id=i.step_id AND a.task_id=i.task_id AND a.attempt=i.attempt
            WHERE i.task_id=? AND i.step_id=? AND i.id=? AND i.status='completed' AND i.accepted_at IS NULL
            AND a.role='fixer' AND a.status='completed'""", (task_id, step["id"], item_id)).fetchone()
        if job:
            details = json.loads(job["details"])
            start, intent = routing._event(db, task_id, "dispatch_pending", job["request_id"])
            end, result = routing._event(db, task_id, "agent_result", job["request_id"])
            if (start >= end or intent.get("role") != "fixer" or intent.get("item_id") != item_id
                    or intent.get("agent_id") != job["id"] or result.get("agent_id") != job["id"]
                    or result.get("status") != "completed" or details.get("result") != "completed"
                    or details.get("problems") != [] or "disposition" in details):
                raise ValueError("missing historical fixer completion")
            if requirements.get("routing_v1"):
                routing.validate_job(db, job, details, requirements["routing_v1"])
            return job["position"]
    return dispatch.require_implementation(db, step["id"], item_id)


def accept(registry, task_id, owner, generation, *, item_id, reason):
    group = execution.for_item(registry.db, task_id, item_id)
    if group:
        return accept_group(registry, task_id, owner, generation, group_id=group["group_id"],
                            reason=reason, item_id=item_id)
    row = life.state(registry.db, task_id)
    tree = []
    proof = snapshot(registry, task_id, tree)
    candidates = dispatch.ready(registry, task_id, tree)
    event = dict(item_id=item_id, reason=life._text(reason))
    with life.guard(registry, task_id, owner, generation, kind="accepted", details=event,
                    capture=True, expected_fingerprint=proof["fingerprint"]) as (db, _):
        unchanged(db, row)
        dispatch.require_idle(db, task_id)
        step = dispatch.active(db, task_id)
        if step["name"] != "4" or not any(i["item_id"] == item_id for i in candidates):
            raise ValueError("item not available for acceptance")
        usage.require_routes(registry, task_id, item_id=item_id)
        from . import workflow
        workflow.require_findings(db, task_id, proof)
        position = _accept_position(registry, row, step, item_id)
        event["verification_id"] = require_green(registry, proof, gate=True, position=position)
        _accept_item(db, task_id, step, item_id, event, time.time())
        return event


def _accept_item(db, task_id, step, item_id, event, accepted_at):
    changed = db.execute("""UPDATE work_items SET status='accepted',accepted_at=?,details=?
            WHERE task_id=? AND step_id=? AND id=? AND status='completed' AND accepted_at IS NULL
            AND EXISTS (SELECT 1 FROM agents WHERE work_item_id=? AND step_id=? AND status='completed')""",
            (accepted_at, safe_json(event), task_id, step["id"], item_id, item_id, step["id"]))
    if not changed.rowcount:
        raise ValueError("expected completed unaccepted item")


def accept_group(registry, task_id, owner, generation, *, group_id, reason, item_id=None):
    """Accept one verified group, optionally collecting legacy per-item decisions first."""
    from . import workflow

    db = registry.db
    row = life.state(db, task_id)
    group = execution.group(db, task_id, group_id)
    members = group["members"]
    ids = [m["item_id"] for m in members]
    if item_id is not None and item_id not in ids:
        raise ValueError("item outside execution group")
    tree = []
    proof = snapshot(registry, task_id, tree)
    latest = db.execute("SELECT id FROM verifications WHERE task_id=? ORDER BY rowid DESC LIMIT 1",
                        (task_id,)).fetchone()
    if not latest:
        raise ValueError("fresh full parent verification required")
    decisions = {v[0] for v in db.execute("""SELECT json_extract(details,'$.item_id') FROM events
        WHERE task_id=? AND kind='group_decision_v1' AND json_extract(details,'$.group_id')=?
        AND json_extract(details,'$.verification_id')=?""", (task_id, group_id, latest[0]))}
    complete = item_id is None or set(ids) <= decisions | {item_id}
    event = dict(group_id=group_id, item_ids=ids, reason=life._text(reason), verification_id=latest[0],
                 collective=group["collective"], fingerprint=proof["fingerprint"], accepted=complete)
    if item_id is not None and not complete:
        event["item_id"] = item_id
    if group["collective"]:
        event["attribution"] = group["attribution"]
    kind = "accepted" if complete else "group_decision_v1"
    with life.guard(registry, task_id, owner, generation, kind=kind, details=event,
                    capture=True, expected_fingerprint=proof["fingerprint"]) as (db, _):
        unchanged(db, row)
        dispatch.require_idle(db, task_id)
        step = dispatch.active(db, task_id)
        requirements = life.requirements(registry, task_id)
        if (step["name"] != "4" or step["id"] != group["step_id"] or group["plan_id"] != proof["plan_id"]
                or group["policy"] != requirements.get("execution")):
            raise ValueError("stale execution group")
        workflow._approved_plan(registry, row)
        execution.protect(members, settings.protected_paths(registry, row))
        if group["mode"] == "isolated":
            from .integration import result
            result(db, task_id, group_id)
            if proof["config"] != group["worktree"]["config"]:
                raise ValueError("isolated verification configuration changed")
        ready = {i["item_id"] for i in dispatch.ready(registry, task_id, tree) if i["status"] == "completed"}
        for member in members:
            job = db.execute("SELECT * FROM agents WHERE task_id=? AND id=?",
                             (task_id, member["agent_id"])).fetchone()
            if (member["item_id"] not in ready or not job or job["status"] != "completed"
                    or job["work_item_id"] != member["item_id"] or job["request_id"] != member["request_id"]):
                raise ValueError("expected completed unaccepted group")
            details = json.loads(job["details"])
            if details.get("execution_group_v1") != group_id or details.get("problems") or "disposition" in details:
                raise ValueError("unresolved group evidence")
            routing.validate_job(db, job, details, requirements["routing_v1"])
            dispatch.group_completion(db, job, details)
            # Every completed repair contributes to the replayed tree, even
            # when a later repair supersedes it. Discarded attempts earn no credit.
            repairs = db.execute("""SELECT * FROM agents WHERE task_id=? AND work_item_id=?
                AND id!=? AND status='completed'""", (task_id, member["item_id"], member["agent_id"]))
            for repair in repairs:
                evidence = json.loads(repair["details"])
                if repair["role"] != "fixer" or evidence.get("fix_group") != group_id:
                    raise ValueError("changed repair group binding")
                routing.validate_job(db, repair, evidence, requirements["routing_v1"])
                dispatch.group_completion(db, repair, evidence)
        usage.require_routes(registry, task_id)
        workflow.require_findings(db, task_id, proof)
        positions = [m["number"] for m in members]
        if require_green(registry, proof, gate=True, position=positions) != latest[0]:
            raise ValueError("verification superseded during group decision")
        if complete:
            accepted_at = time.time()
            for key in ids:
                _accept_item(db, task_id, step, key, event, accepted_at)
            return dict(event, ready=[i["number"] for i in dispatch.ready(registry, task_id, tree)])
        return event


def require_index(registry, step, proof):
    index = json.loads(step["details"]).get("index")
    event = registry.db.execute("""SELECT details FROM events WHERE task_id=? AND kind='review_index'
                                   ORDER BY id DESC LIMIT 1""", (proof["task_id"],)).fetchone()
    if (not isinstance(index, dict) or not event or index != json.loads(event["details"])
            or index.get("step_id") != step["id"] or not index.get("comparison_base")
            or any(index.get(k) != v for k, v in proof.items())):
        raise ValueError("fresh review index required for this step")
    material = json.loads(_evidence(registry, proof["task_id"], index.get("artifact_id"), "index"))
    if (not isinstance(material, dict) or material.get("head") != proof["head"]
            or "index_digest" in index and index["index_digest"] != settings.layers_digest(material)
            or any(material.get(key) != index["comparison_base"] for key in ("base", "commit"))
            or index.get("review_only", True) and not material.get("files")):
        raise ValueError("mismatched review index comparison")


def _comparison_base(db, row, head, requested):
    # Pin the first successful review range across steps and ownership changes.
    first = db.execute("""SELECT details FROM events WHERE task_id=? AND kind='review_index'
                          ORDER BY id LIMIT 1""", (row["task_id"],)).fetchone()
    pinned = json.loads(first["details"]) if first else None
    base = row["details"]["proposal"]["base_sha"]
    if requested is not None:
        if (row["mode"] != "review-only" or not isinstance(requested, str)
                or not requested.strip() or requested.startswith("-") or "\0" in requested):
            raise ValueError("invalid review-only comparison base")
        root = Path(row["path"])
        base = workspace._text(root, "rev-parse", "--verify", "--end-of-options", requested + "^{commit}")
        if base == head or workspace._text(root, "merge-base", base, head) != base:
            raise ValueError("comparison base must be an earlier ancestor of the review target")
    elif pinned:
        base = pinned.get("comparison_base")
    if first and (not base or pinned.get("head") != head or pinned.get("comparison_base") != base):
        raise ValueError("review comparison range changed")
    return base


def review_index(registry, task_id, owner, generation, *, impacts=(), comparison_base=None):
    row = life.state(registry.db, task_id)
    step = dispatch.active(registry.db, task_id)
    if step["name"] not in ("5", "6", "7", "8"):
        raise ValueError("expected review step")
    tree = [] if row["details"].get("review_policy") and step["name"] == "5" else None
    proof = snapshot(registry, task_id, tree)
    dispatch.require_idle(registry.db, task_id)
    require_green(registry, proof)
    base = _comparison_base(registry.db, row, proof["head"], comparison_base)
    details = json.loads(step["details"])
    previous = details.get("index")
    prior = None
    if previous and previous["run_id"] == row["run_id"]:
        prior = json.loads(_evidence(registry, task_id, previous["artifact_id"], "index"))
        if (all(previous.get(key) == value for key, value in proof.items())
                and reviews.cosmetic_only(registry.db, step)):
            raise ValueError("cosmetic suggestions do not require a new review index")
    index = checks.change_index(Path(row["path"]), base, previous=prior, impacts=impacts)
    review_only = row["mode"] == "review-only"
    if review_only and not index["files"]:
        raise ValueError("empty review index, supply an earlier --comparison-base or local changes")
    if index["commit"] != base or proof != snapshot(registry, task_id):
        raise ValueError("stale comparison")
    index["head"] = proof["head"]
    reviews.classify(registry, row, index, impacts, tree)
    event = dict(proof, step_id=step["id"], comparison_base=base, review_only=review_only,
                 risk=index.get("risk"), index_digest=settings.layers_digest(redact(index)))
    with life.guard(registry, task_id, owner, generation, kind="review_index", details=event,
                    expected_fingerprint=proof["fingerprint"]) as (db, run):
        unchanged(db, row)
        require_green(registry, proof)
        artifact = write_artifact(registry, task_id, f"index-{uuid4().hex}.json", index, kind="index", db=db)
        event["artifact_id"] = artifact["id"]
        details["index"] = event
        db.execute("UPDATE steps SET details=? WHERE id=?", (safe_json(details), step["id"]))
        return redact(dict(details["index"], since_previous=index["since_previous"],
                           suggested_lenses=index["suggested_lenses"]))
