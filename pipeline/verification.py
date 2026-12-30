"""Parent-only evidence. A check starts invalidating prior evidence before it runs."""
import json
from pathlib import Path
import time
from uuid import uuid4

from . import checks, dispatch, lifecycle as life, settings, workspace
from .artifacts import read_artifact, write_artifact
from .privacy import redact, safe_json


def unchanged(db, row):
    if life.state(db, row["task_id"]) != row:
        raise ValueError("concurrent transition, refresh evidence")


def _capture(registry, task_id):
    row = life.state(registry.db, task_id)
    current = life.inspect_bound(row)
    layers = settings.load_layers(registry.db, row)
    config = settings.resolve_layers(row, layers)
    unchanged(registry.db, row)
    proof = dict(task_id=task_id, run_id=row["run_id"], fingerprint=current["fingerprint"],
                 head=current["head"], config=config["digest"])
    return proof, config, current, settings.layers_digest(layers)


def snapshot(registry, task_id):
    return _capture(registry, task_id)[0]


def _current_layers(db, row):
    return settings.layers_digest(settings.load_layers(db, row))


def no_check(db, run_id):
    if db.execute("""SELECT 1 FROM verifications WHERE status='running'
                     AND task_id=(SELECT task_id FROM runs WHERE id=?)""", (run_id,)).fetchone():
        raise ValueError("parent verification running, reconcile any interruption")


def invalidate(db, task_id):
    db.execute("""UPDATE verifications SET status='stale' WHERE task_id=? AND status='pass'""", (task_id,))


def _evidence(registry, task_id, artifact_id, kind):
    if not registry.db.execute("SELECT 1 FROM artifacts WHERE id=? AND task_id=? AND kind=?",
                               (artifact_id, task_id, kind)).fetchone():
        raise ValueError(f"missing or mismatched {kind} artifact")
    return read_artifact(registry, artifact_id)


def require_green(registry, proof):
    latest = registry.db.execute("SELECT * FROM verifications WHERE task_id=? ORDER BY rowid DESC LIMIT 1",
                                 (proof["task_id"],)).fetchone()
    details = json.loads(latest["details"]) if latest else {}
    row = life.state(registry.db, proof["task_id"])
    if (not latest or latest["status"] != "pass" or latest["name"] != "full"
            or latest["exit_code"] != 0 or not latest["artifact_id"]
            or any(latest[k] != proof[k] for k in ("head", "fingerprint", "run_id"))
            or details.get("layers") != _current_layers(registry.db, row)
            or details.get("config") != proof["config"] or details.get("after") != proof):
        raise ValueError("fresh full parent verification required")
    result = json.loads(_evidence(registry, proof["task_id"], latest["artifact_id"], "check"))
    if (not isinstance(result, dict) or result.get("verification_id") != latest["id"]
            or result.get("status") != "pass" or result.get("green") is not True):
        raise ValueError("mismatched verification artifact")
    return latest["id"]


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
        if actual["status"] != "pass" or actual["exit_code"] != 0:
            return "fail"
    return "pass"


def verify(registry, task_id, owner, generation, *, only=None, local=False):
    row = life.state(registry.db, task_id)
    before, config, _, layers = _capture(registry, task_id)
    key = uuid4().hex
    name = "local" if local else "partial" if only is not None else "full"
    event = dict(verification_id=key, name=name, config=before["config"], layers=layers)
    with life.guard(registry, task_id, owner, generation, kind="check_started", details=event,
                    expected_fingerprint=before["fingerprint"]) as (db, run):
        unchanged(db, row)
        if layers != _current_layers(db, row):
            raise ValueError("verification settings changed before check")
        dispatch.require_idle(db, task_id)
        no_check(db, run)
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
            after, _, current, after_layers = _capture(registry, task_id)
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
        event.update(status=status, after=after)
        result.update(status=status, green=status == "pass", verification_id=key)
        artifact = write_artifact(registry, task_id, f"check-{key}.json", result, kind="check", db=db)
        db.execute("""UPDATE verifications SET status=?,artifact_id=?,exit_code=?,details=? WHERE id=?""",
                   (status, artifact["id"], {"pass": 0, "fail": 1}.get(status), safe_json(event), key))
        life._record(registry, db, after_row, "check_finished", event, current if status == "pass" else None)
        return redact(result)


def accept(registry, task_id, owner, generation, *, item_id, reason):
    row = life.state(registry.db, task_id)
    proof = snapshot(registry, task_id)
    candidates = dispatch.ready(registry, task_id)
    event = dict(item_id=item_id, reason=life._text(reason))
    with life.guard(registry, task_id, owner, generation, kind="accepted", details=event,
                    capture=True, expected_fingerprint=proof["fingerprint"]) as (db, _):
        unchanged(db, row)
        dispatch.require_idle(db, task_id)
        step = dispatch.active(db, task_id)
        if step["name"] != "4" or not any(i["item_id"] == item_id for i in candidates):
            raise ValueError("item not available for acceptance")
        event["verification_id"] = require_green(registry, proof)
        changed = db.execute("""UPDATE work_items SET status='accepted',accepted_at=?,details=?
            WHERE task_id=? AND step_id=? AND id=? AND status='completed' AND accepted_at IS NULL
            AND EXISTS (SELECT 1 FROM agents WHERE work_item_id=? AND step_id=? AND status='completed')""",
            (time.time(), safe_json(event), task_id, step["id"], item_id, item_id, step["id"]))
        if not changed.rowcount:
            raise ValueError("expected completed unaccepted item")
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
    proof = snapshot(registry, task_id)
    dispatch.require_idle(registry.db, task_id)
    require_green(registry, proof)
    base = _comparison_base(registry.db, row, proof["head"], comparison_base)
    details = json.loads(step["details"])
    previous = details.get("index")
    prior = None
    if previous and previous["run_id"] == row["run_id"]:
        prior = json.loads(_evidence(registry, task_id, previous["artifact_id"], "index"))
    index = checks.change_index(Path(row["path"]), base, previous=prior, impacts=impacts)
    review_only = row["mode"] == "review-only"
    if review_only and not index["files"]:
        raise ValueError("empty review index, supply an earlier --comparison-base or local changes")
    if index["commit"] != base or proof != snapshot(registry, task_id):
        raise ValueError("stale comparison")
    index["head"] = proof["head"]
    event = dict(proof, step_id=step["id"], comparison_base=base, review_only=review_only)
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
