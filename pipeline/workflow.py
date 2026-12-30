"""Entry-specific step gates over the lifecycle reservation and append-only evidence."""
import hashlib
import json
import os
from pathlib import Path
import time
from uuid import uuid4

from . import analytics, batch, dispatch, lifecycle as life, usage, verification, workspace
from .artifacts import read_artifact
from .privacy import redact, safe_json

EXECUTION = ("4", "4.5")
REVIEWS = ("5", "6", "7", "8")
HANDOFF = ("9", "10")
DELIVERY = EXECUTION + REVIEWS + HANDOFF
ORDERS = {"quick": EXECUTION, "full": ("0", "1", "2", "3") + DELIVERY,
          "from-plan": DELIVERY, "review-only": REVIEWS, "pr-only": HANDOFF, "eval": DELIVERY}
COUNTERS = {"task_retries": 2, "verify_repairs": 3, "review_rounds": 3, "plan_revisions": 3}


def _steps(db, task_id, mode, *, starting=None):
    if mode not in ORDERS:
        raise ValueError("unknown entry, resume existing tasks through recovery")
    history = db.execute("SELECT * FROM steps WHERE task_id=? ORDER BY position", (task_id,)).fetchall()
    order = ORDERS[mode]
    if mode == "full" and (history[0]["name"] if history else starting) == "-1":
        order = ("-1",) + order
    if (tuple(s["name"] for s in history) != order[:len(history)]
            or any(s["status"] != "done" for s in history[:-1])):
        raise ValueError("ambiguous step history")
    return history, order


def _decision(db, task_id, scope, allowed):
    decision = db.execute("""SELECT * FROM decisions WHERE task_id=? AND json_extract(details,'$.scope')=?
                             ORDER BY rowid DESC LIMIT 1""", (task_id, scope)).fetchone()
    if not decision or decision["verdict"] not in allowed:
        raise ValueError(f"record a parent decision for {scope}: {' or '.join(allowed)}")
    return decision["id"]


def _event_id(db, task_id, kind, key, value):
    event = db.execute("""SELECT id FROM events WHERE task_id=? AND kind=?
                          AND json_extract(details,?)=? ORDER BY id DESC LIMIT 1""",
                       (task_id, kind, "$." + key, value)).fetchone()
    if not event:
        raise ValueError(f"missing {kind} evidence")
    return event["id"]


def _handoff(db, row, history, implementation, *, entering=None):
    task_id, mode = row["task_id"], row["mode"]
    if mode == "pr-only":
        scope = "reviews"
        decision = _decision(db, task_id, scope, ("confirmed", "waived"))
        if entering is not None:
            entering["implementation"] = implementation
    else:
        review = next(s for s in history if s["name"] == "8")
        if json.loads(review["details"]).get("implementation") != implementation:
            raise ValueError("implementation changed since step 8 review")
        if mode == "eval":
            return
        scope = "handoff"
        decision = _decision(db, task_id, scope, ("approved",))
        approval = _event_id(db, task_id, "decision", "decision_id", decision)
        if approval <= _event_id(db, task_id, "step_finished", "step_id", review["id"]):
            raise ValueError("handoff approval must follow step 8 review")
    if entering is not None:
        entering[scope] = decision
        return
    binding = json.loads(next(s for s in history if s["name"] == "9")["details"])
    if binding.get(scope) != decision:
        raise ValueError(f"{scope} decision superseded since step 9 entry")
    if scope == "reviews" and binding.get("implementation") != implementation:
        raise ValueError("implementation changed since step 9 reviews decision")


def _approved_plan(registry, row):
    plan = dispatch.plan_text(registry, row)
    if row["mode"] != "eval":
        _decision(registry.db, row["task_id"], "plan", ("approved",))
        last = registry.db.execute("""SELECT kind FROM events WHERE task_id=? AND
            (kind='plan' OR (kind='decision' AND json_extract(details,'$.scope')='plan'))
            ORDER BY id DESC LIMIT 1""", (row["task_id"],)).fetchone()
        if not last or last["kind"] != "decision":
            raise ValueError("approval must follow the current plan")
    return plan


def _initial_items(registry, row):
    if row["mode"] == "quick":
        return [(1, row["title"])]
    return _plan_items(Path(row["path"]), _approved_plan(registry, row))


def _plan_items(root, plan):
    items = []
    for section, files in batch.unfinished(root, batch.sections(plan)):
        dispatch._paths(root, files)
        items.append((section.number, section.title))
    if not items:
        raise ValueError("expected unfinished plan work")
    return items


def _pending_items(db, task_id, items):
    existing = db.execute("SELECT * FROM work_items WHERE task_id=? ORDER BY position",
                          (task_id,)).fetchall()
    if existing:
        if ([r["position"] for r in existing] != [n for n, _ in items]
                or any(r["status"] != "pending" or r["attempt"] != 0 or r["step_id"] is not None
                       or r["accepted_at"] is not None for r in existing)):
            raise ValueError("existing work items do not match plan")
    return existing


def _prepare_revision(registry, row, run, plan):
    """Validate and count a replacement inside the caller's fenced plan transaction."""
    db, task_id = registry.db, row["task_id"]
    step = dispatch.active(db, task_id)
    history, _ = _steps(db, task_id, row["mode"])
    if row["mode"] != "full" or step["name"] != "3" or history[-1]["id"] != step["id"]:
        raise ValueError("only full step 3 can revise the plan")
    dispatch.require_idle(db, task_id)
    verification.no_check(db, run)
    if dispatch.plan_text(registry, row) == plan:
        raise ValueError("unchanged plan")
    _pending_items(db, task_id, _plan_items(Path(row["path"]), plan))
    return _increment(db, step, "plan_revisions")


def _materialize(db, task_id, items):
    if _pending_items(db, task_id, items):
        return
    db.executemany("""INSERT INTO work_items(id,task_id,title,position,status) VALUES(?,?,?,?,'pending')""",
                   [(uuid4().hex, task_id, title, number) for number, title in items])


def _clear(db, task_id, run):
    dispatch.require_idle(db, task_id)
    verification.no_check(db, run)
    if db.execute("SELECT 1 FROM findings WHERE task_id=? AND status IN ('open','confirmed')",
                  (task_id,)).fetchone():
        raise ValueError("resolve open findings before advancing")


def start(registry, task_id, owner, generation, step):
    row = life.state(registry.db, task_id)
    mode = row["mode"]
    history, order = _steps(registry.db, task_id, mode, starting=step)
    if (len(history) >= len(order) or order[len(history)] != step
            or history and history[-1]["status"] != "done"):
        raise ValueError("start only the next unfinished step")
    items = _initial_items(registry, row) if step == "4" else None
    if step == "3":
        dispatch.plan_text(registry, row)
    proof = verification.snapshot(registry, task_id) if step in REVIEWS + HANDOFF else None
    if step == "9":
        implementation = _implementation(Path(row["path"]), proof)
    event = {"step": step, "step_id": uuid4().hex}
    with life.guard(registry, task_id, owner, generation, kind="step_started", details=event,
                    expected_fingerprint=proof["fingerprint"] if proof else None) as (db, run):
        verification.unchanged(db, row)
        _clear(db, task_id, run)
        if proof:
            event["verification_id"] = verification.require_green(registry, proof)
        if mode == "eval" and step == "4":
            event["disposable"] = _decision(db, task_id, "disposable", ("confirmed",))
        if mode == "from-plan" and step == "4":
            event["plan"] = _decision(db, task_id, "plan", ("approved",))
        if step == "9":
            _handoff(db, row, history, implementation, entering=event)
        if items:
            _materialize(db, task_id, items)
        db.execute("""INSERT INTO steps(id,run_id,task_id,name,status,position,started_at,details)
                      VALUES(?,?,?,?,'in_progress',?,?,?)""",
                   (event["step_id"], run, task_id, step, len(history), time.time(), safe_json(event)))
        return event


def _review(registry, row, active, proof):
    step = active["name"]
    required = dispatch.REVIEW.get(step, ("bootstrap",) if step == "-1" else ())
    if not required:
        return
    current = dispatch.inputs(registry, row)
    if proof and any(current[key] != proof[key] for key in ("head", "fingerprint", "config")):
        raise ValueError("changed review inputs")
    if step == "3":
        plan = dispatch.plan_id(registry, row)
        required = [f"plan-review/{lens}" for lens in dispatch.PLAN_LENSES]
    done = set()
    hosts = set()
    for job in registry.db.execute("""SELECT role,t3_task_id,details FROM agents
                                    WHERE step_id=? AND status='completed'""", (active["id"],)):
        details = json.loads(job["details"])
        if details["before"] != current:
            continue
        if step == "3":
            host = job["t3_task_id"]
            if job["role"] != "plan-review" or details.get("plan_id") != plan or not host or host in hosts:
                continue
            hosts.add(host)
            done.add(f"plan-review/{details.get('lens')}")
        else:
            done.add(job["role"])
    if missing := sorted(set(required) - done):
        raise ValueError("missing fresh read-only evidence: " + ", ".join(missing))
    if step == "3":
        latest = registry.db.execute("""SELECT kind FROM events WHERE task_id=? AND
            ((kind='decision' AND json_extract(details,'$.scope')='plan') OR
             (kind='agent_result' AND json_extract(details,'$.status')='completed' AND
              json_extract(details,'$.request_id') IN
                (SELECT request_id FROM agents WHERE step_id=? AND role='plan-review')))
            ORDER BY id DESC LIMIT 1""", (row["task_id"], active["id"])).fetchone()
        if not latest or latest["kind"] != "decision":
            raise ValueError("approval must follow both current plan reviews")
    return current["fingerprint"]


def _draft(registry, step, proof, verification_id):
    draft = registry.db.execute("""SELECT id,details FROM artifacts WHERE task_id=? AND kind='draft'
                                   ORDER BY rowid DESC LIMIT 1""", (proof["task_id"],)).fetchone()
    if not draft or not read_artifact(registry, draft["id"]).strip():
        raise ValueError("local draft required")
    binding = json.loads(draft["details"])
    if (binding.get("step_id") != step["id"] or binding.get("proof") != proof
            or binding.get("verification_id") != verification_id):
        raise ValueError("refresh local draft after verification")
    return draft["id"]


def _implementation(root, proof):
    """Bind both the index and worktree, exempting only plain documentation."""
    index = workspace._git(root, "ls-files", "--stage", "-v", "-z")
    special = {os.fsdecode(record.split(b"\t", 1)[1]) for record in index.split(b"\0")[:-1]
               if not record.startswith(b"H 100644 ")}
    implementation = []
    for name, digest in dispatch._tree(root):
        path = root / name
        doc = (name in ("README.md", "CHANGELOG.md", "CONTRIBUTING.md")
               or name.startswith("docs/") and path.suffix in (".md", ".rst"))
        if (doc and name not in special and batch.valid_path(root, name)
                and not any(part.startswith(".") for part in Path(name).parts)
                and (not path.exists() or not path.stat().st_mode & 0o111)):
            continue
        implementation.append((name, digest))
    material = json.dumps([proof["head"], proof["config"], implementation])
    return hashlib.sha256(material.encode()).hexdigest()


def finish(registry, task_id, owner, generation, step, *, note):
    row = life.state(registry.db, task_id)
    history, order = _steps(registry.db, task_id, row["mode"])
    current = dispatch.active(registry.db, task_id)
    if current["name"] != step:
        raise ValueError("finish only the active step")
    terminal = step == order[-1]
    details = json.loads(current["details"])
    details.update(note=life._text(note), next_step=None if terminal else order[len(history)])
    _clear(registry.db, task_id, row["run_id"])
    if step == "2":
        dispatch.plan_text(registry, row)
    if step == "3":
        _pending_items(registry.db, task_id, _initial_items(registry, row))
    if step == "4" and row["mode"] != "quick":
        _approved_plan(registry, row)
    proof = verification.snapshot(registry, task_id) if step != "-1" else None
    if step in REVIEWS:
        verification.require_index(registry, current, proof)
    reviewed = _review(registry, row, current, proof)
    if step == "8" and not terminal:
        details["implementation"] = _implementation(Path(row["path"]), proof)
    if step in HANDOFF:
        implementation = _implementation(Path(row["path"]), proof)
    with life.guard(registry, task_id, owner, generation, kind="step_finished", details=details,
                    capture=True, finish=terminal,
                    expected_fingerprint=proof["fingerprint"] if proof else reviewed) as (db, run):
        verification.unchanged(db, row)
        _clear(db, task_id, run)
        if proof:
            details["verification_id"] = verification.require_green(registry, proof)
        if step in HANDOFF:
            _handoff(db, row, history, implementation)
        if step == "10":
            started = _event_id(db, task_id, "check_started", "verification_id", details["verification_id"])
            if started <= _event_id(db, task_id, "step_started", "step_id", current["id"]):
                raise ValueError("full verification must start in step 10")
            details["draft_id"] = _draft(registry, current, proof, details["verification_id"])
        if step == "4":
            if row["mode"] == "quick" and not db.execute(
                    "SELECT 1 FROM agents WHERE step_id=?", (current["id"],)).fetchone():
                # A parent may implement the single local quick fix directly.
                db.execute("""UPDATE work_items SET status='accepted',accepted_at=?,step_id=?,details=?
                           WHERE task_id=? AND status='pending' AND attempt=0""",
                           (time.time(), current["id"], safe_json(details), task_id))
            else:
                accepted = db.execute("""SELECT fingerprint FROM verifications WHERE task_id=? AND id=(
                    SELECT json_extract(details,'$.verification_id') FROM events
                    WHERE task_id=? AND kind='accepted' ORDER BY id DESC LIMIT 1)""",
                                      (task_id, task_id)).fetchone()
                if not accepted or accepted["fingerprint"] != proof["fingerprint"]:
                    raise ValueError("current tree must match the latest parent-accepted verification")
            if db.execute("""SELECT 1 FROM work_items WHERE task_id=? AND
                             (status!='accepted' OR accepted_at IS NULL)""", (task_id,)).fetchone():
                raise ValueError("all work items must be parent-accepted")
        db.execute("UPDATE steps SET status='done',finished_at=?,details=? WHERE id=?",
                   (time.time(), safe_json(details), current["id"]))
        if terminal and row["mode"] == "eval":
            db.execute("INSERT INTO evals(id,task_id,run_id,name,status,details) VALUES(?,?,?,?,'verified',?)",
                       (uuid4().hex, task_id, run, row["title"], safe_json(details)))
        return stage_report(registry, task_id, step=step)


def _stage_decisions(db, selected, details):
    """Use event order across resumes, including approvals required before entry."""
    approvals = [details.get(key) for key in ("disposable", "plan", "reviews", "handoff")]
    rows = db.execute("""
        SELECT d.id,d.finding_id,json_extract(d.details,'$.scope') AS scope,d.verdict,d.reason
        FROM decisions d LEFT JOIN findings f ON f.id=d.finding_id AND f.task_id=d.task_id
        WHERE d.task_id=? AND (d.id IN (?,?,?,?) OR json_extract(f.details,'$.step')=?
          OR d.id IN (
            SELECT json_extract(details,'$.decision_id') FROM events
            WHERE task_id=d.task_id AND kind='decision'
              AND id > (SELECT id FROM events WHERE task_id=d.task_id AND kind='step_started'
                        AND json_extract(details,'$.step_id')=?)
              AND id < coalesce((SELECT id FROM events WHERE task_id=d.task_id AND kind='step_finished'
                                 AND json_extract(details,'$.step_id')=?),9223372036854775807)))
        ORDER BY d.rowid""", (selected["task_id"], *approvals, selected["name"], selected["id"], selected["id"]))
    return redact([dict(row) for row in rows])


def _stage_parent(db, step, database, until):
    """Only charge turns wholly contained in a stage with one unambiguous parent."""
    start = step["started_at"]
    sessions = db.execute("""SELECT s.thread_id,r.started_at,r.finished_at FROM sessions s
        JOIN runs r ON r.id=s.run_id AND r.task_id=s.task_id
        WHERE s.task_id=? AND s.run_id=?""", (step["task_id"], step["run_id"])).fetchall()
    if len(sessions) != 1 or not sessions[0]["thread_id"] or start is None or start >= until:
        return {}
    thread, begin, end = sessions[0]
    if begin is None or begin > start or (end is not None and end < until):
        return {}  # The stage must fit within a single run.
    if db.execute("""SELECT 1 FROM sessions s JOIN runs r ON r.id=s.run_id
                     WHERE s.thread_id=? AND r.id!=? AND r.started_at<?
                     AND (r.finished_at IS NULL OR r.finished_at>?)""",
                  (thread, step["run_id"], until, start)).fetchone():
        return {}
    events = [dict(type="mark", ts=start, thread=thread, step=step["name"], run_id=step["run_id"]),
              dict(type="finished", ts=until)]
    turns = usage.parent_turns(events, database=database)
    if any(turn["step"] != step["name"] for turn in turns):
        return {}
    totals = usage.summarize(turns)
    return dict(input_tokens=totals["inputTokens"], output_tokens=totals["outputTokens"],
                cached_tokens=totals["cachedInputTokens"])


def stage_report(registry, task_id, *, step=None, database=None):
    """Return the saved parent verdict and measured usage even after lease release."""
    task = registry.db.execute("SELECT mode FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not task:
        raise ValueError("unknown task")
    history, order = _steps(registry.db, task_id, task["mode"])
    if step is None and not history:
        return {"task_id": task_id, "mode": task["mode"], "next_step": order[0]}
    selected = next((s for s in reversed(history) if step is None or s["name"] == step), None)
    if not selected:
        raise ValueError("unknown step")
    agents = registry.db.execute("""SELECT a.id,a.role,a.status,a.request_id,a.work_item_id,a.attempt,
        a.t3_task_id,a.thread_id,a.model,a.provider,json_extract(a.details,'$.result') AS result,
        json_extract(a.details,'$.lens') AS lens,json_extract(a.details,'$.plan_id') AS plan_id,
        json_extract(a.details,'$.observed.executedModel') AS executed_model,
        json_extract(a.details,'$.disposition.reason') AS disposition
        FROM agents a WHERE a.step_id=? ORDER BY a.rowid""", (selected["id"],))
    agents = [dict(agent) for agent in agents]
    # Run totals can span multiple steps. Only explicitly attributed parent rows count.
    saved_usage = registry.db.execute("""
        SELECT agent_id,input_tokens,output_tokens,cost,duration_s,
               json_extract(details,'$.cachedInputTokens') AS cached_tokens
        FROM usage WHERE task_id=? AND (agent_id IN (SELECT id FROM agents WHERE step_id=?)
          OR (agent_id IS NULL AND coalesce(json_extract(details,'$.step_id')=?,
                                           json_extract(details,'$.step')=?)))""",
        (task_id, selected["id"], selected["id"], selected["name"]))
    measurements = {}
    for row in saved_usage:
        measurements.setdefault(row["agent_id"], []).append(dict(row))
    for agent in agents:
        saved = measurements.get(agent["id"], [])
        for key in ("input_tokens", "output_tokens", "cached_tokens", "cost", "duration_s"):
            agent[key] = analytics._total(saved, key)
    until = selected["finished_at"] if selected["finished_at"] is not None else time.time()
    if database is not None and None not in measurements:
        measurements[None] = [_stage_parent(registry.db, selected, database, until)]
    details = json.loads(selected["details"])
    return dict(task_id=task_id, mode=task["mode"], status=selected["status"],
                duration_s=until-selected["started_at"],
                agents=agents, child_usage=analytics._usage(agents),
                parent_usage=analytics._usage(measurements.get(None, [{}])),
                decisions=_stage_decisions(registry.db, selected, details), **details)


def finding(registry, task_id, owner, generation, *, severity, summary, agent_id=None, path=None, line=None):
    if severity not in ("critical", "major", "minor", "info", "blocker"):
        raise ValueError("invalid finding severity")
    if line is not None and (type(line) is not int or line <= 0 or not path):
        raise ValueError("invalid finding line")
    if path:
        dispatch._paths(Path(life.state(registry.db, task_id)["path"]), [path])
    event = dict(finding_id=uuid4().hex, severity=severity)
    with life.guard(registry, task_id, owner, generation, kind="finding", details=event) as (db, _):
        step = dispatch.active(db, task_id)
        if agent_id and not db.execute("SELECT 1 FROM agents WHERE id=? AND step_id=? AND status='completed'",
                                       (agent_id, step["id"])).fetchone():
            raise ValueError("expected a completed agent on this step")
        db.execute("""INSERT INTO findings(id,task_id,agent_id,severity,status,summary,path,line,details)
                      VALUES(?,?,?,?,'open',?,?,?,?)""",
                   (event["finding_id"], task_id, agent_id, severity, life._text(summary), path, line,
                    safe_json({"step": step["name"]})))
        return event


def verdict(registry, task_id, owner, generation, *, finding_id, verdict, reason):
    if verdict not in ("confirmed", "rejected", "fixed"):
        raise ValueError("expected parent finding verdict")
    row = life.state(registry.db, task_id)
    event = dict(finding_id=finding_id, verdict=verdict, reason=life._text(reason))
    proof = verification.snapshot(registry, task_id) if verdict == "fixed" else None
    with life.guard(registry, task_id, owner, generation, kind="verdict", details=event,
                    expected_fingerprint=proof["fingerprint"] if proof else None) as (db, _):
        verification.unchanged(db, row)
        if proof:
            dispatch.require_idle(db, task_id)
            event["verification_id"] = verification.require_green(registry, proof)
            started = _event_id(db, task_id, "check_started", "verification_id", event["verification_id"])
            opened = _event_id(db, task_id, "finding", "finding_id", finding_id)
            if started <= opened or db.execute("""SELECT 1 FROM events WHERE task_id=? AND id>? AND (
                    (kind='verdict' AND json_extract(details,'$.finding_id')=?
                                    AND json_extract(details,'$.verdict')='confirmed')
                    OR (kind='counter' AND json_extract(details,'$.counter')='verify_repairs')
                    OR (kind='plan' AND json_extract(details,'$.revision') IS NOT NULL)
                    OR (kind='agent_result' AND json_extract(details,'$.request_id') IN
                        (SELECT request_id FROM agents WHERE task_id=? AND role='fixer')))""",
                    (task_id, started, finding_id, task_id)).fetchone():
                raise ValueError("full verification must start after the finding, confirmation and repairs")
        changed = db.execute("""UPDATE findings SET status=? WHERE id=? AND task_id=?
                              AND status IN ('open','confirmed')""", (verdict, finding_id, task_id))
        if not changed.rowcount:
            raise ValueError("expected open finding")
        db.execute("INSERT INTO decisions(id,task_id,finding_id,verdict,reason,details) VALUES(?,?,?,?,?,?)",
                   (uuid4().hex, task_id, finding_id, verdict, event["reason"], safe_json(event)))
        return event


def _increment(db, step, counter):
    details = json.loads(step["details"])
    counts = details.setdefault("counters", {})
    n = counts.get(counter, 0)+1
    if n > COUNTERS[counter]:
        raise ValueError("counter limit exhausted")
    counts[counter] = n
    db.execute("UPDATE steps SET details=? WHERE id=?", (safe_json(details), step["id"]))
    return n


def bump(registry, task_id, owner, generation, *, counter, reason):
    if counter not in COUNTERS:
        raise ValueError("unknown counter")
    event = {"counter": counter, "reason": life._text(reason)}
    with life.guard(registry, task_id, owner, generation, kind="counter", details=event) as (db, _):
        step = dispatch.active(db, task_id)
        n = _increment(db, step, counter)
        return dict(event, step=step["name"], value=n, limit=COUNTERS[counter])
