"""Task ownership. Hold a guard only for the DB part of a workflow transition.

    with guard(registry, task_id, owner, generation) as (db, run_id):
        registry.event(task_id, "intent", run_id=run_id, db=db)

Commit before host calls. Use a second guard for results, with capture=True to
checkpoint known source edits. A heartbeat never acknowledges partial edits.
Only successful completion uses finish=True. Abandonment requires separate confirmation.
"""
from contextlib import contextmanager, nullcontext
import hashlib
import json
from pathlib import Path
import re
import time
from uuid import uuid4

from . import acceptance as criteria
from . import execution as execution_policy
from .artifacts import write_artifact
from .config import INVENTORY_PIN, _layer, verification_requirements
from .privacy import redact, safe_json
from .registry import Fence
from .workspace import choose_workspace, inspect_recorded, verify_workspace


TTL = 900
WORKSPACE = "workspace"
_PROTOCOLS = {
    "reliability_v1": "protocol:reliability-v1",
    "routing_v1": "protocol:routing-v1",
    "reviews_v1": "protocol:reviews-v1",
    "acceptance_v1": "protocol:acceptance-v1",
    "execution_v1": "protocol:execution-v1",
}
BUDGET_DEFAULTS = dict(max_agents=64, max_parallel=3, max_retries=2, max_seconds=None, max_tokens=None)
BUDGET_ALIASES = {"max_parallel_agents": "max_parallel", "max_retries_per_task": "max_retries",
                  "max_duration_minutes": "max_seconds", "max_total_tokens": "max_tokens",
                  "max_uncached_tokens": "max_uncached_input_tokens"}
TOKEN_LIMITS = ("max_tokens", "max_input_tokens", "max_output_tokens", "max_uncached_input_tokens")


def budget_limits(budgets):
    """Keep the submitted keys in recovery, but compare aliases in dispatch units."""
    normalized = {}
    for key, value in budgets.items():
        name = BUDGET_ALIASES.get(key, key)
        if name not in BUDGET_DEFAULTS and name not in TOKEN_LIMITS:
            raise ValueError("unknown budget key")
        if value is not None or BUDGET_DEFAULTS.get(name) is not None:
            if type(value) is not int or value < 0:
                raise ValueError(f"expected nonnegative integer budget for {key}")
            if key == "max_duration_minutes":
                value *= 60
        if name in normalized and normalized[name] != value:
            raise ValueError(f"conflicting budget aliases for {name}")
        normalized[name] = value
    return {**BUDGET_DEFAULTS, **normalized}


def _review_retries(budgets, limits):
    explicit = any(BUDGET_ALIASES.get(key, key) == "max_retries" for key in budgets)
    return dict(version=1, aggregate=limits["max_retries"] if explicit else None)


class _Occupied(ValueError):
    """Another task won the checkout between selection and reservation."""


def _id():
    return uuid4().hex


def _label(value, field):
    if (not isinstance(value, str) or not value.strip() or len(value) > 256
            or "\0" in value or redact(value) != value):
        raise ValueError(f"invalid {field}")
    return value


def _text(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("expected nonempty text")
    return redact(value)


def _expiry(ttl):
    if type(ttl) is not int or not 1 <= ttl <= 86400:
        raise ValueError("invalid lease duration")
    return time.time() + ttl


def state(db, task_id):
    """Read the current reservation, including a paused or expired one."""
    row = db.execute("""
        SELECT t.id AS task_id,t.project_id,t.workspace_id,t.title,t.mode,t.plan_path,
               t.status,t.details,t.updated_at,w.path,w.details AS workspace,
               l.owner,l.generation,l.expires_at,l.run_id,r.status AS run_status,
               r.details AS run_details
        FROM tasks t JOIN workspaces w ON w.id=t.workspace_id
        JOIN leases l ON l.workspace_id=w.id AND l.task_id=t.id AND l.resource=?
        JOIN runs r ON r.id=l.run_id AND r.task_id=t.id AND r.workspace_id=w.id
            AND r.generation=l.generation AND r.owner=l.owner WHERE t.id=?
    """, (WORKSPACE, task_id)).fetchone()
    if row is None:
        raise ValueError("unknown task or missing reservation")
    result = dict(row)
    for field in ("details", "workspace", "run_details"):
        result[field] = json.loads(row[field])
    return result


def fence_for(row):
    return Fence(row["workspace_id"], WORKSPACE, row["owner"], row["generation"])


def _resources(proposal):
    resources = [WORKSPACE] + ["shared:" + name for name in proposal["resources"]]
    resources.extend(resource for flag, resource in _PROTOCOLS.items() if proposal.get(flag))
    return resources


def _add_protocol(db, row, flag):
    # Pre-upgrade binaries compare the exact lease set before dispatch or takeover.
    # Copy the workspace lease so this fence expires, transfers and releases with it.
    if row["details"]["proposal"].get(flag):
        return
    db.execute("UPDATE tasks SET details=json_set(details,?,1) WHERE id=?",
               ("$.proposal." + flag, row["task_id"]))
    db.execute("""INSERT INTO leases(workspace_id,resource,task_id,run_id,owner,generation,expires_at)
                  SELECT workspace_id,?,task_id,run_id,owner,generation,expires_at FROM leases
                  WHERE task_id=? AND resource=?""", (_PROTOCOLS[flag], row["task_id"], WORKSPACE))


def protect_acceptance(db, row):
    _add_protocol(db, row, "acceptance_v1")


def _protect_protocol(db, row, kind):
    if kind == "execution_group_v1":
        _add_protocol(db, row, "execution_v1")
        return
    if row["details"]["proposal"].get("reliability_v1"):
        return
    if kind not in ("dispatch_pending", "agent_result", "identity_repaired", "usage_refreshed", "resume"):
        return
    if not db.execute("SELECT 1 FROM agents WHERE task_id=?", (row["task_id"],)).fetchone():
        return
    _add_protocol(db, row, "reliability_v1")


def _reservations(db, row):
    leases = db.execute("SELECT * FROM leases WHERE task_id=?", (row["task_id"],)).fetchall()
    if (sorted(lease["resource"] for lease in leases) != sorted(_resources(row["details"]["proposal"]))
            or any(lease[key] != row[key] for lease in leases
                   for key in ("owner", "workspace_id", "generation", "run_id", "expires_at"))):
        raise ValueError("inconsistent resource reservations")


def _workspace(db, project, proposal, current):
    key = _id()
    path = current["path"] if current else "pending:" + key
    if old := db.execute("SELECT id,project_id FROM workspaces WHERE path=?", (path,)).fetchone():
        if old["project_id"] != project:
            raise ValueError("workspace identity changed")
        key = old["id"]
    db.execute("""
        INSERT INTO workspaces(id,project_id,path,branch,base_branch,base_sha,fingerprint,status,details)
        VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET branch=excluded.branch,
        base_branch=excluded.base_branch,base_sha=excluded.base_sha,fingerprint=excluded.fingerprint,
        status=excluded.status,details=excluded.details
    """, (key, project, path, proposal["branch"], proposal["base"], proposal["base_sha"],
          current and current["fingerprint"], "bound" if current else "pending", safe_json(current)))
    return key


def _start(db, task_id, workspace_id, mode, owner, generation, ttl, proposal, status,
           thread_id=None, environment_id=None):
    run_id = _id()
    for label in (thread_id, environment_id):
        if label is not None:
            _label(label, "session identity")
    _label(owner, "owner")
    if thread_id and db.execute("SELECT 1 FROM agents WHERE thread_id=?", (thread_id,)).fetchone():
        raise ValueError("cannot reuse a child as parent")
    expires = _expiry(ttl)
    db.execute("""INSERT INTO runs(id,task_id,workspace_id,status,mode,owner,generation,started_at)
                  VALUES(?,?,?,?,?,?,?,?)""",
               (run_id, task_id, workspace_id, status, mode, owner, generation, time.time()))
    db.execute("""INSERT INTO sessions(id,task_id,run_id,thread_id,environment_id,owner,generation,status)
                  VALUES(?,?,?,?,?,?,?,?)""",
               (_id(), task_id, run_id, thread_id, environment_id, owner, generation, status))
    db.executemany("""INSERT INTO leases(workspace_id,resource,task_id,run_id,owner,generation,expires_at)
                      VALUES(?,?,?,?,?,?,?)""",
                   [(workspace_id, resource, task_id, run_id, owner, generation, expires)
                    for resource in _resources(proposal)])
    return state(db, task_id)


def _result(row):
    result = {k: row[k] for k in ("task_id", "project_id", "workspace_id", "run_id",
                                  "owner", "generation", "expires_at", "status", "plan_path")}
    result["path"] = row["path"] if row["workspace"] else None
    return result


def _record(registry, db, row, kind, details=None, current=None):
    task_id, run_id = row["task_id"], row["run_id"]
    fence = fence_for(row)
    _protect_protocol(db, row, kind)
    if current:
        db.execute("UPDATE workspaces SET details=?,fingerprint=? WHERE id=?",
                   (safe_json(current), current["fingerprint"], row["workspace_id"]))
    recorded = current or row["workspace"] or {}
    db.execute("UPDATE tasks SET updated_at=? WHERE id=?", (time.time(), task_id))
    # Ordinary journal entries do not acknowledge edits or supersede recovery notes.
    if kind in ("new", "bind", "checkpoint", "pre_compaction", "paused", "handoff",
                "resume", "abandoned", "accepted", "step_finished"):
        db.execute("""INSERT INTO checkpoints(id,task_id,run_id,generation,status,fingerprint,details)
                  VALUES(?,?,?,?,?,?,?)""",
                   (_id(), task_id, run_id, row["generation"], kind, recorded.get("fingerprint"),
                    safe_json(details or {})))
    registry.event(task_id, kind, details, run_id=run_id, db=db, fence=fence)
    registry.check_fence(fence)


def _plan(registry, db, row, plan, items, *, name="plan.md"):
    if not isinstance(items, (list, tuple)):
        raise ValueError("expected work item titles")
    titles = [_text(title) for title in items]
    metadata = write_artifact(registry, row["task_id"], name, _text(plan),
                              kind="plan", db=db, fence=fence_for(row))
    row["plan_path"] = str(registry.root / metadata["path"])
    db.execute("UPDATE tasks SET plan_path=? WHERE id=?", (row["plan_path"], row["task_id"]))
    db.executemany("""INSERT INTO work_items(id,task_id,title,position,status)
                      VALUES(?,?,?,?,'pending')""",
                   [(_id(), row["task_id"], title, pos) for pos, title in enumerate(titles, 1)])
    return metadata


def set_plan(registry, task_id, owner, generation, plan, items=(), *, revise=False):
    event = {}
    with guard(registry, task_id, owner, generation, kind="plan", details=event) as (db, run):
        row = state(db, task_id)
        name = "plan.md"
        if revise:
            from . import workflow
            if items:
                raise ValueError("plan revisions cannot replace explicit work items")
            revision = workflow._prepare_revision(registry, row, run, _text(plan))
            name = f"plan-v{revision+1}.md"
            event["revision"] = revision
        elif row["plan_path"] or db.execute(
                "SELECT 1 FROM work_items WHERE task_id=?", (task_id,)).fetchone():
            raise ValueError("task already has a plan or work items")
        metadata = _plan(registry, db, row, plan, items, name=name)
        event["plan_id"] = metadata["id"]
        return metadata


def _requirements(details):
    fields = ("goal", "constraints", "restrictions", "budgets")
    if not isinstance(details, dict) or not all(key in details for key in fields):
        raise ValueError("missing task requirements")
    values = {key: details[key] for key in fields}
    for key in ("acceptance", "review_policy", "routing_v1", "execution", "review_retries_v1"):
        if key in details:
            values[key] = details[key]
    encoded = json.dumps(values, sort_keys=True, ensure_ascii=False, allow_nan=False)
    return values, hashlib.sha256(encoded.encode()).hexdigest()


def requirements(registry, task_id):
    """Read the original task inputs even after the lease has been released."""
    rows = registry.db.execute("""
        SELECT t.details,t.mode, e.details AS creation FROM tasks t
        LEFT JOIN events e ON e.task_id=t.id AND e.kind='new' WHERE t.id=?
    """, (task_id,)).fetchmany(2)
    if not rows:
        raise ValueError("unknown task")
    if len(rows) != 1:
        raise ValueError("ambiguous task requirements evidence")
    row = rows[0]
    values, digest = _requirements(json.loads(row["details"]))
    creation = json.loads(row["creation"]) if row["creation"] is not None else {}
    if not isinstance(creation, dict):
        raise ValueError("invalid task requirements evidence")
    verified = "requirements_digest" in creation
    if verified and creation["requirements_digest"] != digest:
        raise ValueError("task requirements digest mismatch")
    if "execution" in values or "execution" in creation:
        execution = execution_policy.freeze(values.get("execution"))
        if values.get("execution") != execution:
            raise ValueError("unverified task execution requirements")
        if not verified and creation.keys() == {"host_action"} and execution == execution_policy.freeze():
            # A pre-digest creation event cannot authorize even the implicit default.
            del values["execution"]
        elif not verified or execution != creation.get("execution"):
            raise ValueError("unverified task execution requirements")
    policy = creation.get("routing_v1")
    if "routing_v1" in values and (not policy or values["routing_v1"] != policy):
        raise ValueError("unverified task routing requirements")
    if policy is not None:
        if (not verified or not isinstance(policy, dict)
                or policy.get("limits") != budget_limits(values["budgets"])
                or policy.get("approval") and ("routing_v1" not in values or policy["mode"] != row["mode"])):
            raise ValueError("unverified task routing requirements")
        values["routing_v1"] = policy
    if "review_retries_v1" in values or "review_retries_v1" in creation:
        retries = _review_retries(values["budgets"], budget_limits(values["budgets"]))
        if values.get("review_retries_v1") != retries:
            raise ValueError("unverified review retry requirements")
        if creation.keys() == {"host_action"}:
            # Pre-digest creation evidence authorizes only the legacy aggregate cap.
            del values["review_retries_v1"]
        elif not verified or creation.get("review_retries_v1") != retries:
            raise ValueError("unverified review retry requirements")
    if not verified and ("acceptance" in values or "review_policy" in values):
        raise ValueError("unverified task acceptance requirements")
    return {"task_id": task_id, **redact(values), "verified": verified, "digest": digest if verified else None}


@contextmanager
def _allocation(registry, details, path, *, binding=False):
    """Inspect under the cross-profile lock and keep it through commit."""
    proposal = details["proposal"]
    with registry.allocation_lock():
        current = verify_workspace(path, proposal) if binding or proposal["mode"] == "reuse" else None
        _outside_registry(registry, current["path"] if current else proposal["source_path"])
        # Pending tasks already hold their shared resources when binding.
        if registry.occupied(current, () if binding else proposal["resources"]):
            raise _Occupied("workspace already occupied")
        if current:
            baseline = verification_requirements(Path(current["path"]))
            details = {**details, "verification_requirements": baseline}
        yield current, details


def new(registry, path: Path, goal, owner, *, mode="full", constraints=(), budgets=None,
        restrictions=None, acceptance=None, review_policy="strict", plan=None, items=(), resources=(), allowed_resources=(),
        base=None, dependent=False, integration=None, ttl=TTL, thread_id=None, environment_id=None,
        routes=None, benchmark=False, execution=None):
    """Reserve an inspected checkout or persist the exact T3 worktree request."""
    from . import reviews, routing
    goal = _text(goal)
    if review_policy not in reviews.POLICIES:
        raise ValueError("unknown review policy")
    if review_policy == "adaptive" and (mode == "eval" or benchmark):
        raise ValueError("adaptive review is unavailable for eval and benchmark tasks")
    _label(mode, "mode")
    if not isinstance(constraints, (tuple, list)) or (items and plan is None):
        raise ValueError("expected constraints list and a plan for work items")
    if any(value is not None and not isinstance(value, dict) for value in (budgets, restrictions)):
        raise ValueError("expected JSON objects for budgets and restrictions")
    limits = budget_limits(budgets or {})
    restrictions = _layer(restrictions, "restrictions")
    if redact(restrictions) != restrictions:
        raise ValueError("unsafe restrictions")
    occupied = [r[0] for r in registry.db.execute(
        "SELECT w.path FROM workspaces w JOIN leases l ON l.workspace_id=w.id WHERE w.status='bound'")]
    details = {"goal": goal, "constraints": [_text(c) for c in constraints], "budgets": budgets or {},
               "restrictions": restrictions, "execution": execution_policy.freeze(execution),
               "review_retries_v1": _review_retries(budgets or {}, limits)}
    if routes is not None or benchmark:
        details["routing_v1"] = dict(routing.freeze(mode, routes, benchmark), limits=limits)
    if review_policy != "strict":
        details["review_policy"] = reviews.policy(review_policy, mode)
    if acceptance is not None:
        details["acceptance"] = criteria.validate(acceptance, mode)
    for busy in (occupied, True):
        proposal = choose_workspace(path, busy, base, dependent, integration=integration,
                                    resources=resources, allowed_resources=allowed_resources)
        if routes is not None or benchmark:
            proposal["routing_v1"] = 1
        if "review_policy" in details:
            proposal["reviews_v1"] = 1
        if any(limits.get(k) is not None for k in TOKEN_LIMITS):
            proposal["reliability_v1"] = 1
        proposal["base"] = base or (proposal["branch"] if proposal["mode"] == "reuse" else None)
        if redact(proposal) != proposal:
            raise ValueError("unsafe workspace proposal")
        details["proposal"] = proposal
        try:
            return _reserve(registry, details, path, owner, mode, plan, items, ttl,
                            thread_id, environment_id)
        except _Occupied:
            if proposal["mode"] != "reuse":
                raise


def _reserve(registry, details, path, owner, mode, plan, items, ttl, thread_id, environment_id):
    proposal = details["proposal"]
    with _allocation(registry, details, path) as (current, details), registry.transaction() as db:
        status = "running" if current else "awaiting_bind"
        existing = db.execute("SELECT id FROM projects WHERE root=?", (proposal["common_dir"],)).fetchone()
        project = existing[0] if existing else _id()
        if not existing:
            db.execute("INSERT INTO projects(id,name,path,root,remote) VALUES(?,?,?,?,?)",
                       (project, Path(proposal["source_path"]).name, proposal["source_path"],
                        proposal["common_dir"], current and redact(current["remote"])))
        workspace = _workspace(db, project, proposal, current)
        from . import settings
        pins = settings.pins(settings.load_layers(db, dict(project_id=project, workspace_id=workspace)),
                             details.get("acceptance", {}))
        if pins:
            details["check_pins"] = pins
        if (pins or "acceptance" in details or INVENTORY_PIN in details.get("verification_requirements", [])
                or any("inventory" in s for s in details["restrictions"].get("steps", []))):
            proposal["acceptance_v1"] = 1
        number = db.execute(
            "SELECT COALESCE(MAX(CAST(substr(id,4) AS INTEGER)),0)+1 FROM tasks").fetchone()[0]
        generation = db.execute("SELECT COALESCE(MAX(generation),0)+1 FROM runs WHERE workspace_id=?",
                                (workspace,)).fetchone()[0]
        task_id = f"AL-{number:03d}"
        db.execute("""INSERT INTO tasks(id,project_id,workspace_id,title,status,mode,details)
                      VALUES(?,?,?,?,?,?,?)""",
                   (task_id, project, workspace, details["goal"], status, mode, safe_json(details)))
        row = _start(db, task_id, workspace, mode, owner, generation, ttl, proposal, status,
                     thread_id, environment_id)
        if plan is not None:
            _plan(registry, db, row, plan, items)
        _, digest = _requirements(row["details"])
        from . import reviews, routing
        policy = details.get("routing_v1") or dict(routing.freeze(mode), limits=budget_limits(details["budgets"]))
        event = dict(host_action=proposal["handoff"], requirements_digest=digest,
                     execution=details["execution"],
                     review_policy=details.get("review_policy", reviews.policy("strict", mode)),
                     review_retries_v1=details["review_retries_v1"],
                     routing_v1=policy, pins_digest=settings.layers_digest(pins))
        if current:
            event["baseline_digest"] = settings.layers_digest(details["verification_requirements"])
            event["scripts_digest"] = settings.script_digest(Path(current["path"]), details)
        _record(registry, db, row, "new", event)
        result = _result(row)
        if not current:
            result["host_action"] = proposal["handoff"]
        return result


def _outside_registry(registry, path):
    home = registry.home.resolve()
    if home.is_relative_to(path) or Path(path).is_relative_to(home):
        raise ValueError("workspace and registry must be separate")


def _check_owner(row, owner, generation):
    if (type(generation) is not int or row["generation"] != generation or row["owner"] != owner
            or row["run_status"] not in ("running", "awaiting_bind")
            or row["expires_at"] <= time.time()):
        raise ValueError("stale or expired lease")


def _bound_record(row):
    recorded = row["workspace"]
    if not recorded or row["path"] != recorded.get("path"):
        raise ValueError("workspace not bound")
    return recorded


def inspect_bound(row, *, tree=None):
    return inspect_recorded(_bound_record(row), tree=tree)


def bound_proof(row, *, tree=None):
    return inspect_recorded(_bound_record(row), proof_only=True, tree=tree)


@contextmanager
def _live(registry, row, *, release=False):
    # A competing allocator must see the lease until it finishes inspecting the checkout.
    allocation = registry.allocation_lock() if release else nullcontext()
    with allocation, registry.transaction(fence=fence_for(row)) as db:
        if state(db, row["task_id"]) != row:
            raise ValueError("concurrent transition, refresh state")
        _reservations(db, row)
        yield db


@contextmanager
def guard(registry, task_id, owner, generation, *, kind="transition", details=None,
          capture=False, pending=False, finish=False, expected_fingerprint=None, tree=None):
    """Yield (db, run_id) in one fenced write transaction. Never nest guards."""
    row = state(registry.db, task_id)
    _check_owner(row, owner, generation)
    inspect = inspect_bound if capture else bound_proof
    current = None
    if not pending or row["workspace"]:
        current = inspect(row) if tree is None else inspect(row, tree=tree)
    if expected_fingerprint is not None and (not current or current["fingerprint"] != expected_fingerprint):
        raise ValueError("workspace fingerprint changed before transition")
    with _live(registry, row, release=finish) as db:
        yield db, row["run_id"]
        _record(registry, db, row, kind, details, current if capture else None)
        if finish:
            from .recovery import unresolved

            if unresolved(db, task_id).fetchone():
                raise ValueError("cannot release with unresolved T3 requests")
            _end(db, row, "completed", {})
            db.execute("UPDATE tasks SET status='completed' WHERE id=?", (task_id,))
            db.execute("DELETE FROM leases WHERE task_id=?", (task_id,))


def bind(registry, task_id, owner, generation, path: Path):
    row = state(registry.db, task_id)
    _check_owner(row, owner, generation)
    if row["run_status"] != "awaiting_bind" or row["workspace"]:
        raise ValueError("no pending worktree")
    with (
        _allocation(registry, row["details"], path, binding=True) as (current, details),
        _live(registry, row) as db,
    ):
        if db.execute("SELECT 1 FROM workspaces WHERE path=?", (current["path"],)).fetchone():
            raise ValueError("worktree path was already registered")
        db.execute("UPDATE workspaces SET path=?,status='bound' WHERE id=?",
                   (current["path"], row["workspace_id"]))
        db.execute("UPDATE tasks SET status='running',details=? WHERE id=?", (safe_json(details), task_id))
        db.execute("UPDATE runs SET status='running' WHERE id=?", (row["run_id"],))
        db.execute("UPDATE sessions SET status='running' WHERE run_id=?", (row["run_id"],))
        from . import settings
        if INVENTORY_PIN in details["verification_requirements"]:
            protect_acceptance(db, row)
        event = dict(baseline_digest=settings.layers_digest(details["verification_requirements"]),
                     scripts_digest=settings.script_digest(Path(current["path"]), details))
        _record(registry, db, row, "bind", event, current=current)
        return _result(state(db, task_id))


def heartbeat(registry, task_id, owner, generation, *, ttl=TTL):
    with guard(registry, task_id, owner, generation, kind="heartbeat", pending=True) as (db, _):
        db.execute("UPDATE leases SET expires_at=? WHERE task_id=?", (_expiry(ttl), task_id))
        return _result(state(db, task_id))


def checkpoint(registry, task_id, owner, generation, *, note, next_action, pre_compaction=False, edit=False):
    details = {"note": _text(note), "next_action": _text(next_action)}
    kind = "pre_compaction" if pre_compaction else "checkpoint"
    fingerprint = None
    if edit:
        row = state(registry.db, task_id)
        fingerprint = bound_proof(row)["fingerprint"]
        if edit is not True or fingerprint == row["workspace"]["fingerprint"]:
            raise ValueError("expected new inspected edit evidence")
        details["edit_v1"] = True
    with guard(registry, task_id, owner, generation, kind=kind, details=details,
               capture=True, pending=True, expected_fingerprint=fingerprint) as (db, _):
        if edit:
            from . import dispatch, verification
            verification.unchanged(db, row)
            dispatch.require_idle(db, task_id)
            verification.no_check(db, row["run_id"])
        return _result(state(db, task_id))


def decide(registry, task_id, owner, generation, *, scope, verdict, reason):
    if not isinstance(scope, str) or not re.fullmatch(r"[a-zA-Z0-9_.:/-]{1,128}", scope):
        raise ValueError("invalid decision scope")
    key = _id()
    event = {"decision_id": key, "scope": scope}
    with guard(registry, task_id, owner, generation, kind="decision", details=event) as (db, run_id):
        db.execute("INSERT INTO decisions(id,task_id,verdict,reason,details) VALUES(?,?,?,?,?)",
                   (key, task_id, _text(verdict), _text(reason),
                    safe_json({"scope": scope, "run_id": run_id})))
        return event


def _end(db, row, status, details):
    db.execute("UPDATE runs SET status=?,finished_at=?,details=? WHERE id=?",
               (status, time.time(), safe_json({**row["run_details"], **details}), row["run_id"]))
    db.execute("UPDATE sessions SET status=? WHERE run_id=?", (status, row["run_id"]))


def abandon(registry, task_id, owner, generation, *, reason, confirm_stopped=False):
    """Release a stopped task without accepting work or resolving findings."""
    from . import recovery

    if confirm_stopped is not True:
        raise ValueError("confirm all host operations have stopped with --confirm-stopped")
    row = state(registry.db, task_id)
    _check_owner(row, owner, generation)
    details = {"reason": _text(reason), "previous_status": row["status"], "confirm_stopped": True}
    current = inspect_bound(row) if row["workspace"] else None
    with _live(registry, row, release=True) as db:
        recovery.require_settled(db, task_id)
        _record(registry, db, row, "abandoned", details, current)
        _end(db, row, "abandoned", details)
        db.execute("UPDATE tasks SET status='abandoned' WHERE id=?", (task_id,))
        registry.check_fence(fence_for(row))
        db.execute("DELETE FROM leases WHERE task_id=?", (task_id,))
        return dict(_result(row), status="abandoned", expires_at=None, next_action=None)


def _stop(registry, task_id, owner, generation, reason, target=None):
    row = state(registry.db, task_id)
    _check_owner(row, owner, generation)
    current = inspect_bound(row) if row["workspace"] else None
    status = "handoff" if target else "paused"
    details = {"reason": _text(reason), "target": target, "previous_status": row["status"]}
    with _live(registry, row) as db:
        _record(registry, db, row, status, details, current)
        _end(db, row, status, details)
        db.execute("UPDATE tasks SET status=? WHERE id=?", (status, task_id))
        db.execute("UPDATE leases SET expires_at=0 WHERE task_id=?", (task_id,))
        return _result(state(db, task_id))


def pause(registry, task_id, owner, generation, *, reason):
    return _stop(registry, task_id, owner, generation, reason)


def handoff(registry, task_id, owner, generation, *, reason, target):
    return _stop(registry, task_id, owner, generation, reason, _label(target, "target"))
