"""Fenced T3 intents. Only the caller invokes the host, after reservation."""
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
from sqlite3 import Row
import time
from uuid import uuid4

from . import (batch, budgets, execution, lifecycle as life, patches, receipts, recovery,
               review_packet, review_transport as transport, reviews, routing, settings, t3, usage, workspace)
from .artifacts import plan_id, read_artifact
from .checks import LENSES
from .config import MissingMandatoryChecks
from .privacy import redact, safe_json, sensitive_name
from .registry import active_slots, change_blockers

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
    if outstanding(db, task_id) or change_blockers(db, task_id):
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
    requirements = life.requirements(registry, row["task_id"])
    if (requirements.get("routing_v1", {}).get("review_packet_v1")
            and any(s[0] in REVIEW for s in registry.db.execute(
                "SELECT name FROM steps WHERE task_id=? AND status='in_progress'", (row["task_id"],)))):
        result["review_context_v1"] = review_packet.context(registry, row, requirements)
    return result


def _scope(registry, row, step, role, item_id, files):
    root = Path(row["path"])
    paths = _paths(root, files)
    effects = {}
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
            effects = {key: selected[key] for key in ("resources", "reads") if key in selected}
    elif item_id is not None:
        raise ValueError("unexpected work item")
    if bool(paths) != (role in WRITERS):
        raise ValueError("writers need exact files, read-only roles cannot request edits")
    return paths, effects


def _claimed(db, row, job, details, before):
    if job["status"] in ("dispatch_pending", "running"):
        return True
    if job["status"] != "completed" or details["before"] != before:
        return False
    # The current inputs include packet context only under the frozen packet policy.
    return "review_context_v1" not in before or reviews.authenticated(db, row, job, details)


def _plan_attempt(db, row, prior, lens, before, plan):
    """Claim one lens per plan version, counting only that lens's retries."""
    attempts = dict.fromkeys(PLAN_LENSES, 0)
    claimed = set()
    for job in prior:
        details = json.loads(job["details"])
        key = details.get("lens")
        if key not in attempts or details.get("plan_id") != plan:
            continue
        attempts[key] += 1
        if _claimed(db, row, job, details, before):
            claimed.add(key)
    if lens is None:
        lens = next((key for key in PLAN_LENSES if key not in claimed), None)
    if lens is None or lens in claimed:
        raise ValueError("duplicate plan-review attempt")
    return lens, attempts[lens]


def attempt_history(db, row, step_id, role, item_id, before, *, lens=None, plan=None):
    """Read the same retry scope for advisory guidance and the guarded reservation."""
    prior = db.execute("""SELECT * FROM agents WHERE step_id=? AND role=? AND work_item_id IS ?
                          ORDER BY rowid DESC""", (step_id, role, item_id)).fetchall()
    if role == "plan-review":
        lens, attempts = _plan_attempt(db, row, prior, lens, before, plan)
    else:
        if prior and role != "fixer":
            last = prior[0]
            if _claimed(db, row, last, json.loads(last["details"]), before):
                raise ValueError("duplicate attempt")
        attempts = (db.execute("SELECT attempt FROM work_items WHERE id=?", (item_id,)).fetchone()[0]
                    if item_id else len(prior))
    return prior, lens, attempts


def _host_root(row, host_workspace):
    try:
        host_root = Path(host_workspace)
        if not host_root.is_absolute() or host_root.resolve(strict=True) != Path(row["path"]):
            raise ValueError("T3 host workspace must match the bound checkout root")
    except (TypeError, OSError, RuntimeError) as exc:
        raise ValueError("missing or invalid T3 host workspace") from exc
    return Path(row["path"])


def _insert(db, row, step, info, details, attempts):
    target = details["launch"]["target"]
    db.execute("""INSERT INTO agents(id,task_id,run_id,step_id,work_item_id,request_id,role,provider,
                model,status,attempt,generation,created_at,details)
                VALUES(?,?,?,?,?,?,?,?,?,'dispatch_pending',?,?,?,?)""",
               (info["agent_id"], row["task_id"], row["run_id"], step["id"], info["item_id"],
                info["request_id"], info["role"], target["providerInstanceId"], target["model"],
                attempts+1, row["generation"], time.time(), safe_json(details)))
    if info["item_id"]:
        updated = db.execute("""UPDATE work_items SET attempt=attempt+1,status='running',step_id=?
                                WHERE id=? AND task_id=? AND attempt=?""",
                             (step["id"], info["item_id"], row["task_id"], attempts))
        if not updated.rowcount:
            raise ValueError("stale work item")


def require_implementation(db, step_id, item_id):
    """Only completed planned work or a retry of its scoped repair can be fixed."""
    item = db.execute("""SELECT i.position FROM work_items i JOIN agents a
        ON a.work_item_id=i.id AND a.step_id=i.step_id AND a.attempt=i.attempt
        WHERE i.step_id=? AND i.id=? AND i.accepted_at IS NULL
        AND ((i.status='completed' AND a.status='completed') OR
             (i.status='retry' AND a.role='fixer'
              AND json_extract(a.details,'$.disposition.request_id')=a.request_id))
        AND EXISTS (SELECT 1 FROM agents w WHERE w.step_id=i.step_id AND w.work_item_id=i.id
                    AND w.role='implementer' AND w.status='completed' AND w.attempt<=i.attempt)""",
        (step_id, item_id)).fetchone()
    if not item:
        raise ValueError("planned repair requires a completed prior implementation")
    return item["position"]


def reserve(registry, task_id, owner, generation, *, role, capabilities, host_workspace=None,
            item_id=None, files=(), lens=None, estimate=None, retry_reason=None, fallback_for=None,
            review_context=None, allow_redacted_gaps=False, review_transport=None, expected_review=None):
    from . import verification
    row = life.state(registry.db, task_id)
    _host_root(row, host_workspace)
    step = active(registry.db, task_id)
    name = step["name"]
    if role not in ROLES.get(name, ()) and not (role == "fixer" and name in FIX_STEPS):
        raise ValueError("role not allowed at this step")
    if lens is not None and (role != "plan-review" or lens not in PLAN_LENSES):
        raise ValueError("invalid plan-review lens")
    scope, effects = _scope(registry, row, name, role, item_id, files)
    request = "pipeline:" + uuid4().hex
    requirements = life.requirements(registry, task_id)
    policy = requirements.get("routing_v1") or routing.freeze(row["mode"])
    if (review_context is not None or allow_redacted_gaps) and (
            role not in routing.REVIEWS
            or requirements.get("routing_v1", {}).get("review_packet_v1") is not True):
        raise ValueError("review context requires an authorized packet review")
    if review_transport is not None and (review_transport not in transport.METHODS or role not in routing.REVIEWS
            or requirements.get("routing_v1", {}).get("review_packet_v1") is not True):
        raise ValueError("delivery requires an authorized packet review transport")
    if policy["mode"] != row["mode"]:
        raise ValueError("task mode differs from routing approval")
    target = routing.select(policy, role, fallback_for)
    launch = t3.launch(role, request, capabilities, target=target, parent=policy.get("parent"))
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
    review_tree = [] if review_context is not None or review_transport else None
    with life.guard(registry, task_id, owner, generation, kind="dispatch_pending", details=info,
                    expected_fingerprint=fingerprint, tree=before if scope else review_tree) as (db, run):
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
        execution_policy = requirements.get("execution", {})
        if scope and execution_policy:
            execution.protect([dict(files=scope, **effects)], settings.protected_paths(registry, row))
        limits = _limits(db, row, agent_cost=2 if review_transport == "ready" else 1)
        if review_transport:
            transport.parent_thread(db, row)
        pending = outstanding(db, task_id)
        if not budgets.available(limits["max_parallel"] - len(active_slots(db, task_id))):
            raise ValueError("parallel budget exhausted")
        if change_blockers(db, task_id):
            raise ValueError("disposition required before dispatch")
        if role == "implementer" and row["mode"] != "quick" and execution_policy:
            strategy = execution_policy["strategy"]
            if strategy in ("shared", "isolated"):
                raise ValueError("explicit parallel strategy requires group reservation")
            if strategy == "sequential":
                raise ValueError("sequential policy requires group reservation for the first ready item alone")
            if pending and execution_policy.get("require_isolation"):
                raise ValueError("parallel isolation requires group reservation")
            if pending:
                raise ValueError("cannot join active writers: planned implementation requires group reservation")
            raise ValueError("planned implementation requires group reservation")
        details = dict(scope=scope, before=before, launch=launch, **effects)
        if role == "fixer" and item_id and row["mode"] != "quick":
            position = require_implementation(db, step["id"], item_id)
        # Check the actual reservation snapshot as well as the earlier batch selection.
        if item_id and (group := _check_settled_batch(db, task_id, Path(row["path"]), before)):
            if role != "fixer" or item_id not in {w["work_item_id"] for w in group}:
                raise ValueError("accept completed parallel batch before unrelated dispatch")
            details["fix_group"] = group[0]["group_id"]
            original = execution.for_item(db, task_id, item_id)
            if original and original["mode"] == "isolated":
                # A discarded fixer leaves this member unfinished even if its
                # reconciled edits have since made the parent check green.
                retry = db.execute("""SELECT 1 FROM agents a JOIN work_items i ON a.work_item_id=i.id
                    WHERE a.task_id=? AND i.id=? AND i.status='retry' AND a.attempt=i.attempt
                    AND a.role='fixer' AND a.status!='completed'
                    AND json_extract(a.details,'$.fix_group')=?
                    AND json_extract(a.details,'$.disposition.request_id')=a.request_id""",
                    (task_id, item_id, original["group_id"])).fetchone()
                if not retry:
                    verification.require_repair(registry, row, position)
        if role == "implementer" and capabilities.get("canAttributeChangedFiles") is True:
            details["writer_group"] = agent_id
        for job in pending:
            if job["status"] not in ("running", "dispatch_pending"):
                raise ValueError("disposition required before dispatch")
            if scope or job["role"] in WRITERS:
                if role != "implementer" or job["role"] != role or job["work_item_id"] == item_id:
                    raise ValueError("concurrent writer conflict")
                peer = json.loads(job["details"])
                if "execution_group_v1" in peer or db.execute("""
                        SELECT 1 FROM events WHERE task_id=? AND kind='dispatch_pending'
                        AND json_extract(details,'$.request_id')=?
                        AND json_extract(details,'$.execution_group_v1') IS NOT NULL""",
                        (task_id, job["request_id"])).fetchone():
                    raise ValueError("cannot join a reserved execution group")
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
        prior, lens, attempts = attempt_history(db, row, step["id"], role, item_id, before, lens=lens, plan=plan)
        if role == "plan-review":
            info.update(lens=lens, plan_id=plan)
            details.update(lens=lens, plan_id=plan)
        retry, failures = budgets.review_retry(db, requirements, role, prior, details, attempts)
        if expected_review is not None and expected_review != (step["id"], before, (retry or {}).get("request_id")):
            raise ValueError("review selection changed, refresh review-next")
        capped = any(limits.get(k) is not None for k in life.TOKEN_LIMITS)
        source = usage.observations(registry, task_id) if capped or fallback_for else None
        routing.authorize(db, row, prior, details, info, step["id"], fallback_for, pending, policy, source)
        if retry is not None and not retry["allowed"]:
            raise ValueError("review retry budget exhausted" + (f" for {retry['cause']}" if "cause" in retry else ""))
        if retry is None and not budgets.retry_allowed(attempts, limits["max_retries"]):
            raise ValueError("retry budget exhausted")
        if capped:
            usage.update(registry, task_id, source=source)
        details["reservation_v1"] = budgets.reserve(db, task_id, estimate)
        info["reservation"] = details["reservation_v1"]
        if role in routing.REVIEWS and "review_context_v1" in before:
            review_packet.prepare(registry, row, step, details, info, requirements, prior,
                                  ranges=review_context, tree=review_tree,
                                  allow_redacted_gaps=allow_redacted_gaps, transport=review_transport,
                                  reinforce_reply=bool(retry and retry.get("strategy")
                                                       and retry.get("cause") == "invalid_reply"))
            if review_tree is not None and inputs(registry, row) != before:
                raise ValueError("review inputs changed during context capture")
        if retry is None:
            budgets.backoff(db, step["id"], role, item_id, details, retry_reason)
        else:
            budgets.review_backoff(db, retry, failures, details, retry_reason)
        if not scope:
            info["review_request_v1"] = reviews.request_digest(step["id"], role, details)
        if "retry_reason" in details:
            info["retry_reason"] = details["retry_reason"]
        _insert(db, row, step, info, details, attempts)
        if scope:
            verification.invalidate(db, task_id)
        result = dict(**info, launch=launch, attempt=attempts+1, access="scoped-write" if scope else "read-only")
        if review_transport == "ready":
            result["review_setup"] = transport.setup_request(launch, role, lens)
        return result


def _group_plan(registry, row, current, tree, capabilities, host_workspace, estimate, retry_reason,
                worktree, source):
    from . import verification, workflow

    db, task_id = registry.db, row["task_id"]
    root = _host_root(row, host_workspace)
    step = active(db, task_id)
    if step["name"] != "4" or row["mode"] == "quick":
        raise ValueError("group reservation requires planned step 4 work")
    requirements = life.requirements(registry, task_id)
    policy = requirements.get("execution")
    if not policy:
        raise ValueError("legacy task requires strict single dispatch")
    require_idle(db, task_id)
    verification.no_check(db, row["run_id"])
    if _check_settled_batch(db, task_id, root, tree):
        raise ValueError("accept completed parallel batch before unrelated dispatch")
    routes = requirements["routing_v1"]
    if routes["mode"] != row["mode"]:
        raise ValueError("task mode differs from routing approval")
    t3.validate_parent(capabilities, expected=routes.get("parent"))
    target = t3._bind(t3._route(routing.select(routes, "implementer", None)), capabilities)
    items = db.execute("SELECT * FROM work_items WHERE task_id=? ORDER BY position", (task_id,)).fetchall()
    text = workflow._approved_plan(registry, row)
    plan = batch.planned(root, text, batch.accepted_positions(items))
    budget = budgets.group_capacity(db, row, estimate, source=source)
    candidate = isinstance(worktree, dict) and ("probe" in worktree or policy["strategy"] == "isolated")
    choice = execution.select(policy, plan, items, budget,
                              attributed=capabilities.get("canAttributeChangedFiles") is True,
                              isolated=candidate and not current["dirty"])
    if choice["mode"] == "isolated":
        worktree = patches.confirmation(registry, row, capabilities, current, worktree)
        patches.clean_base(current)
    execution.protect(choice["members"], settings.protected_paths(registry, row))
    if choice["collective"]:
        choice["attribution"] = "Individual authorship unproven. Writes within another member's scope cannot be detected."
    choice["require_changed_files"] = capabilities.get("canAttributeChangedFiles") is True
    for member in choice["members"]:
        scope = _paths(root, member["files"])
        _, _, attempts = attempt_history(db, row, step["id"], "implementer", member["item_id"], tree)
        if not budgets.retry_allowed(attempts, budget["limits"]["max_retries"]):
            raise ValueError("retry budget exhausted")
        details = dict(before=tree, scope=scope)
        budgets.backoff(db, step["id"], "implementer", member["item_id"], details, retry_reason)
        if "retry_reason" in details:
            member["retry_reason"] = details["retry_reason"]
    baseline = {k: current[k] for k in ("head", "fingerprint", "dirty")}
    result = dict(**choice, task_id=task_id, generation=row["generation"], run_id=row["run_id"],
                  step_id=step["id"], plan_id=plan_id(registry, row), plan_digest=hashlib.sha256(text.encode()).hexdigest(),
                  baseline=baseline, budget=budget, policy=policy, target=target,
                  worktree=worktree if choice["mode"] == "isolated" else None)
    if redact(result) != result or redact(tree) != tree:
        raise ValueError("unsafe group metadata")
    return result


def _group_source(registry, row):
    limits = life.budget_limits(row["details"]["budgets"])
    if any(limits.get(k) is not None for k in life.TOKEN_LIMITS):
        return usage.observations(registry, row["task_id"])


def preview_group(registry, task_id, *, capabilities, host_workspace, estimate=None,
                  retry_reason=None, worktree=None):
    """Read-only decision. Supply the same per-writer estimate and host evidence at reservation."""
    row = life.state(registry.db, task_id)
    tree = []
    current = life.inspect_bound(row, tree=tree)
    return _group_plan(registry, row, current, tree, capabilities, host_workspace, estimate,
                       retry_reason, worktree, _group_source(registry, row))


def reserve_group(registry, task_id, owner, generation, *, preview, capabilities, host_workspace,
                  estimate=None, retry_reason=None, worktree=None):
    """Commit one closed group and all individual route intents before any T3 launch."""
    from . import verification

    row = life.state(registry.db, task_id)
    life._check_owner(row, owner, generation)
    tree = []
    current = life.inspect_bound(row, tree=tree)
    source = _group_source(registry, row)
    group_id = uuid4().hex
    event = dict(group_id=group_id, submission_protocol=1)
    requests = []
    with life.guard(registry, task_id, owner, generation, kind="execution_group_v1", details=event,
                    expected_fingerprint=current["fingerprint"]) as (db, run):
        verification.unchanged(db, row)
        decision = _group_plan(registry, row, current, tree, capabilities, host_workspace,
                               estimate, retry_reason, worktree, source)
        if settings.layers_digest(decision) != settings.layers_digest(preview):
            raise ValueError("stale execution preview")
        event.update(decision)
        if source is not None:
            usage.update(registry, task_id, source=source)
        routes = life.requirements(registry, task_id)["routing_v1"]
        step = active(db, task_id)
        for member in event["members"]:
            request = "pipeline:" + uuid4().hex
            member.update(request_id=request, agent_id=uuid4().hex)
            launch = t3.launch("implementer", request, capabilities, target=event["target"],
                               isolation="worktree" if event["mode"] == "isolated" else "shared")
            details = dict(scope=member["files"], before=tree, launch=launch, execution_group_v1=group_id)
            if len(event["members"]) > 1:
                details["writer_group"] = group_id
            info = dict(request_id=request, agent_id=member["agent_id"], role="implementer",
                        item_id=member["item_id"], files=member["files"], execution_group_v1=group_id)
            if "retry_reason" in member:
                info["retry_reason"] = details["retry_reason"] = member["retry_reason"]
            routing.authorize(db, row, (), details, info, step["id"], None, (), routes, source)
            info["reservation"] = details["reservation_v1"] = budgets.reserve(db, task_id, estimate)
            if info["reservation"] != event["budget"]["reservation"]:
                raise ValueError("stale group budget")
            _insert(db, row, step, info, details, member["attempt"] - 1)
            registry.event(task_id, "dispatch_pending", info, run_id=run, db=db)
            requests.append(dict(**info, attempt=member["attempt"], launch=launch, access="scoped-write"))
        verification.invalidate(db, task_id)
    return dict(**event, requests=requests)


def submission_state(db, task_id, group_id):
    """A durable send intent without a host acknowledgement is ambiguous, even after a crash."""
    result = {}
    group = execution.group(db, task_id, group_id)
    for member in group["members"]:
        request = member["request_id"]
        job = db.execute("SELECT status,t3_task_id FROM agents WHERE task_id=? AND request_id=?",
                         (task_id, request)).fetchone()
        if not job:
            raise ValueError("missing reserved writer")
        if job["status"] != "dispatch_pending":
            state = job["status"]
        elif group.get("submission_protocol") != 1 or job["t3_task_id"] or db.execute("""SELECT 1 FROM events WHERE task_id=?
                AND kind='submission_started_v1' AND json_extract(details,'$.request_id')=?""",
                (task_id, request)).fetchone():
            state = "ambiguous"
        else:
            state = "unsent"
        result[request] = state
    return result


def begin_submission(registry, task_id, owner, generation, *, group_id, request_id):
    """Claim exactly one async host call. Never call T3 while holding the fence."""
    row = life.state(registry.db, task_id)
    life._check_owner(row, owner, generation)
    with life._live(registry, row) as db:
        group = execution.group(db, task_id, group_id)
        states = submission_state(db, task_id, group_id)
        if (group["generation"] != generation or group["run_id"] != row["run_id"]
                or states.get(request_id) != "unsent" or "ambiguous" in states.values()
                or any(s not in ("unsent", "running", "completed") for s in states.values())):
            raise ValueError("stale, ambiguous or already submitted group")
        job, details = _job(db, task_id, request_id)
        routing.validate_job(db, job, details, life.requirements(registry, task_id)["routing_v1"])
        if (details.get("execution_group_v1") != group_id or details["launch"]["mode"] != "async"
                or job["generation"] != generation or job["run_id"] != row["run_id"]):
            raise ValueError("invalid group submission")
        config = settings.checked_config(registry, row)
        execution.protect(group["members"], settings.resolved_protected_paths(Path(row["path"]), config))
        if group["mode"] == "isolated":
            evidence = group["worktree"]
            if (not evidence.get("parent") or details["launch"]["isolation"] != "worktree"
                    or evidence["config"] != config["digest"]
                    or patches.clean_base(life.inspect_bound(row)) != group["baseline"]):
                raise ValueError("missing native support or changed isolated base")
        elif all(s == "unsent" for s in states.values()):
            if life.bound_proof(row)["fingerprint"] != group["baseline"]["fingerprint"]:
                raise ValueError("changed group baseline")
        event = dict(group_id=group_id, request_id=request_id)
        life._record(registry, db, row, "submission_started_v1", event)
        return dict(**event, files=details["scope"], launch=details["launch"], item_id=job["work_item_id"])


def _group_dispatch(db, job, details):
    """Return the journal boundary for a group member or its directly reserved repair."""
    task, request = job["task_id"], job["request_id"]
    if job["role"] == "fixer":
        # Legacy parallel batches also set fix_group. Only the implementation
        # journal establishes membership, even if the repair loses its marker.
        group = execution.for_item(db, task, job["work_item_id"])
        if not group:
            return None
        reserved, intent = routing._event(db, task, "dispatch_pending", request)
        members = [m for m in group["members"] if m["item_id"] == job["work_item_id"]]
        if (details.get("fix_group") != group["group_id"] or group["step_id"] != job["step_id"]
                or intent.get("role") != "fixer" or intent.get("agent_id") != job["id"]
                or intent.get("item_id") != job["work_item_id"] or intent.get("files") != details["scope"]
                or len(members) != 1 or members[0]["attempt"] >= job["attempt"]
                or not set(details["scope"]) <= set(members[0]["files"])):
            raise ValueError("changed repair group binding")
        return reserved
    reserved, intent = routing._event(db, task, "dispatch_pending", request)
    key = intent.get("execution_group_v1")
    if key != details.get("execution_group_v1"):
        raise ValueError("changed execution group binding")
    if not key:
        return None
    group = execution.group(db, task, key)
    members = [m for m in group["members"] if m["request_id"] == request]
    starts = db.execute("""SELECT id,run_id,generation,details FROM events
        WHERE task_id=? AND kind='submission_started_v1' AND json_extract(details,'$.request_id')=?""",
        (task, request)).fetchall()
    if (group.get("submission_protocol") != 1 or group["task_id"] != task
            or any(group[k] != job[k] for k in ("step_id", "run_id", "generation"))
            or len(members) != 1 or members[0]["agent_id"] != job["id"]
            or members[0]["item_id"] != job["work_item_id"] or members[0]["attempt"] != job["attempt"]
            or members[0]["files"] != details["scope"] or job["role"] != "implementer"
            or len(starts) != 1 or starts[0]["id"] <= reserved
            or any(starts[0][k] != job[k] for k in ("run_id", "generation"))
            or json.loads(starts[0]["details"]) != dict(group_id=key, request_id=request)):
        raise ValueError("missing or inconsistent group submission")
    return starts[0]["id"]


def group_completion(db, job, details):
    """Recheck the native result against the journal before reusing group credit."""
    sent = _group_dispatch(db, job, details)
    end, event = routing._event(db, job["task_id"], "agent_result", job["request_id"])
    receipt = details.get("receipt_v1", {})
    record = details.get("settlement_v1")
    executed = t3.validate_observed(details["launch"]["target"], details.get("observed"))
    if (not sent or sent >= end or job["status"] != "completed" or details.get("result") != "completed"
            or details.get("problems") != [] or "disposition" in details
            or receipt.get("structured") is not True or receipt.get("settle") is not True
            or receipt.get("event") != event or event.get("agent_id") != job["id"]
            or event.get("status") != "completed" or event.get("host_status") != "completed"
            or not executed or event.get("executed_model") != executed
            or not usage._completed_settlement(job, record) or event.get("settlement_v1") != record):
        raise ValueError("missing or inconsistent native group completion")
    return event


def submit_group(registry, task_id, owner, generation, *, group_id, submit):
    """Parent adapter. Submit native async calls only, then return for independent settlement.

    On any exception consult submission_state. Resolve ambiguous requests via
    native evidence, never by sending them a second time.
    """
    group = execution.group(registry.db, task_id, group_id)
    results = []
    for member in group["members"]:
        request_id = member["request_id"]
        request = begin_submission(registry, task_id, owner, generation,
                                   group_id=group_id, request_id=request_id)
        reply = receipts.project(submit(request))
        results.append(record(registry, task_id, owner, generation, request_id=request_id,
                              status="running", structured=True, **reply))
    return results


def _job(db, task_id, request_id, *, replay_digest=None):
    job = db.execute("SELECT * FROM agents WHERE task_id=? AND request_id=?", (task_id, request_id)).fetchone()
    details = json.loads(job["details"]) if job else {}
    receipt = details.get("receipt_v1", {})
    # Only an inline discard belongs to the receipt. Manual disposition closes replay.
    replay = (replay_digest is not None and receipt.get("digest") == replay_digest
              and receipt["structured"] and receipt["event"].get("disposition") == details.get("disposition"))
    if not job or job["step_id"] != active(db, task_id)["id"] or ("disposition" in details and not replay):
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

    Include later writers even if accepted first. Keep closed groups together,
    including singletons. A planned direct writer with an unfinished repair
    also needs a fixer before a new group can claim the item.
    """
    writers = db.execute("""WITH pending AS (
        SELECT coalesce(json_extract(a.details,'$.writer_group'),
                        json_extract(a.details,'$.execution_group_v1'),a.id) AS group_id,
               min(a.rowid) AS first_writer, count(*) AS size
        FROM agents a JOIN work_items i ON i.id=a.work_item_id
        WHERE a.task_id=? GROUP BY group_id
        HAVING min(a.status IS 'completed') AND count(i.accepted_at)<count(*))
        SELECT a.work_item_id,a.details,p.group_id FROM agents a LEFT JOIN pending p
        ON (p.size>1 AND json_extract(a.details,'$.writer_group')=p.group_id)
        OR json_extract(a.details,'$.execution_group_v1')=p.group_id
        OR (a.id=p.group_id AND a.role='implementer' AND EXISTS (
            SELECT 1 FROM work_items i JOIN tasks t ON t.id=i.task_id
            WHERE i.id=a.work_item_id AND i.status='retry' AND t.mode!='quick'
            AND json_extract(t.details,'$.execution') IS NOT NULL))
        WHERE a.task_id=? AND a.work_item_id IS NOT NULL
        AND (a.status='completed' OR json_extract(a.details,'$.disposition.reconciled') IS NOT NULL)
        AND a.rowid >= (SELECT min(first_writer) FROM pending)
        ORDER BY a.rowid""", (task_id, task_id)).fetchall()
    if not writers:
        return []
    expected = dict(json.loads(writers[0]["details"])["before"])
    replayed = set()
    for writer in writers:
        details = json.loads(writer["details"])
        group_id = details.get("execution_group_v1")
        if group_id:
            if group_id in replayed:
                continue
            replayed.add(group_id)
            group = execution.group(db, task_id, group_id)
            if dict(details["before"]) != expected:
                raise ValueError("missing or inconsistent settled group evidence")
            if group["mode"] == "isolated":
                from .integration import result
                changes = result(db, task_id, group_id)["group_result_v1"]["delta"]
            else:
                records = db.execute("""SELECT details FROM events WHERE task_id=? AND kind='agent_result'
                    AND json_extract(details,'$.group_result_v1.group_id')=?
                    AND json_extract(details,'$.status')='completed'""", (task_id, group_id)).fetchall()
                if len(records) != 1:
                    raise ValueError("missing or inconsistent settled group evidence")
                changes = json.loads(records[0][0])["group_result_v1"]["delta"]
        else:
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


def _check_group_writer(db, root, job, details, host, tree, group):
    """Only the last settlement can attest the shared tree. Earlier receipts
    may constrain it with native attribution but never establish authorship by scope.
    """
    members = {m["agent_id"]: m for m in group["members"]}
    member = members.get(job["id"])
    if (not member or member["request_id"] != job["request_id"] or member["files"] != details["scope"]
            or group["step_id"] != job["step_id"] or group["group_id"] != details.get("execution_group_v1")
            or len(members) > 1 and details.get("writer_group") != group["group_id"]):
        return ["changed group membership"]
    scope = set(_paths(root, member["files"]))
    delta = execution.delta(details["before"], tree)
    if "changedFiles" in host or group.get("require_changed_files") or (
            group["mode"] == "shared" and not group["collective"]):
        changed = host.get("changedFiles")
        local = [entry for entry in delta if entry[0] in scope]
        if not isinstance(changed, list) or _paths(root, changed) != [p for p, _ in local]:
            return ["invalid host file attribution"]
        if "changed_files" in details and details["changed_files"] != local:
            return ["changed writer evidence"]
        details["changed_files"] = local
    peers = [p for p in _writers(db, job["step_id"], details) if p["id"] != job["id"]]
    if {p["id"] for p in peers} != members.keys() - {job["id"]}:
        return ["changed group membership"]
    if any(json.loads(p["details"]).get("disposition") for p in peers):
        return ["incomplete writer batch"]
    if any(p["status"] in ("dispatch_pending", "running", "stopped") for p in peers):
        return []
    allowed = set()
    for spec in members.values():
        allowed.update(_paths(root, spec["files"]))
    if any(name not in allowed for name, _ in delta):
        return ["outside scope"]
    for peer in peers:
        evidence = json.loads(peer["details"])
        if peer["status"] != "completed":
            return ["incomplete writer batch"]
        paths = members[peer["id"]]["files"]
        if "changed_files" in evidence and evidence["changed_files"] != [d for d in delta if d[0] in paths]:
            return ["changed peer evidence"]
    details["group_result_v1"] = dict(group_id=group["group_id"], collective=group["collective"], delta=delta)
    return []


def _check_writer(db, root, job, details, host, tree):
    if details["launch"].get("isolation") == "worktree":
        if tree != details["before"]:
            return ["changed isolated parent"]
        if details.get("result") == "completed" and not details.get("individual_patch_v1"):
            return ["isolated patch evidence required"]
        return []
    if details.get("execution_group_v1"):
        group = execution.group(db, job["task_id"], details["execution_group_v1"])
        return _check_group_writer(db, root, job, details, host, tree, group)
    scope = set(_paths(root, details["scope"]))
    before, after = dict(details["before"]), dict(tree)
    delta = {p for p in before.keys() | after.keys() if before.get(p) != after.get(p)}
    writers = _writers(db, job["step_id"], details)
    if len(writers) > 1 or "changedFiles" in host:
        changed = host.get("changedFiles")
        if not isinstance(changed, list) or set(_paths(root, changed)) != delta & scope:
            return ["invalid host file attribution"]
    changes = [[p, after.get(p)] for p in sorted(delta & scope)]
    if "changed_files" in details and details["changed_files"] != changes:
        return ["changed writer evidence"]
    details["changed_files"] = changes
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


def _check_result(registry, row, job, details, observed, metrics, host, settle):
    problems = []
    try:
        if details.get("route_mismatch"):
            raise ValueError("earlier observed route mismatch")
        if observed is not None or (not settle and details["result"] == "completed"):
            t3.validate_observed(details["launch"]["target"], observed)
        if usage.route_mismatch(job["model"], metrics, provider=job["provider"], details=details):
            raise ValueError("usage model mismatch")
    except ValueError:
        problems.append("route mismatch")
    try:
        if not details["scope"]:
            if host.get("changedFiles", []) != []:
                raise ValueError("read-only T3 host reported changes")
            t3.validate_inputs(details["before"], inputs(registry, row))
            if details.get("review_packet_v1") and details["result"] == "completed":
                from . import verification
                proof = {k: details["before"][k] for k in ("head", "fingerprint", "config")}
                proof.update(task_id=row["task_id"], run_id=row["run_id"])
                if details["before"]["review_context_v1"]["check"]:
                    verification.require_green(registry, proof)
                if job["role"] != "plan-review":
                    verification.require_index(registry, active(registry.db, row["task_id"]), proof)
    except (ValueError, OSError):
        problems.append("changed inputs")
    return problems


def _adoptable(registry, task_id, request_id, source, *, thread=None, incoming=None):
    db = registry.db
    job = db.execute("SELECT * FROM agents WHERE task_id=? AND request_id=?", (task_id, request_id)).fetchone()
    if not job or job["status"] != "stopped":
        return False
    details = json.loads(job["details"])
    grouped = None
    if details.get("execution_group_v1") or job["role"] == "fixer" and job["work_item_id"]:
        try:
            grouped = _group_dispatch(db, job, details)
        except ValueError:
            return False
    if grouped:
        # Once any original member is discarded, a later adoption would
        # leave an invalid group with a completed, undiscardable writer.
        if key := details.get("execution_group_v1"):
            members = execution.group(db, task_id, key)["members"]
            requests = safe_json([m["request_id"] for m in members])
            remaining = db.execute("""SELECT count(*) FROM agents WHERE task_id=?
                AND request_id IN (SELECT value FROM json_each(?))
                AND json_extract(details,'$.disposition') IS NULL""", (task_id, requests)).fetchone()[0]
            if remaining != len(members):
                return False
        record = details.get("settlement_v1")
        if (not usage._completed_settlement(job, record)
                or incoming is not None and incoming["settlement_v1"]["identities"] != record["identities"]):
            return False
    if grouped and details["launch"]["isolation"] == "worktree":
        if not details.get("patch_start_v1"):
            return False
    if grouped and details["launch"]["isolation"] == "shared":
        if _recovered_tree(db, task_id, request_id) != life.bound_proof(life.state(db, task_id))["fingerprint"]:
            return False
    if not details.get("scope"):
        before = details.get("before", {})
        if "run_id" in before or "generation" in before:
            current = life.state(db, task_id)
            if any(before.get(k) != current[k] for k in ("run_id", "generation")):
                return False
    candidate = dict(job, thread_id=job["thread_id"] or thread)
    if details.get("problems") or details.get("route_mismatch"):
        return False
    metrics = details.get("metrics", {})
    pending = usage.current_mismatch(registry, candidate, metrics, source=source)
    if pending:
        # Guidance may offer adoption while execution is pending. Both adoption
        # fences must resolve the entire saved and live projection with the receipt.
        merged = usage.measure_child(candidate, source, incoming["metrics"] if incoming else metrics)
        if merged.get("conflict") or not usage.pending_alias(candidate, details, merged.get("usageModels", ())):
            return False
        if incoming is not None:
            record = details["settlement_v1"]
            submitted = incoming["settlement_v1"]
            if (not submitted or submitted["identities"] != record["identities"]
                    or usage.route_mismatch(job["model"], merged, provider=job["provider"], details=incoming)
                    or any(record.get(k) is not None and submitted.get(k) not in (None, record[k])
                           for k in ("started", "ended"))):
                return False
    for event in db.execute("SELECT details FROM events WHERE task_id=? AND kind='resume' ORDER BY id DESC",
                            (task_id,)):
        matches = [e for e in json.loads(event[0]).get("jobs", []) if e.get("request_id") == request_id]
        if matches:
            if len(matches) != 1 or (pending or grouped) and matches[0].get("settlement_v1") != details["settlement_v1"]:
                return False
            try:
                t3.validate_status(matches[0], "completed")
                t3.validate_access(matches[0], details)
                _identities(job, matches[0])
            except ValueError:
                return False
            return True
    return False


def _recovered_tree(db, task_id, request_id):
    row = db.execute("""SELECT c.fingerprint FROM checkpoints c, json_each(c.details,'$.jobs') j
        WHERE c.task_id=? AND c.status='resume' AND json_extract(j.value,'$.request_id')=?
        ORDER BY c.rowid DESC LIMIT 1""", (task_id, request_id)).fetchone()
    return row[0] if row else None


def _unique_checkout(db, task_id, path, branch):
    if not isinstance(path, str) or not isinstance(branch, str):
        raise ValueError("missing native checkout binding")
    if db.execute("""SELECT 1 FROM events WHERE task_id=? AND kind='agent_result'
            AND (json_extract(details,'$.patch_start_v1.binding.path')=?
              OR json_extract(details,'$.patch_start_v1.binding.branch')=?)""",
                  (task_id, path, branch)).fetchone():
        raise ValueError("reused native child checkout")


def request_cancel(registry, task_id, owner, generation, *, request_id, host):
    """Journal task_cancel acknowledgement. It is neither a result nor a slot release."""
    row = life.state(registry.db, task_id)
    life._check_owner(row, owner, generation)
    host = receipts.project(host)["host"]
    with registry.allocation_lock(), life._live(registry, row) as db:
        job, details = _job(db, task_id, request_id)
        values = _identities(job, host)
        if (host.get("status") != "cancel_requested" or job["run_id"] != row["run_id"]
                or job["generation"] != generation or job["status"] not in ("dispatch_pending", "running")
                or not job["t3_task_id"] and not receipts.complete(job, host, values)):
            raise ValueError("expected cancellation request for a live T3 child")
        event = dict(request_id=request_id, agent_id=job["id"], taskId=values["t3_task_id"])
        if details.get("cancel_requested_v1") == event:
            return event
        _bind(registry, job, values)
        details["cancel_requested_v1"] = event
        db.execute("UPDATE agents SET details=?,updated_at=? WHERE id=?",
                   (safe_json(details), time.time(), job["id"]))
        life._record(registry, db, row, "cancel_requested", event)
        return event


def stopped_review(job, details, host):
    return (host.get("status") in ("cancelled", "interrupted") and details.get("scope") == []
            and any(job["role"] in roles for roles in REVIEW.values()))


def _permission_request(registry, row, request_id, host):
    """Require parent task_cancel. Only its real acknowledgement can mark cancel_requested."""
    task = row["task_id"]
    with registry.allocation_lock(), life._live(registry, row) as db:
        job, details = _job(db, task, request_id)
        values = _identities(job, host)
        t3.validate_status(host, "running")
        if (job["role"] not in routing.REVIEWS or details.get("scope") != []
                or job["run_id"] != row["run_id"] or job["generation"] != row["generation"]
                or job["status"] not in ("dispatch_pending", "running")
                or not job["t3_task_id"] and not receipts.complete(job, host, values)):
            raise ValueError("expected a live T3 review permission request")
        event = dict(request_id=request_id, taskId=values["t3_task_id"], agent_id=job["id"],
                     next_action="task_cancel")
        if details.get("review_permission_v1") == event:
            return event
        _bind(registry, job, values)
        details["review_permission_v1"] = event
        db.execute("UPDATE agents SET details=?,updated_at=? WHERE id=?",
                   (safe_json(details), time.time(), job["id"]))
        life._record(registry, db, row, "review_permission_v1", event)
        return event


@dataclass(frozen=True)
class _Receipt:
    """Validated bindings and the pending job details shared by receipt checks."""
    job: Row
    details: dict
    host: dict
    identities: dict
    observed: dict | None
    structured: bool
    complete: bool


def _assess_review(db, receipt, metrics, reported, event, *, native, distinguish_invalid=False):
    job, details, host = receipt.job, receipt.details, receipt.host
    outcome = None
    packet = details.get("review_packet_v1")
    if packet:
        executed = (receipt.observed or {}).get("executedModel")
        if packet.get("transport_v2"):
            proof = transport.settle(db, job, details, host, reported, native=native)
            reads = proof["reads"] if proof is not None else None
            if proof is not None:
                event["review_transport_v2"] = proof
        else:
            reads = review_packet.transport(db, job, details, host, reported, native=native)
        outcome = review_packet.assess(packet, details["summary"], reads=reads,
                                       distinguish_invalid=distinguish_invalid)
        if details["result"] == "partial" or not receipt.complete or not executed:
            outcome["complete"] = False
        if reads is None and distinguish_invalid:
            event["review_delivery_failed_v1"] = True
        if reads is None and packet.get("transport_v2"):
            outcome.update(complete=False, violation="delivery")
        elif reads is None or any((metrics.get(k) or 0) != reads for k in ("tools", "toolsWithoutEdits")):
            outcome.update(complete=False, violation="tool use")
        elif reads:
            outcome["delivery_reads"] = reads
    if (details.get("review_permission_v1") or details.get("cancel_requested_v1")
            or host.get("permissionWaits", []) != []):
        return dict(complete=False, missing=[], violation="permission request or cancellation")
    return outcome


def _attest_isolated(registry, row, receipt, event, problems, incoming):
    """Reject known conflicts before publishing artifacts or executing child checks.

    The final receipt fence repeats the identity and adoption checks.
    """
    job, details, host = receipt.job, receipt.details, receipt.host
    task_id, running = row["task_id"], event["status"] == "running"
    receipts.unique(registry, job, receipt.identities)
    if running:
        checkout = host.get("checkout", {}).get("thread", {})
        _unique_checkout(registry.db, task_id, checkout.get("worktreePath"), checkout.get("branch"))
    if event["adopt"]:
        thread = receipt.identities["thread_id"]
        source = usage.observations(registry, task_id, extra=[thread])
        if not _adoptable(registry, task_id, event["request_id"], source, thread=thread, incoming=incoming):
            raise ValueError("missing completed host evidence")
    kind = "patch_start_v1" if running else "individual_patch_v1"
    try:
        evidence = patches.attest(registry, row, job, details, host, receipt.observed, running)
    except (OSError, ValueError) as exc:
        if running:
            raise
        problems.append("isolated patch rejected")
        # Exception messages may contain paths, command output or private data.
        if isinstance(exc, patches.PatchChecksFailed):
            event["patch_rejection_v1"] = "checks_failed"
        elif isinstance(exc, workspace.WorkspaceDrift):
            event["patch_rejection_v1"] = "workspace_drift"
        else:
            event["patch_rejection_v1"] = "invalid_evidence"
        return
    event[kind] = details[kind] = evidence
    if not running:
        event["edit_v1"] = True


def record(registry, task_id, owner, generation, *, request_id, host, status=None, observed=None,
           summary=None, metrics=None, database=None, adopt=False, structured=False, settle=False):
    """Use native settlement when status is omitted, or settle=True for partial output.

    Explicit legacy result submissions retain their original validation and retry semantics.
    """
    if not isinstance(host, dict):
        raise ValueError("missing T3 host receipt")
    if "checkout" in host:
        host = dict(host, checkout=t3.checkout(host["checkout"]))
    if status in (None, "cancel_requested") and not adopt and host.get("status") == "cancel_requested":
        return request_cancel(registry, task_id, owner, generation, request_id=request_id, host=host)
    row = life.state(registry.db, task_id)
    life._check_owner(row, owner, generation)
    if (status in (None, "running") and not adopt and host.get("status") in (None, "running", "waiting")
            and (host.get("hasPendingApproval") is True or host.get("pendingApproval") is not None)
            and _job(registry.db, task_id, request_id)[0]["role"] in routing.REVIEWS):
        return _permission_request(registry, row, request_id, host)
    if status is None:
        status = t3.terminal_result(host)
        settle = True
    observed = receipts.project(dict(host=host, observed=observed))["observed"]
    digest = receipts.digest(host, status, observed, summary, metrics, adopt)
    replay_digest = digest if structured or settle or status != "running" else None
    job, details = _job(registry.db, task_id, request_id, replay_digest=replay_digest)
    if status != "running" and (details.get("cancel_requested_v1") or details.get("review_permission_v1")):
        settle = True
    if settle:
        if status == "running":
            raise ValueError("expected a native terminal receipt")
        structured = True
    requirements = life.requirements(registry, task_id)
    policy = requirements.get("routing_v1")
    route = routing.validate_job(registry.db, job, details, policy) if policy else {}
    identities = _identities(job, host)
    t3.validate_status(host, status)
    complete = receipts.complete(job, host, identities)
    scoped = (policy and job["role"] == "external-review"
              and details.get("review_packet_v1", {}).get("delivery_v1") == "t3_thread_read")
    proved = bool(policy and job["role"] in routing.REVIEWS
                  and details.get("review_packet_v1", {}).get("transport_v2") in transport.METHODS)
    if "reviewDelivery" in host and not (scoped and structured and complete and status == "running" and not adopt):
        raise ValueError("expected a typed external review launch")
    if "reviewActivity" in host and not (scoped and settle and status in ("completed", "partial") and not adopt):
        raise ValueError("expected a native external review settlement")
    if "reviewDeliveryV2" in host and not (proved and structured and complete and status == "running" and not adopt):
        raise ValueError("expected a typed review transport launch")
    if proved and status == "running" and "reviewDeliveryV2" not in host:
        raise ValueError("verified review launch requires review-ingest --phase running")
    if "reviewActivityV2" in host and not (proved and settle and status in ("completed", "partial") and not adopt):
        raise ValueError("expected a native review transport settlement")
    isolated = details["launch"].get("isolation") == "worktree"
    sent = (_group_dispatch(registry.db, job, details)
            if policy and job["role"] in ("implementer", "fixer") and job["work_item_id"] else None)
    if sent and (not structured or status != "running" and not settle):
        raise ValueError("group writers require typed native launch and settlement")
    if isolated and (not complete or not structured or status != "running" and not settle):
        raise ValueError("isolated writers require typed native launch and settlement")
    if settle and not complete:
        raise ValueError("incomplete T3 settlement identities")
    review_stop = structured and complete and stopped_review(job, details, host)
    # A confirmed stop releases the slot. Reported edits still block disposition
    # in _check_result and cannot use the clean-stop execution exception.
    t3.validate_access(host, details, check_changes=not (settle or review_stop))
    defer_execution = (review_stop and host.get("changedFiles", []) == []
                       and observed is not None and observed.get("executedModel") is not None)
    rejected = []
    if policy and (route.get("fallback_for") or job["role"] in (policy["approval"] or {}).get("roles", [])):
        if not structured:
            raise ValueError("authorized routes require a typed receipt")
        if route.get("fallback_for") and host.get("clientRequestId") != request_id:
            raise ValueError("fallback must identify the new request")
        if not settle and (status in ("completed", "partial")
                or route.get("fallback_for") and status != "running" and not defer_execution):
            routing.exact(identities, route["target"], observed)
    previous = details.get("receipt_v1")
    if previous and previous.get("event", {}).get("disposition") is not None and not structured:
        raise ValueError("typed T3 receipt required for replay")
    if status == "running" and previous and previous["structured"] != structured:
        raise ValueError("conflicting T3 launch receipt format")
    if previous and previous["digest"] == digest:
        if "reviewActivity" in host or "reviewActivityV2" in host:
            raise ValueError("replayed T3 review activity")
        if previous.get("settle", False) != settle:
            raise ValueError("conflicting T3 settlement format")
        if job["status"] == "completed" and usage.current_mismatch(registry, job, details.get("metrics", {})):
            raise ValueError("completed agent usage model mismatch")
        with life._live(registry, row) as db:
            if (_job(db, task_id, request_id, replay_digest=replay_digest)[0] != job
                    or previous["generation"] != generation
                    or previous["stored_status"] != job["status"]):
                raise ValueError("stale T3 replay")
            if sent and job["status"] == "completed":
                group_completion(db, job, details)
            return previous["event"]
    if details.get("repaired_v1") and host.get("status") != details["repaired_v1"]:
        raise ValueError("contradictory repaired T3 settlement")
    if status == "running" and (previous and previous["structured"]
                                or structured and (metrics is not None or summary is not None)):
        raise ValueError("conflicting T3 launch receipt")
    if settle:
        try:
            if observed is not None:
                executed = t3.validate_observed(details["launch"]["target"], observed)
                observed = {**observed, "options": t3._options(observed["options"])}
                if executed is None:
                    rejected.append("missing execution evidence")
            elif status in ("completed", "partial") or route.get("fallback_for") or host.get("failureKind"):
                rejected.append("missing execution evidence")
        except ValueError:
            rejected.append("route mismatch")
            observed = None
    elif structured:
        if observed is not None or status == "completed":
            # Keep the launch route strict. _check_result records execution drift without credit.
            launch = observed
            if defer_execution:
                life._label(observed["executedModel"], "executedModel")
                launch = dict(observed, executedModel=None)
            t3.validate_observed(details["launch"]["target"], launch)
        if observed is not None:
            observed = {**observed, "options": t3._options(observed.get("options"))}
    if adopt:
        if status != "completed" or job["status"] != "stopped":
            raise ValueError("missing completed host evidence")
    elif (job["run_id"] != row["run_id"] or job["generation"] != generation
          or job["status"] not in ("dispatch_pending", "running")):
        raise ValueError("no live reservation")
    event = dict(request_id=request_id, status=status, adopt=adopt)
    receipt = _Receipt(job, details, host, identities, observed, structured, complete)
    problems = []
    incoming = None
    if "reviewDelivery" in host:
        event["review_delivery_v1"] = review_packet.delivery(registry.db, job, identities, host["reviewDelivery"])
    if "reviewDeliveryV2" in host:
        event["review_delivery_v2"] = transport.bind(registry.db, job, details, identities, host["reviewDeliveryV2"])
    if status == "running" and observed is not None:
        try:
            t3.validate_observed(details["launch"]["target"], observed)
        except ValueError:
            # Keep the request live until the host confirms termination.
            details["route_mismatch"] = True
            event["problems"] = ["route mismatch"]
        details["running_route"] = observed
    if status != "running":
        event["host_status"] = host["status"]
        if review_stop and summary is None:
            summary = "Review " + host["status"]
        if settle and (not isinstance(summary, str) or not summary.strip()):
            # An empty packet reply cannot earn credit, but native activity
            # can still prove delivery independently of the reply verdict.
            if (status in ("completed", "partial") and details.get("review_packet_v1")
                    and requirements.get("review_retries_v1") and (summary is None or isinstance(summary, str))):
                summary = summary or ""
            else:
                summary = None
                if status in ("completed", "partial") or host.get("failureKind") == "provider":
                    rejected.append("missing result")
        else:
            summary = life._text(summary)
        metrics, reported = usage.receipt(details.get("metrics", {}), metrics, rejected, settle=settle)
        details.update(result=status, summary=summary, observed=observed)
        problems.extend(_check_result(registry, row, job, details, observed, metrics, host, settle))
        problems.extend(reason for reason in rejected if reason not in problems)
        if adopt:
            incoming = dict(details, metrics=metrics,
                            settlement_v1=usage.settlement(host, identities, reported) if complete else None)
        if adopt and details.get("settlement_v1"):
            event["settlement_v1"] = details["settlement_v1"]
        elif complete:
            event["settlement_v1"] = details["settlement_v1"] = usage.settlement(host, identities, reported)
        if job["role"] in routing.REVIEWS and status in ("completed", "partial"):
            outcome = _assess_review(registry.db, receipt, metrics, reported, event,
                                     native=(scoped or proved) and settle and not adopt and not problems,
                                     distinguish_invalid=bool(requirements.get("review_retries_v1")))
            if outcome is not None:
                event["review_result_v1"] = details["review_result_v1"] = outcome
                if not outcome["complete"]:
                    details["result"] = status = "partial"
    if isolated and (status == "running" or status == "completed" and not problems):
        _attest_isolated(registry, row, receipt, event, problems, incoming)
        # Artifact publication is its own fenced transition.
        row = life.state(registry.db, task_id)
        life._check_owner(row, owner, generation)
    tree = [] if details["scope"] and status != "running" else None
    auto_discard = review_stop and "changed inputs" not in problems
    fingerprint = (details["before"]["fingerprint"]
                   if auto_discard or ((status == "completed" or host.get("failureKind") == "provider")
                                       and not details["scope"] and not problems) else None)
    with registry.allocation_lock(), life.guard(
            registry, task_id, owner, generation, kind="agent_result", details=event,
            capture=status != "running", expected_fingerprint=fingerprint, tree=tree) as (db, run):
        from .verification import invalidate, unchanged
        unchanged(db, row)
        if _job(db, task_id, request_id)[0] != job:
            raise ValueError("concurrent receipt transition")
        if sent and _group_dispatch(db, job, details) != sent:
            raise ValueError("changed group submission")
        if status != "running":
            thread = identities.get("thread_id")
            automatic = usage.observations(registry, task_id, extra=[thread] if thread else ())
            if adopt and not _adoptable(registry, task_id, request_id, automatic, thread=thread, incoming=incoming):
                raise ValueError("missing completed host evidence")
        _bind(registry, job, identities)
        setup = event.get("review_delivery_v2", {}).get("setup")
        saved_setup = receipts.saved_setup(db, job, details) if proved else None
        if saved_setup and status == "running" and not transport.exact(saved_setup, setup):
            raise ValueError("conflicting READY setup")
        if setup:
            receipts.unique(registry, job, setup["identities"], setup=True)
        if "patch_start_v1" in event:
            binding = event["patch_start_v1"]["binding"]
            _unique_checkout(db, task_id, binding["path"], binding["branch"])
        now = time.time()
        if status != "running":
            if tree is not None:
                try:
                    if details.get("execution_group_v1"):
                        event["settled_tree_v1"] = settings.layers_digest(tree)
                    if requirements.get("execution"):
                        protected = settings.protected_paths(registry, row)
                        execution.protect([dict(files=details["scope"], resources=details.get("resources", []))],
                                          protected)
                        if details.get("execution_group_v1"):
                            group = execution.group(db, task_id, details["execution_group_v1"])
                            execution.protect(group["members"], protected)
                            if group["collective"]:
                                event["attribution"] = group["attribution"]
                    problems.extend(_check_writer(db, Path(row["path"]), job, details, host, tree))
                    if "group_result_v1" in details:
                        event["group_result_v1"] = details["group_result_v1"]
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
            if proved:
                metrics = usage.review_measurements(details, saved_setup, metrics, reported)
            measured = dict(job, **identities)
            if proved or status == "completed" and (adopt or job["role"] in routing.REVIEWS):
                # Meter the incoming receipt with the same evidence a later refresh will see.
                measured.update(status=status, details=details)
            metrics = usage.measure_child(measured, source, metrics, legacy=database is not None)
            if database is not None and automatic is not None and thread:
                # Manual metering cannot override an authorized host route observation.
                models = usage._models(usage.turns(automatic, thread))
                if models - {job["model"]}:
                    metrics["usageModels"] = sorted(models.union(metrics.get("usageModels", ())))
            if usage.route_mismatch(job["model"], metrics, provider=job["provider"], details=details):
                if "route mismatch" not in problems:
                    problems.append("route mismatch")
                event["status"] = status = "failed"
            if "route mismatch" in problems or metrics.get("conflict"):
                usage.mark_conflict(metrics)
            details["metrics"] = metrics
            event["agent_id"] = job["id"]
            if auto_discard:
                event["status"] = status = details["result"]
                event["disposition"] = details["disposition"] = dict(
                    request_id=request_id, reason="Discarded " + host["status"] + " review")
            elif isinstance(observed, dict) and not problems:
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
            if settle and status != "completed" and "provider_failure_v1" not in event:
                event["rejection_v1"] = details["rejection_v1"] = problems or [details["result"]]
            duration = (usage.duration(details["settlement_v1"]) if "settlement_v1" in details
                        else max(0, now-job["created_at"]))
            usage.save(db, job, metrics, duration)
            usage.update(registry, task_id, parents_only=True, source=automatic)
            if job["work_item_id"]:
                db.execute("UPDATE work_items SET status=? WHERE id=?",
                           ("completed" if status == "completed" else "blocked", job["work_item_id"]))
        if event.get("problems"):
            invalidate(db, task_id)
        stored_status = "failed" if status == "partial" else status
        if status == "completed" and not details["scope"]:
            event["reviewer_v1"] = reviews.reviewer(dict(job, **identities), details)
        details["receipt_v1"] = dict(digest=digest, generation=generation, structured=structured, settle=settle,
                                     stored_status=stored_status, event=event)
        db.execute("UPDATE agents SET status=?,details=?,updated_at=? WHERE id=?",
                   (stored_status, safe_json(details), now, job["id"]))
        return event


def _shared_residual(db, group, before, inspected, fingerprint):
    """Pin one inspected residual for every member, including already failed peers."""
    task_id, group_id = group["task_id"], group["group_id"]
    requests = safe_json([member["request_id"] for member in group["members"]])
    residual = execution.delta(before, inspected)
    evidence = dict(group_id=group_id, fingerprint=fingerprint, delta=residual)
    first = db.execute("""SELECT json_extract(details,'$.residual_v1') FROM events
        WHERE task_id=? AND kind='discard'
        AND json_extract(details,'$.request_id') IN (SELECT value FROM json_each(?))
        ORDER BY id LIMIT 1""", (task_id, requests)).fetchone()
    if first:
        # Older journals omitted residual_v1 only for a restored baseline.
        pinned = (json.loads(first[0]) if first[0] else
                  dict(group_id=group_id, fingerprint=group["baseline"]["fingerprint"], delta=[]))
        if pinned != evidence:
            raise ValueError("unattributed residual changes after group settlement")
    if not residual:
        return evidence
    sent = {row[0] for row in db.execute("""SELECT request_id FROM agents
        WHERE task_id=? AND status!='not_dispatched' AND request_id IN (SELECT value FROM json_each(?))""",
        (task_id, requests))}
    allowed = {path for member in group["members"] if member["request_id"] in sent for path in member["files"]}
    if any(path not in allowed for path, _ in residual):
        raise ValueError("unattributed residual changes outside group scope")
    if first:
        return evidence
    # A takeover supersedes earlier receipts for the entire shared tree.
    # Only the event journal orders both kinds of evidence.
    last = db.execute("""WITH members AS (SELECT value FROM json_each(?))
        SELECT kind,run_id,generation,details FROM events WHERE task_id=? AND (
            (kind='agent_result' AND json_extract(details,'$.settled_tree_v1') IS NOT NULL
             AND json_extract(details,'$.request_id') IN members)
            OR (kind='resume' AND EXISTS (SELECT 1 FROM json_each(events.details,'$.jobs') j
                WHERE json_extract(j.value,'$.request_id') IN members)))
        ORDER BY id DESC LIMIT 1""", (requests, task_id)).fetchone()
    if last and last["kind"] == "resume":
        snapshots = db.execute("""SELECT fingerprint FROM checkpoints
            WHERE task_id=? AND status='resume' AND run_id=? AND generation=? AND details=?""",
            (task_id, last["run_id"], last["generation"], last["details"])).fetchmany(2)
        changes = json.loads(last["details"]).get("changes")
        confirmed = (len(snapshots) == 1 and snapshots[0][0] == fingerprint
                     and (changes is None or changes.get("fingerprint") == fingerprint))
    else:
        confirmed = last and json.loads(last["details"])["settled_tree_v1"] == settings.layers_digest(inspected)
    if not confirmed:
        raise ValueError("unattributed residual changes after group settlement")
    return evidence


def discard(registry, task_id, owner, generation, *, request_id, reason):
    from .verification import unchanged
    event = {"request_id": request_id, "reason": life._text(reason)}
    row = life.state(registry.db, task_id)
    job, details = _job(registry.db, task_id, request_id)
    tree = fingerprint = inspected = None
    if details.get("execution_group_v1") and details["launch"]["isolation"] == "shared":
        inspected = []
        fingerprint = life.bound_proof(row, tree=inspected)["fingerprint"]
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
        if details.get("execution_group_v1") and active_slots(db, task_id):
            raise ValueError("settle all group writers before disposition")
        if job["status"] not in recovery.TERMINAL_JOBS or job["status"] == "completed":
            raise ValueError("cannot discard a live or completed job")
        if inspected is not None:
            group = execution.group(db, task_id, details["execution_group_v1"])
            event["residual_v1"] = _shared_residual(db, group, details["before"], inspected, fingerprint)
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
