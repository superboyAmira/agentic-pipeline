"""Read-only restart diagnostics and explicit, evidence-bound takeover."""
from contextlib import nullcontext
import json
from pathlib import Path
import time

from . import budgets, lifecycle as life, receipts, routing, t3, usage
from .artifacts import plan_id, read_artifact
from .privacy import redact, safe_json

# Unknown statuses, including NULL and dispatch_pending without a taskId,
# require individual host evidence. Never infer completion from the clock.
TERMINAL_JOBS = ("completed", "failed", "cancelled", "stopped", "not_dispatched")
_LIMIT = 12


def unresolved(db, task_id, *, offset=0):
    if type(offset) is not int or not 0 <= offset < 2**63:
        raise ValueError("invalid job offset")
    placeholders = ",".join("?" for _ in TERMINAL_JOBS)
    return db.execute(f"""
        SELECT id,run_id,request_id,t3_task_id,thread_id,environment_id,t3_run_id,status,
               generation,attempt,work_item_id FROM agents
        WHERE task_id=? AND (status IS NULL OR status NOT IN ({placeholders}))
        ORDER BY rowid LIMIT -1 OFFSET ?
    """, (task_id, *TERMINAL_JOBS, offset))


def _sample(cursor):
    rows = cursor.fetchmany(_LIMIT + 1)
    return {"entries": [dict(row) for row in rows[:_LIMIT]], "more": len(rows) > _LIMIT}


def _page(cursor, offset):
    result = _sample(cursor)
    if result["more"]:
        result["next_offset"] = offset + _LIMIT
    return result


def _pending_results(db, task_id):
    """Host termination alone does not settle an attempt. Match dispatch.discard."""
    statuses = tuple(status for status in TERMINAL_JOBS if status != "completed")
    placeholders = ",".join("?" for _ in statuses)
    return db.execute(f"""
        SELECT id,request_id,role,work_item_id,attempt,status,t3_task_id,thread_id,environment_id,t3_run_id
        FROM agents WHERE task_id=? AND status IN ({placeholders})
        AND json_extract(details,'$.disposition') IS NULL ORDER BY rowid
    """, (task_id, *statuses))


def _result_action(registry, task_id, attempt, source):
    from .dispatch import _adoptable

    if attempt["status"] == "stopped" and _adoptable(registry, task_id, attempt["request_id"], source):
        return "adopt_or_discard"
    return "discard"


def _running_checks(db, task_id, offset=0):
    return db.execute("""
        SELECT id AS verification_id,run_id,name FROM verifications
        WHERE task_id=? AND status='running' ORDER BY rowid LIMIT -1 OFFSET ?
    """, (task_id, offset))


def require_settled(db, task_id):
    """Check every run inside the transaction releasing the task's reservations."""
    if unresolved(db, task_id).fetchone():
        raise ValueError("cannot abandon with unresolved T3 requests")
    if _pending_results(db, task_id).fetchone():
        raise ValueError("agent result requires disposition before abandonment")
    if _running_checks(db, task_id).fetchone():
        raise ValueError("cannot abandon with a running verification")


def _bounded(data, limit=2048):
    """Truncate large fields explicitly. Never turn a prefix into a usable identifier."""
    if isinstance(data, dict):
        return {key: _bounded(value) for key, value in data.items()}
    if isinstance(data, list):
        return [_bounded(v) for v in data]
    if isinstance(data, str) and len(data) > limit:
        return {"preview": data[:limit], "truncated": True}
    return data


def _summary(value):
    encoded = safe_json(value)
    return value if len(encoded) <= 4096 else {"preview": encoded[:4096], "truncated": True}


def _verify_plan(registry, row):
    if not row["plan_path"]:
        return
    read_artifact(registry, plan_id(registry, row))


def _integration(db, task_id, current, result, action):
    from .integration import pending

    if current and (state := pending(db, task_id, current)):
        result["integration"] = state
        if state["state"] == "intermediate":
            return "inspect_integration"
        if action == "reconcile_changes" and state["state"] == "applied":
            return "integrate_group"
        if action not in ("resume", "reconcile_changes", "inspect_blocker"):
            return "integrate_group"
    return action


def bundle(registry, task_id, *, job_offset=0):
    """Bounded hints only. resume rechecks the full task, including every job."""
    db = registry.db
    row = life.state(db, task_id)
    details = row["details"]
    result = life._result(row)
    result.update({key: _summary(details.get(key)) for key in
                   ("goal", "constraints", "budgets", "restrictions")})
    result["mode"] = row["mode"]
    source = usage.observations(registry, task_id)
    result["budget_balance"] = budgets.balance(db, task_id, source=source)
    result["interrupted"] = (row["run_status"] in ("running", "awaiting_bind")
                             and row["expires_at"] <= time.time())
    result["jobs"] = _page(unresolved(db, task_id, offset=job_offset), job_offset)
    result["pending_results"] = _sample(_pending_results(db, task_id))
    for attempt in result["pending_results"]["entries"]:
        attempt["action"] = _result_action(registry, task_id, attempt, source)
    result["findings"] = _sample(db.execute(
        """SELECT id,status,severity,summary,path,line,agent_id FROM findings WHERE task_id=?
           ORDER BY status IN ('open','confirmed') DESC,rowid DESC""", (task_id,)))
    result["decisions"] = _sample(db.execute(
        """SELECT id,verdict,reason,details FROM decisions WHERE task_id=?
           ORDER BY rowid DESC""", (task_id,)))
    for decision in result["decisions"]["entries"]:
        decision["scope"] = json.loads(decision.pop("details")).get("scope")
    result["items"] = _sample(db.execute(
        """SELECT id,title,status,attempt,position FROM work_items WHERE task_id=?
           ORDER BY (accepted_at IS NOT NULL OR status='accepted'),position,rowid""", (task_id,)))
    result["accepted"] = db.execute(
        "SELECT count(*) FROM work_items WHERE task_id=? AND (accepted_at IS NOT NULL OR status='accepted')",
        (task_id,)).fetchone()[0]
    result["artifacts"] = _sample(db.execute(
        "SELECT id,name,kind FROM artifacts WHERE task_id=? ORDER BY rowid DESC", (task_id,)))
    result["checks"] = _sample(db.execute(
        """SELECT id,name,run_id,head,fingerprint,status FROM verifications WHERE task_id=?
           ORDER BY rowid DESC""", (task_id,)))
    result["running_checks"] = _page(_running_checks(db, task_id, job_offset), job_offset)
    result["steps"] = _sample(db.execute(
        """SELECT id,name,status,attempt FROM steps WHERE task_id=? ORDER BY rowid DESC""", (task_id,)))
    latest = db.execute("""SELECT details FROM checkpoints WHERE task_id=?
                           AND status IN ('pre_compaction','checkpoint') ORDER BY rowid DESC LIMIT 1""",
                        (task_id,)).fetchone()
    result["checkpoint"] = _summary(json.loads(latest[0])) if latest else None
    if row["run_status"] in ("paused", "handoff"):
        result["stop"] = {k: row["run_details"].get(k) for k in ("reason", "target")}
    current = None
    if not row["workspace"]:
        result["proposal"] = _summary(details["proposal"])
        action = "verify_and_bind_worktree" if row["run_status"] == "awaiting_bind" else "resume"
    else:
        try:
            current = life.inspect_bound(row)
        except ValueError as exc:
            result["workspace_error"] = str(exc)
            action = "restore_recorded_workspace"
        else:
            result["fingerprint"] = current["fingerprint"]
            result["dirty"] = current["dirty"]
            action = ("reconcile_changes" if current["fingerprint"] != row["workspace"]["fingerprint"]
                      else "resume" if row["run_status"] in ("paused", "handoff") else "continue")
    checks = result["checks"]["entries"]
    fresh = None
    if current and checks and checks[0]["status"] == "pass":
        from . import verification

        try:
            proof = verification._capture(registry, task_id, lambda _: current)[0]
            fresh = verification.require_green(registry, proof)
        except ValueError:
            pass
    for check in checks:
        check["stale"] = fresh is None or check["id"] != fresh
    if action == "continue":
        if result["pending_results"]["entries"]:
            action = result["pending_results"]["entries"][0]["action"]
        elif usage.contradicted(registry, task_id, source=source):
            action = "inspect_blocker"
            result["blocker"] = "completed agent usage model mismatch"
        elif checks and checks[0]["stale"]:
            action = "reverify"
    if action != "restore_recorded_workspace":
        action = _integration(db, task_id, current, result, action)
        if result["running_checks"]["entries"] or (job_offset and _running_checks(db, task_id).fetchone()):
            action = "reconcile_checks"
        if result["jobs"]["entries"] or (job_offset and unresolved(db, task_id).fetchone()):
            action = "reconcile_jobs"
        if result["interrupted"]:
            action = "confirm_owner_stopped"
    try:
        _verify_plan(registry, row)
    except ValueError as exc:
        result["plan_error"] = str(exc)
        action = "restore_recorded_plan"
    result["next_action"] = action
    return _bounded(redact(result))


def _owner_evidence(row, new_owner, proof):
    if row["run_status"] in ("paused", "handoff"):
        if row["run_status"] == "handoff" and row["run_details"].get("target") != new_owner:
            raise ValueError("wrong handoff recipient")
        return None
    if (row["run_status"] not in ("running", "awaiting_bind")
            or not isinstance(proof, dict) or proof.get("owner") != row["owner"]
            or proof.get("run_id") != row["run_id"] or proof.get("status") != "stopped"):
        raise ValueError("explicit stopped owner evidence required for this run")
    return {"owner": row["owner"], "run_id": row["run_id"], "status": "stopped",
            "source": life._text(proof.get("source"))}


def _settle_recovered(registry, row, job, details, proof, values, current, tree, setup):
    """Keep adoption separate from the host's proof of termination."""
    from .dispatch import _check_writer, _paths, review_inputs, stopped_review
    from .settings import layers_digest
    from .verification import invalidate

    db = registry.db
    problems = []
    policy = life.requirements(registry, row["task_id"]).get("routing_v1")
    if policy:
        routing.validate_job(db, job, details, policy)
    isolated = details.get("launch", {}).get("isolation") == "worktree"
    if details.get("scope") == []:
        try:
            if proof.get("changedFiles", []) != [] or not current:
                raise ValueError("unexpected review changes")
            t3.validate_inputs(details["before"], review_inputs(registry, row, current))
        except (ValueError, OSError):
            problems.append("changed inputs")
    elif details.get("scope") and (isolated or "changedFiles" in proof):
        # An isolated writer must leave the parent unchanged even without a child path report.
        try:
            if isolated and "changedFiles" in proof:
                reported = _paths(Path(row["path"]), proof["changedFiles"])
                if not set(reported) <= set(details["scope"]):
                    raise ValueError("outside native child scope")
                details["recovered_paths_v1"] = layers_digest(reported)
            problems.extend(_check_writer(db, Path(row["path"]), job, details, proof, tree))
        except (ValueError, OSError):
            problems.append("invalid host file attribution")
    metrics, reported = usage.receipt(details.get("metrics", {}), proof.pop("metrics", None),
                                      problems, settle=True)
    metrics = usage.review_measurements(details, setup, metrics, reported)
    observed = proof.pop("observed", None)
    if observed is not None:
        try:
            observed = receipts.project(dict(host={}, observed=observed))["observed"]
            if t3.validate_observed(details.get("launch", {}).get("target"), observed) is None:
                problems.append("missing execution evidence")
            else:
                details["observed"] = {**observed, "options": t3._options(observed["options"])}
        except ValueError:
            details["route_mismatch"] = True
    if details.get("route_mismatch") or usage.route_mismatch(
            job["model"], metrics, provider=job["provider"], details=details):
        problems.append("route mismatch")
        usage.mark_conflict(metrics)
    record = usage.settlement(proof, values, reported)
    for key in t3.TIMING_FIELDS:
        proof.pop(key, None)
    # Never persist host paths for a read-only violation or use them to attest a writer.
    if proof.get("changedFiles", []) != []:
        proof.pop("changedFiles")
    proof["settlement_v1"] = record
    details.update(settlement_v1=record, metrics=metrics, problems=problems)
    if problems or proof["status"] != "completed":
        proof["rejection_v1"] = details["rejection_v1"] = problems or [proof["status"]]
    if stopped_review(job, details, proof) and "changed inputs" not in problems:
        proof["disposition"] = details["disposition"] = dict(
            request_id=job["request_id"], reason="Discarded " + proof["status"] + " review")
    if problems:
        proof["problems"] = problems
        invalidate(db, row["task_id"])
    usage.save(db, job, metrics, usage.duration(record))
    db.execute("UPDATE agents SET details=? WHERE id=?", (safe_json(details), job["id"]))


def _jobs(registry, row, evidence, repairs, snapshot, current, tree):
    db, task_id = registry.db, row["task_id"]

    if not isinstance(evidence, (tuple, list)) or not all(isinstance(p, dict) for p in evidence):
        raise ValueError("expected T3 reconciliation records")
    by_request = {p["request_id"]: p for p in evidence if isinstance(p.get("request_id"), str)}
    if len(by_request) != len(evidence):
        raise ValueError("invalid or duplicate request evidence")
    for job in unresolved(db, task_id).fetchall():
        proof = by_request.pop(job["request_id"], None)
        if not proof or proof.get("status") not in (*TERMINAL_JOBS, "interrupted"):
            raise ValueError("unresolved T3 request, reconcile before resume")
        proof = dict(proof)
        correcting = "repair_reason" in proof
        if correcting:
            reason = proof.pop("repair_reason")
            repairs.append(receipts.correct(registry, row, job["request_id"], proof, reason, snapshot))
        job = db.execute("SELECT * FROM agents WHERE id=?", (job["id"],)).fetchone()
        details = json.loads(job["details"])
        setup = receipts.saved_setup(db, job, details)
        repaired = details.get("repaired_v1")
        if repaired and proof.get("status") != repaired:
            raise ValueError("contradictory repaired T3 settlement")
        task = proof.get("taskId")
        status = proof["status"]
        fields = {"request_id", "status", "source", "taskId", "childThreadId",
                  "environmentId", "clientRequestId", *t3.RUN_IDS}
        native = status not in ("stopped", "not_dispatched")
        values = receipts.identities(job, proof) if status != "not_dispatched" else {}
        complete = native and receipts.complete(job, proof, values)
        if (status == "interrupted" or details.get("cancel_requested_v1")) and not complete:
            raise ValueError("incomplete T3 settlement identities")
        if native:
            t3.terminal_result(proof)
            t3.validate_access(proof, details, check_changes=not complete)
            fields.update(t3.SETTLEMENT_FIELDS)
            if complete:
                fields.update({"changedFiles", "observed", "metrics", *t3.TIMING_FIELDS})
            elif details.get("scope") == []:
                fields.add("changedFiles")
        if proof.keys() - fields:
            raise ValueError("unexpected T3 evidence fields")
        if status == "not_dispatched":
            if (job["status"] != "dispatch_pending"
                    or proof.get("clientRequestId", job["request_id"]) != job["request_id"]
                    or any(proof.get(k) is not None for k in ("taskId", "childThreadId", "environmentId",
                                                              *t3.RUN_IDS))
                    or job["t3_task_id"] is not None or job["t3_run_id"] is not None
                    or not setup and (job["thread_id"] is not None or job["environment_id"] is not None)):
                raise ValueError("cannot rule out T3 dispatch")
            if setup:
                # Only the review send was ruled out. Retain the settled setup for refresh.
                details["metrics"] = setup["settlement"]["reported"]
                db.execute("UPDATE agents SET details=? WHERE id=?", (safe_json(details), job["id"]))
        elif not correcting:
            receipts.bind(registry, job, values)
        source = life._text(proof.get("source"))
        if complete:
            _settle_recovered(registry, row, job, details, proof, values, current, tree, setup)
        elif setup and status != "not_dispatched":
            # The send may have run. Setup alone cannot bound the cost of the thread.
            usage.save(db, job, {})
        # Host completion alone never constitutes an accepted result.
        db.execute("UPDATE agents SET status=?,updated_at=? WHERE id=?",
                   ("not_dispatched" if task is None else "stopped", time.time(), job["id"]))
        yield {**proof, "taskId": task, "source": source}
    if by_request:
        raise ValueError("unexpected T3 reconciliation evidence")


def _checks(db, task_id, evidence):
    if not isinstance(evidence, (tuple, list)):
        raise ValueError("expected verification reconciliation records")
    records = []
    for proof in evidence:
        if (not isinstance(proof, dict) or proof.keys() != {"verification_id", "status", "source"}
                or proof["status"] != "stopped"):
            raise ValueError("explicit stopped verification evidence required")
        key = life._label(proof["verification_id"], "verification id")
        records.append({**proof, "source": life._text(proof["source"])})
        changed = db.execute("""UPDATE verifications SET status='interrupted'
                                WHERE task_id=? AND id=? AND status='running'""", (task_id, key))
        if not changed.rowcount:
            raise ValueError("unexpected or duplicate verification evidence")
    if _running_checks(db, task_id).fetchone():
        raise ValueError("running verification, reconcile before resume")
    return records


def resume(registry, task_id, owner, generation, *, stopped=None, jobs=(), checks=(), changes=None,
           ttl=life.TTL, thread_id=None, environment_id=None):
    """Claim the observed generation exactly once. Never release reservations on TTL.

    The T3 host supplies stopped={owner,run_id,status:'stopped',source}, individual
    jobs=[{request_id,taskId,status,source,...}] with settled native receipts
    or explicit stopped/not_dispatched evidence, checks=[{verification_id,status:'stopped',source}]
    and changes={fingerprint,source}
    for uncheckpointed edits. Missing or ambiguous evidence aborts the transition.
    """
    row = life.state(registry.db, task_id)
    if type(generation) is not int or generation != row["generation"]:
        raise ValueError("stale generation")
    proof = _owner_evidence(row, owner, stopped)
    _verify_plan(registry, row)
    tree = [] if isinstance(jobs, (tuple, list)) and jobs else None
    current = life.inspect_bound(row, tree=tree) if row["workspace"] else None
    if current and current["fingerprint"] != row["workspace"]["fingerprint"]:
        if not isinstance(changes, dict) or changes.get("fingerprint") != current["fingerprint"]:
            raise ValueError("reconcile partial changes against current fingerprint")
        changes = {"fingerprint": current["fingerprint"], "source": life._text(changes.get("source"))}
    elif changes is not None:
        raise ValueError("unexpected change evidence")
    repairing = isinstance(jobs, (tuple, list)) and any(isinstance(job, dict) and "repair_reason" in job for job in jobs)
    projection = receipts.host_snapshot(registry) if repairing else nullcontext()
    with registry.allocation_lock(), registry.transaction() as db, projection as snapshot:
        if life.state(db, task_id) != row:
            raise ValueError("concurrent transition, refresh recovery evidence")
        life._reservations(db, row)
        life.requirements(registry, task_id)
        repairs = []
        reconciled = list(_jobs(registry, row, jobs, repairs, snapshot, current, tree))
        interrupted = _checks(db, task_id, checks)
        if proof:
            life._end(db, row, "interrupted", {"stopped": proof})
        status = row["status"] if proof else row["run_details"]["previous_status"]
        db.execute("UPDATE tasks SET status=? WHERE id=?", (status, task_id))
        db.execute("DELETE FROM leases WHERE task_id=?", (task_id,))
        new = life._start(db, task_id, row["workspace_id"], row["mode"], owner,
                          generation + 1, ttl, row["details"]["proposal"],
                          "running" if current else "awaiting_bind", thread_id, environment_id)
        for audit in repairs:
            registry.event(task_id, "identity_repaired", audit, run_id=new["run_id"],
                           db=db, fence=life.fence_for(new))
        source = usage.observations(registry, task_id, repair_snapshot=snapshot)
        usage.update(registry, task_id, source=source)
        life._record(registry, db, new, "resume",
                     {"previous_run": row["run_id"], "stopped": proof,
                      "jobs": reconciled, "checks": interrupted, "changes": changes}, current)
        result = life._result(new)
        if not current:
            # The prior owner may already have requested the host handoff.
            result["next_action"] = "verify_and_bind_worktree"
        elif attempt := _pending_results(db, task_id).fetchone():
            result["next_action"] = _result_action(registry, task_id, attempt, source)
        elif usage.contradicted(registry, task_id, source=source):
            result["next_action"] = "inspect_blocker"
            result["blocker"] = "completed agent usage model mismatch"
        else:
            result["next_action"] = _integration(db, task_id, current, result, "inspect_progress_and_reverify")
        return result
