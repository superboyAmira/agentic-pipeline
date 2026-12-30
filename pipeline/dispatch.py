"""Fenced T3 intents. Only the caller invokes the host, after reserve returns."""
import json
from pathlib import Path
import time
from uuid import uuid4

from . import batch, budgets, lifecycle as life, receipts, recovery, reviews, routing, settings, t3, usage, workspace
from .artifacts import plan_id, read_artifact
from .checks import LENSES
from .config import MissingMandatoryChecks
from .privacy import redact, safe_json, sensitive_name

PLAN_LENSES = ("completeness", "scope")
REVIEW = {"3": ("plan-review",), "5": LENSES, "6": ("smells",),
          "7": ("external-review",), "8": ("implementation", "quality")}
WRITERS = ("implementer", "fixer", "docs")
ROLES = {"-1": ("bootstrap",), "0": ("research",), "1": ("research",),
         "2": ("research",), "4": ("implementer",), "9": ("docs",), **REVIEW}
FIX_STEPS = ("4", "4.5", "5", "6", "7", "8", "9")


def active(db, task_id):
    rows = db.execute("SELECT * FROM steps WHERE task_id=? AND status='in_progress'", (task_id,)).fetchall()
    if len(rows) != 1:
        raise ValueError("expected one active step")
    return rows[0]


def plan_text(registry, row):
    return read_artifact(registry, plan_id(registry, row))


def _writer_role(group, status):
    return "fixer" if group or status == "completed" else "implementer"


def ready(registry, task_id, tree=None):
    """Treat accepted items as complete without editing the stored plan."""
    row = life.state(registry.db, task_id)
    rows = registry.db.execute("SELECT * FROM work_items WHERE task_id=? ORDER BY position",
                               (task_id,)).fetchall()
    accepted = batch.accepted_positions(rows)
    items = {i["position"]: i for i in rows}
    root = Path(row["path"])
    group = _check_settled_batch(registry.db, task_id, root, tree)
    if row["mode"] == "quick":
        selected = [{"number": 1, "files": [], "group": None}]
    else:
        # Reconstruct the original prefix. An accepted peer in its middle would
        # otherwise stop selection before the last member of the settled group.
        members = {w["work_item_id"] for w in group}
        positions = {i["position"] for i in rows if i["id"] in members}
        selected = batch.select(root, plan_text(registry, row), accepted=accepted - positions)
        if members:
            selected = [spec for spec in selected if spec["number"] in positions]
    return [dict(spec, item_id=item["id"], status=item["status"], role=_writer_role(group, item["status"]))
            for spec in selected if spec["number"] not in accepted and (item := items.get(spec["number"]))]


_limits = budgets.limits


def outstanding(db, task_id):
    """Terminal host status does not resolve a failed, partial or interrupted attempt."""
    return [dict(job) for job in db.execute("""
        SELECT * FROM agents WHERE task_id=? AND (status IS NULL OR status!='completed')
        AND json_extract(details,'$.disposition') IS NULL ORDER BY rowid""", (task_id,))]


def require_idle(db, task_id):
    if outstanding(db, task_id):
        raise ValueError("reconcile outstanding agents first")


def _paths(root, paths):
    if not isinstance(paths, (tuple, list)) or not all(isinstance(p, str) and p for p in paths):
        raise ValueError("expected file scope")
    for path in paths:
        if (not batch.valid_path(root, path)
                or any(sensitive_name(part) for part in Path(path).parts)):
            raise ValueError("unsafe files in scope")
    if batch._conflict(paths, set()):
        raise ValueError("ambiguous scope")
    return sorted(paths)


def _tree(root):
    tree = []
    workspace._fingerprint(root, "", None, tree)
    return tree


def inputs(registry, row):
    return review_inputs(registry, row, life.bound_proof(row))


def review_inputs(registry, row, current):
    material = []
    for item in registry.db.execute("""SELECT id,sha256 FROM artifacts WHERE task_id=?
                                       AND kind IN ('plan','index','review') ORDER BY id""", (row["task_id"],)):
        read_artifact(registry, item["id"])
        material.append([item["id"], item["sha256"]])
    try:
        digest = settings.checked_config(registry, row)["digest"]
    except MissingMandatoryChecks:
        # Bootstrap may be needed precisely because there are no checks yet.
        if active(registry.db, row["task_id"])["name"] != "-1":
            raise
        digest = None
    result = dict(head=current["head"], fingerprint=current["fingerprint"], material=material, config=digest)
    if reviews.selected(registry, row):
        result.update(run_id=row["run_id"], generation=row["generation"])
    return result


def _scope(registry, row, step, role, item_id, files):
    root = Path(row["path"])
    paths = _paths(root, files)
    if role == "implementer" or (role == "fixer" and step == "4"):
        selected = next((i for i in ready(registry, row["task_id"]) if i["item_id"] == item_id), None)
        if not selected and _check_settled_batch(registry.db, row["task_id"], root):
            raise ValueError("accept completed parallel batch before unrelated dispatch")
        if not selected or selected["status"] not in ("pending", "retry", "completed"):
            raise ValueError("item outside current batch or already dispatched")
        if role != "fixer" and selected["role"] == "fixer":
            if selected["status"] != "completed":
                raise ValueError("accept completed parallel batch before unrelated dispatch")
            raise ValueError("completed item requires acceptance or a scoped fix")
        if row["mode"] != "quick":
            allowed = _paths(root, selected["files"])
            if not allowed or not set(paths) <= set(allowed):
                raise ValueError("scope outside plan Files block")
            paths = paths or allowed
    elif item_id is not None:
        raise ValueError("unexpected work item")
    if bool(paths) != (role in WRITERS):
        raise ValueError("writers need exact files, read-only roles cannot request edits")
    return paths


def _plan_attempt(prior, lens, before, plan):
    """Claim one lens per plan version, counting only that lens's retries."""
    attempts = dict.fromkeys(PLAN_LENSES, 0)
    claimed = set()
    for job in prior:
        details = json.loads(job["details"])
        key = details.get("lens")
        if key not in attempts or details.get("plan_id") != plan:
            continue
        attempts[key] += 1
        if (job["status"] in ("dispatch_pending", "running")
                or (job["status"] == "completed" and details["before"] == before)):
            claimed.add(key)
    if lens is None:
        lens = next((key for key in PLAN_LENSES if key not in claimed), None)
    if lens is None or lens in claimed:
        raise ValueError("duplicate plan-review attempt")
    return lens, attempts[lens]


def attempt_history(db, step_id, role, item_id, before, *, lens=None, plan=None):
    """Read the same retry scope for advisory guidance and the guarded reservation."""
    prior = db.execute("""SELECT * FROM agents WHERE step_id=? AND role=? AND work_item_id IS ?
                          ORDER BY rowid DESC""", (step_id, role, item_id)).fetchall()
    if role == "plan-review":
        lens, attempts = _plan_attempt(prior, lens, before, plan)
    else:
        if prior and role != "fixer":
            last = prior[0]
            if (last["status"] in ("dispatch_pending", "running")
                    or (last["status"] == "completed" and json.loads(last["details"])["before"] == before)):
                raise ValueError("duplicate attempt")
        attempts = (db.execute("SELECT attempt FROM work_items WHERE id=?", (item_id,)).fetchone()[0]
                    if item_id else len(prior))
    return prior, lens, attempts


def reserve(registry, task_id, owner, generation, *, role, capabilities, host_workspace=None,
            item_id=None, files=(), lens=None, estimate=None, retry_reason=None, fallback_for=None):
    from . import verification
    row = life.state(registry.db, task_id)
    try:
        host_root = Path(host_workspace)
        if not host_root.is_absolute() or host_root.resolve(strict=True) != Path(row["path"]):
            raise ValueError("T3 host workspace must match the bound checkout root")
    except (TypeError, OSError, RuntimeError) as exc:
        raise ValueError("missing or invalid T3 host workspace") from exc
    step = active(registry.db, task_id)
    name = step["name"]
    if role not in ROLES.get(name, ()) and not (role == "fixer" and name in FIX_STEPS):
        raise ValueError("role not allowed at this step")
    if lens is not None and (role != "plan-review" or lens not in PLAN_LENSES):
        raise ValueError("invalid plan-review lens")
    scope = _scope(registry, row, name, role, item_id, files)
    request = "pipeline:" + uuid4().hex
    policy = life.requirements(registry, task_id).get("routing_v1") or routing.freeze(row["mode"])
    if policy["mode"] != row["mode"]:
        raise ValueError("task mode differs from routing approval")
    target = routing.select(policy, role, fallback_for)
    launch = t3.launch(role, request, capabilities, target=target)
    before = inputs(registry, row) if not scope else []
    proof = None
    if name in ("5", "6", "7", "8", "9") and role != "fixer":
        if scope:
            proof = verification.snapshot(registry, task_id)
        else:
            proof = {k: before[k] for k in ("head", "fingerprint", "config")}
            proof.update(task_id=task_id, run_id=row["run_id"])
    agent_id = uuid4().hex
    info = dict(request_id=request, agent_id=agent_id, role=role, item_id=item_id, files=scope)
    fingerprint = proof["fingerprint"] if proof else before["fingerprint"] if not scope else None
    with life.guard(registry, task_id, owner, generation, kind="dispatch_pending", details=info,
                    expected_fingerprint=fingerprint, tree=before if scope else None) as (db, run):
        if redact(before) != before:
            raise ValueError("unsafe input metadata")
        verification.unchanged(db, row)
        verification.no_check(db, run)
        if role == "fixer" and reviews.cosmetic_only(db, step):
            raise ValueError("cosmetic suggestions do not require a fixer")
        if proof:
            verification.require_green(registry, proof)
            if name in REVIEW:
                verification.require_index(registry, step, proof)
        life.requirements(registry, task_id)
        limits = _limits(db, row)
        pending = outstanding(db, task_id)
        if not budgets.available(limits["max_parallel"] - len(pending)):
            raise ValueError("parallel budget exhausted")
        details = dict(scope=scope, before=before, launch=launch)
        # Check the actual reservation snapshot as well as the earlier batch selection.
        if item_id and (group := _check_settled_batch(db, task_id, Path(row["path"]), before)):
            if role != "fixer" or item_id not in {w["work_item_id"] for w in group}:
                raise ValueError("accept completed parallel batch before unrelated dispatch")
            details["fix_group"] = group[0]["group_id"]
        if role == "implementer" and capabilities.get("canAttributeChangedFiles") is True:
            details["writer_group"] = agent_id
        for job in pending:
            if job["status"] not in ("running", "dispatch_pending"):
                raise ValueError("disposition required before dispatch")
            if scope or job["role"] in WRITERS:
                if role != "implementer" or job["role"] != role or job["work_item_id"] == item_id:
                    raise ValueError("concurrent writer conflict")
                peer = json.loads(job["details"])
                if batch._conflict(scope + peer["scope"], set()):
                    raise ValueError("overlapping scopes")
                if not details.get("writer_group") or not peer.get("writer_group"):
                    raise ValueError("parallel writers require host file attribution")
                if before != peer["before"]:
                    raise ValueError("parallel writers require a common starting tree")
                details["writer_group"] = peer["writer_group"]
        if scope and pending and len(_writers(db, step["id"], details)) != len(pending):
            raise ValueError("cannot join a settling writer batch")
        plan = plan_id(registry, row) if role == "plan-review" else None
        prior, lens, attempts = attempt_history(db, step["id"], role, item_id, before, lens=lens, plan=plan)
        if role == "plan-review":
            info.update(lens=lens, plan_id=plan)
            details.update(lens=lens, plan_id=plan)
        capped = any(limits.get(k) is not None for k in life.TOKEN_LIMITS)
        source = usage.observations(registry, task_id) if capped or fallback_for else None
        routing.authorize(db, row, prior, details, info, step["id"], fallback_for, pending, policy, source)
        if not scope:
            info["review_request_v1"] = reviews.request_digest(step["id"], role, details)
        if not budgets.retry_allowed(attempts, limits["max_retries"]):
            raise ValueError("retry budget exhausted")
        budgets.backoff(db, step["id"], role, item_id, details, retry_reason)
        if capped:
            usage.update(registry, task_id, source=source)
        details["reservation_v1"] = budgets.reserve(db, task_id, estimate)
        info["reservation"] = details["reservation_v1"]
        if "retry_reason" in details:
            info["retry_reason"] = details["retry_reason"]
        target = launch["target"]
        db.execute("""INSERT INTO agents(id,task_id,run_id,step_id,work_item_id,request_id,role,provider,
                    model,status,attempt,generation,created_at,details)
                    VALUES(?,?,?,?,?,?,?,?,?,'dispatch_pending',?,?,?,?)""",
                   (agent_id, task_id, run, step["id"], item_id, request, role, target["providerInstanceId"],
                    target["model"], attempts+1, generation, time.time(), safe_json(details)))
        if item_id:
            db.execute("UPDATE work_items SET attempt=attempt+1,status='running',step_id=? WHERE id=?",
                       (step["id"], item_id))
        if scope:
            verification.invalidate(db, task_id)
        return dict(**info, launch=launch, attempt=attempts+1, access="scoped-write" if scope else "read-only")


def _job(db, task_id, request_id):
    job = db.execute("SELECT * FROM agents WHERE task_id=? AND request_id=?", (task_id, request_id)).fetchone()
    details = json.loads(job["details"]) if job else {}
    if not job or job["step_id"] != active(db, task_id)["id"] or "disposition" in details:
        raise ValueError("unknown or resolved agent")
    return job, details


_identities = receipts.identities
_bind = receipts.bind


def _writers(db, step_id, details):
    if not details.get("writer_group"):
        return []
    return db.execute("""SELECT id,status,details,work_item_id FROM agents
                         WHERE step_id=? AND json_extract(details,'$.writer_group')=?""",
                      (step_id, details["writer_group"])).fetchall()


def _check_settled_batch(db, task_id, root, tree=None):
    """Replay scoped deltas from the oldest unaccepted writer's starting tree.

    Include later writers even if accepted first. Parallel peers share a baseline
    and must all settle before their evidence can authorize a scoped fix.
    """
    writers = db.execute("""WITH pending AS (
        SELECT coalesce(json_extract(a.details,'$.writer_group'),a.id) AS group_id,
               min(a.rowid) AS first_writer, count(*) AS size
        FROM agents a JOIN work_items i ON i.id=a.work_item_id
        WHERE a.task_id=? GROUP BY group_id
        HAVING min(a.status IS 'completed') AND count(i.accepted_at)<count(*))
        SELECT a.work_item_id,a.details,p.group_id FROM agents a LEFT JOIN pending p
        ON p.size>1 AND json_extract(a.details,'$.writer_group')=p.group_id
        WHERE a.task_id=? AND a.work_item_id IS NOT NULL
        AND (a.status='completed' OR json_extract(a.details,'$.disposition.reconciled') IS NOT NULL)
        AND a.rowid >= (SELECT min(first_writer) FROM pending)
        ORDER BY a.rowid""", (task_id, task_id)).fetchall()
    if not writers:
        return []
    expected = dict(json.loads(writers[0]["details"])["before"])
    for writer in writers:
        details = json.loads(writer["details"])
        changes = details.get("disposition", {}).get("reconciled", details.get("changed_files"))
        if changes is None:
            raise ValueError("missing host file attribution")
        for path, digest in changes:
            if digest is None:
                expected.pop(path, None)
            else:
                expected[path] = digest
    if expected != dict(_tree(root) if tree is None else tree):
        raise ValueError("unattributed change after writer batch")
    return [w for w in writers if w["group_id"]]


def _check_writer(db, root, job, details, host, tree):
    scope = set(_paths(root, details["scope"]))
    before, after = dict(details["before"]), dict(tree)
    delta = {p for p in before.keys() | after.keys() if before.get(p) != after.get(p)}
    writers = _writers(db, job["step_id"], details)
    if len(writers) > 1 or "changedFiles" in host:
        changed = host.get("changedFiles")
        if not isinstance(changed, list) or set(_paths(root, changed)) != delta & scope:
            return ["invalid host file attribution"]
    details["changed_files"] = [[p, after.get(p)] for p in sorted(delta & scope)]
    remaining = delta - scope
    for peer in writers:
        if peer["id"] == job["id"]:
            continue
        evidence = json.loads(peer["details"])
        paths = remaining.intersection(evidence["scope"])
        # Pending changes are provisional until that writer's terminal record.
        # Recheck settled files, including deletions, against their saved hashes.
        if peer["status"] == "completed":
            if evidence.get("changed_files") != [[p, after.get(p)] for p in sorted(paths)]:
                return ["changed peer evidence"]
        elif peer["status"] not in ("dispatch_pending", "running", "stopped") or "disposition" in evidence:
            return ["incomplete writer batch"]
        remaining -= paths
    return ["outside scope"] if remaining else []


def _check_result(registry, row, job, details, observed, metrics, host):
    problems = []
    try:
        if details.get("route_mismatch"):
            raise ValueError("earlier observed route mismatch")
        if observed is not None or details["result"] == "completed":
            t3.validate_observed(details["launch"]["target"], observed)
        if usage.route_mismatch(job["model"], metrics):
            raise ValueError("usage model mismatch")
    except ValueError:
        problems.append("route mismatch")
    try:
        if not details["scope"]:
            t3.validate_inputs(details["before"], inputs(registry, row))
    except (ValueError, OSError):
        problems.append("changed inputs")
    return problems


def _adoptable(registry, task_id, request_id, source, *, thread=None):
    db = registry.db
    job = db.execute("SELECT * FROM agents WHERE task_id=? AND request_id=?", (task_id, request_id)).fetchone()
    if not job or job["status"] != "stopped":
        return False
    details = json.loads(job["details"])
    if not details.get("scope"):
        before = details.get("before", {})
        if "run_id" in before or "generation" in before:
            current = life.state(db, task_id)
            if any(before.get(k) != current[k] for k in ("run_id", "generation")):
                return False
    candidate = dict(job, thread_id=job["thread_id"] or thread)
    if details.get("route_mismatch") or usage.current_mismatch(
            registry, candidate, details.get("metrics", {}), source=source):
        return False
    for event in db.execute("SELECT details FROM events WHERE task_id=? AND kind='resume' ORDER BY id DESC",
                            (task_id,)):
        matches = [e for e in json.loads(event[0]).get("jobs", []) if e.get("request_id") == request_id]
        if matches:
            if len(matches) != 1:
                return False
            try:
                t3.validate_status(matches[0], "completed")
                t3.validate_access(matches[0], details)
                _identities(job, matches[0])
            except ValueError:
                return False
            return True
    return False


def record(registry, task_id, owner, generation, *, request_id, host, status, observed=None,
           summary=None, metrics=None, database=None, adopt=False, structured=False):
    """Bind native identifiers, or explicitly adopt a reconciled completed result."""
    row = life.state(registry.db, task_id)
    life._check_owner(row, owner, generation)
    job, details = _job(registry.db, task_id, request_id)
    policy = life.requirements(registry, task_id).get("routing_v1")
    route = routing.validate_job(registry.db, job, details, policy) if policy else {}
    identities = _identities(job, host)
    t3.validate_status(host, status)
    t3.validate_access(host, details)
    observed = receipts.project(dict(host=host, observed=observed))["observed"]
    if policy and (route.get("fallback_for") or job["role"] in (policy["approval"] or {}).get("roles", [])):
        if not structured:
            raise ValueError("authorized routes require a typed receipt")
        if route.get("fallback_for") and host.get("clientRequestId") != request_id:
            raise ValueError("fallback must identify the new request")
        if status in ("completed", "partial") or route.get("fallback_for") and status != "running":
            routing.exact(identities, route["target"], observed)
    digest = receipts.digest(host, status, observed, summary, metrics, adopt)
    previous = details.get("receipt_v1")
    if status == "running" and previous and previous["structured"] != structured:
        raise ValueError("conflicting T3 launch receipt format")
    if previous and previous["digest"] == digest:
        if job["status"] == "completed" and usage.current_mismatch(registry, job, details.get("metrics", {})):
            raise ValueError("completed agent usage model mismatch")
        with life._live(registry, row) as db:
            if (_job(db, task_id, request_id)[0] != job or previous["generation"] != generation
                    or previous["stored_status"] != job["status"]):
                raise ValueError("stale T3 replay")
            return previous["event"]
    if details.get("repaired_v1") and host.get("status") != details["repaired_v1"]:
        raise ValueError("contradictory repaired T3 settlement")
    if status == "running" and (previous and previous["structured"]
                                or structured and (metrics is not None or summary is not None)):
        raise ValueError("conflicting T3 launch receipt")
    if structured:
        if observed is not None or status == "completed":
            t3.validate_observed(details["launch"]["target"], observed)
        if observed is not None:
            observed = {**observed, "options": t3._options(observed.get("options"))}
    if adopt:
        if status != "completed" or job["status"] != "stopped":
            raise ValueError("missing completed host evidence")
    elif (job["run_id"] != row["run_id"] or job["generation"] != generation
          or job["status"] not in ("dispatch_pending", "running")):
        raise ValueError("no live reservation")
    event = dict(request_id=request_id, status=status, adopt=adopt)
    if status == "running" and observed is not None:
        try:
            t3.validate_observed(details["launch"]["target"], observed)
        except ValueError:
            # Keep the request live until the host confirms termination.
            details["route_mismatch"] = True
            event["problems"] = ["route mismatch"]
        details["running_route"] = observed
    if status != "running":
        details.update(result=status, summary=life._text(summary), observed=observed)
        metrics = usage.with_explicit(details.get("metrics", {}), {} if metrics is None else metrics)
        problems = _check_result(registry, row, job, details, observed, metrics, host)
    tree = [] if details["scope"] and status != "running" else None
    fingerprint = (details["before"]["fingerprint"]
                   if (status == "completed" or host.get("failureKind") == "provider")
                   and not details["scope"] and not problems else None)
    with registry.allocation_lock(), life.guard(
            registry, task_id, owner, generation, kind="agent_result", details=event,
            capture=status != "running", expected_fingerprint=fingerprint, tree=tree) as (db, run):
        from .verification import invalidate, unchanged
        unchanged(db, row)
        if _job(db, task_id, request_id)[0] != job:
            raise ValueError("concurrent receipt transition")
        if status != "running":
            thread = identities.get("thread_id")
            automatic = usage.observations(registry, task_id, extra=[thread] if thread else ())
            if adopt and not _adoptable(registry, task_id, request_id, automatic, thread=thread):
                raise ValueError("missing completed host evidence")
        _bind(registry, job, identities)
        now = time.time()
        if status != "running":
            if tree is not None:
                try:
                    problems.extend(_check_writer(db, Path(row["path"]), job, details, host, tree))
                except (ValueError, OSError):
                    problems.append("changed inputs")
            signal = budgets.progress(metrics, unchanged_writer=details.get("changed_files") == [])
            if signal:
                event["progress"] = details["progress"] = signal
            if signal == "stop":
                problems.append("tool budget exhausted")
            details["problems"] = problems
            if problems:
                status = "failed"
            event.update(status=status, problems=problems)
            # Host partial is terminal. Keep it out of recovery.unresolved, but require disposition.
            source = database if database is not None else automatic
            metrics = usage.measure_child(dict(job, **identities), source, metrics, legacy=database is not None)
            if database is not None and automatic is not None and thread:
                # Manual metering cannot override an authorized host route observation.
                models = usage._models(usage.turns(automatic, thread))
                if models - {job["model"]}:
                    metrics["usageModels"] = sorted(models.union(metrics.get("usageModels", ())))
            if usage.route_mismatch(job["model"], metrics):
                if "route mismatch" not in problems:
                    problems.append("route mismatch")
                event["status"] = status = "failed"
            if "route mismatch" in problems or metrics.get("conflict"):
                metrics.update(conflict=True, usageCoverage="conflict", **dict.fromkeys(usage._FIELDS))
            details["metrics"] = metrics
            event["agent_id"] = job["id"]
            if isinstance(observed, dict) and not problems:
                event["executed_model"] = observed.get("executedModel")
            if route.get("fallback_for"):
                event["fallback_v1"] = dict(request=route["fallback_for"], identities=identities,
                                             observed=observed)
            if details.get("changed_files"):
                event["edit_v1"] = True
            if policy and "fallback" in policy["roles"][job["role"]] and not route.get("fallback_for"):
                proof = routing.failure(job, identities, details, host, tree, structured)
                if proof and len(outstanding(db, task_id)) == 1:
                    event["provider_failure_v1"] = proof
            usage.save(db, job, metrics, max(0, now-job["created_at"]))
            usage.update(registry, task_id, parents_only=True, source=automatic)
            if job["work_item_id"]:
                db.execute("UPDATE work_items SET status=? WHERE id=?",
                           ("completed" if status == "completed" else "blocked", job["work_item_id"]))
        if event.get("problems"):
            invalidate(db, task_id)
        stored_status = "failed" if status == "partial" else status
        if status == "completed" and not details["scope"]:
            event["reviewer_v1"] = reviews.reviewer(dict(job, **identities), details)
        details["receipt_v1"] = dict(digest=digest, generation=generation, structured=structured,
                                     stored_status=stored_status, event=event)
        db.execute("UPDATE agents SET status=?,details=?,updated_at=? WHERE id=?",
                   (stored_status, safe_json(details), now, job["id"]))
        return event


def discard(registry, task_id, owner, generation, *, request_id, reason):
    from .verification import unchanged
    event = {"request_id": request_id, "reason": life._text(reason)}
    row = life.state(registry.db, task_id)
    job, details = _job(registry.db, task_id, request_id)
    tree = fingerprint = None
    if job["role"] == "fixer" and job["work_item_id"]:
        # Disposition acknowledges only the exact scoped delta inspected at record.
        # A restored baseline needs no delta. Never infer one from later edits.
        root = Path(row["path"])
        fingerprint = life.inspect_bound(row)["fingerprint"]
        tree = _tree(root)
        if tree != details["before"]:
            scope = set(_paths(root, details["scope"]))
            before, after = dict(details["before"]), dict(tree)
            delta = {p for p in before.keys() | after.keys() if before.get(p) != after.get(p)}
            changes = [[p, after.get(p)] for p in sorted(delta)]
            if not delta <= scope or changes != details.get("changed_files"):
                raise ValueError("stale or out-of-scope fixer changes")
            event["reconciled"] = changes
    with life.guard(registry, task_id, owner, generation, kind="discard", details=event,
                    expected_fingerprint=fingerprint) as (db, _):
        unchanged(db, row)
        job, details = _job(db, task_id, request_id)
        if job["status"] not in recovery.TERMINAL_JOBS or job["status"] == "completed":
            raise ValueError("cannot discard a live or completed job")
        # A discarded writer cannot supply the evidence its peers were waiting for.
        for peer in _writers(db, job["step_id"], details):
            if peer["status"] == "completed":
                evidence = json.loads(peer["details"])
                evidence["problems"].append("incomplete writer batch")
                db.execute("UPDATE agents SET status='failed',details=? WHERE id=?",
                           (safe_json(evidence), peer["id"]))
                db.execute("UPDATE work_items SET status='blocked' WHERE id=?", (peer["work_item_id"],))
                event.setdefault("invalidated", []).append(peer["id"])
        details["disposition"] = event
        db.execute("UPDATE agents SET details=? WHERE id=?", (safe_json(details), job["id"]))
        if tree is not None:
            _check_settled_batch(db, task_id, root, tree)
        if job["work_item_id"]:
            retry = db.execute("""UPDATE work_items SET status='retry'
                                  WHERE id=? AND accepted_at IS NULL AND status!='accepted'""",
                               (job["work_item_id"],))
            if not retry.rowcount:
                raise ValueError("cannot retry accepted work")
        return event
