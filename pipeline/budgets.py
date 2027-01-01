"""Task-bound dispatch quotas. Reservations do not interrupt a running provider."""
import json
import time

from . import batch, lifecycle as life, reviews, t3, usage
from .registry import active_slots

_DIMENSIONS = dict(total="max_tokens", input="max_input_tokens", output="max_output_tokens",
                   uncached_input="max_uncached_input_tokens")


def available(slots, seconds=None):
    return slots > 0 and (seconds is None or seconds > 0)


def time_left(started, maximum, now):
    return None if maximum is None else max(0, maximum - (now - started))


def retry_allowed(attempts, maximum):
    """The initial dispatch is free of the retry quota."""
    return attempts <= maximum


def token_blocker(remaining):
    """Only for a capped dimension. Missing measurements require refresh."""
    if remaining is None:
        return "unknown"
    return "exhausted" if remaining <= 0 else None


def _allowance(db, row):
    values = life.budget_limits(row["details"]["budgets"])
    count, started = db.execute("""SELECT count(a.id),t.created_at FROM tasks t
                                   LEFT JOIN agents a ON a.task_id=t.id WHERE t.id=?""",
                                (row["task_id"],)).fetchone()
    if not available(values["max_agents"] - count, time_left(started, values["max_seconds"], time.time())):
        raise ValueError("task dispatch budget exhausted")
    return values, values["max_agents"] - count


def limits(db, row):
    return _allowance(db, row)[0]


def _amounts(inputs, outputs, cached):
    def valid(n):
        return type(n) is int and 0 <= n < 2**63

    inputs = inputs if valid(inputs) else None
    outputs = outputs if valid(outputs) else None
    total = inputs + outputs if None not in (inputs, outputs) else None
    uncached = inputs - cached if inputs is not None and valid(cached) and cached <= inputs else None
    return dict(input=inputs, output=outputs, total=total, uncached_input=uncached)


def _measurements(db, task_id, source):
    """Overlay the rows a refresh would replace, without modifying the registry."""
    replaced = set()
    task_row = db.execute("SELECT details FROM tasks WHERE id=?", (task_id,)).fetchone()
    parent_route = json.loads(task_row[0]).get("routing_v1", {}).get("parent") if task_row else None
    parent = (dict(model=parent_route["model"], provider=parent_route["providerInstanceId"], details=None)
              if isinstance(parent_route, dict) and parent_route.get("model") and parent_route.get("providerInstanceId")
              else dict(model=t3._ASTRA[1], provider=t3._ASTRA[0], details=None))
    for job, run_id, metrics in usage.changes(db, task_id, source):
        agent_id = job["id"] if job is not None else None
        replaced.add((run_id, agent_id))
        yield run_id, agent_id, job if job is not None else parent, metrics
    for row in db.execute("""SELECT u.*,a.model,a.provider,a.details AS agent_details FROM usage u LEFT JOIN agents a
                             ON a.id=u.agent_id AND a.task_id=u.task_id
                             WHERE u.task_id=?""", (task_id,)):
        if (row["run_id"], row["agent_id"]) in replaced:
            continue
        job = parent if row["agent_id"] is None else dict(
            model=row["model"], provider=row["provider"], details=row["agent_details"])
        metrics = dict(json.loads(row["details"]), inputTokens=row["input_tokens"], outputTokens=row["output_tokens"])
        yield row["run_id"], row["agent_id"], job, metrics


def balance(db, task_id, *, source=None):
    """Count one observation per terminal attempt and each attributed parent row.

    A missing legacy reservation is unknown. A confirmed non-launch costs nothing.
    Counters for unbound parents are unavailable and reported separately in stats.
    """
    limits = life.budget_limits(json.loads(db.execute(
        "SELECT details FROM tasks WHERE id=?", (task_id,)).fetchone()[0]).get("budgets", {}))
    result = {k: dict(limit=limits.get(v), consumed=0, reserved=0, unknown=0)
              for k, v in _DIMENSIONS.items()}

    def account(kind, amounts):
        for name, entry in result.items():
            value = amounts.get(name)
            if type(value) is int and value >= 0:
                entry[kind] += value
            else:
                entry["unknown"] += 1

    agents = {}
    parents = set()
    for run_id, key, job, metrics in _measurements(db, task_id, source):
        amounts = _amounts(metrics.get("inputTokens"), metrics.get("outputTokens"), metrics.get("cachedInputTokens"))
        if metrics.get("conflict") or usage.route_mismatch(
                job["model"], metrics, provider=job["provider"], details=job["details"]):
            amounts = {}
        if key is None:
            parents.add(run_id)
            account("consumed", amounts)
        else:
            agents[key] = amounts if key not in agents or agents[key] == amounts else {}
    # Legacy child-only tasks have no parent binding. Once metering is bound,
    # omission of a later thread ID cannot remove that run from a hard quota.
    sessions = db.execute("SELECT run_id,thread_id FROM sessions WHERE task_id=?", (task_id,)).fetchall()
    if any(thread for _, thread in sessions):
        for run in {key for key, _ in sessions} - parents:
            account("consumed", {})
    for key, status, raw in db.execute("SELECT id,status,details FROM agents WHERE task_id=?", (task_id,)):
        if status in ("dispatch_pending", "running"):
            account("reserved", json.loads(raw).get("reservation_v1", {}))
        elif status != "not_dispatched":
            details = json.loads(raw)
            if details.get("route_mismatch") or "route mismatch" in details.get("problems", []):
                account("consumed", {})
            else:
                account("consumed", agents.get(key, {}))
    for entry in result.values():
        entry["remaining"] = (None if entry["unknown"] or entry["limit"] is None else
                              entry["limit"] - entry["consumed"] - entry["reserved"])
    return result


def reserve(db, task_id, estimate):
    """An omitted estimate exclusively reserves the remaining hard allowance."""
    return _estimate(balance(db, task_id), estimate)


def _estimate(entries, estimate):
    if estimate is not None and (not isinstance(estimate, dict) or not estimate
            or estimate.keys() - {"inputTokens", "outputTokens", "cachedInputTokens"}
            or any(type(v) is not int or not 0 <= v < 2**63 for v in estimate.values())
            or estimate.get("cachedInputTokens", 0) > estimate.get("inputTokens", 0)):
        raise ValueError("invalid dispatch estimate")
    values = estimate or {}
    amounts = _amounts(values.get("inputTokens"), values.get("outputTokens"),
                       values.get("cachedInputTokens", 0))
    for name, entry in entries.items():
        if entry["limit"] is None:
            continue
        left = entry["remaining"]
        blocker = token_blocker(left)
        if blocker == "unknown":
            raise ValueError(f"unknown {name} budget usage, refresh measurements")
        if estimate is None:
            amounts[name] = left
        if blocker or not amounts[name] or amounts[name] > left:
            raise ValueError(f"{name} budget exhausted or missing estimate")
    return amounts


def group_capacity(db, row, estimate=None, *, source=None):
    """Preview identical per-member estimates against one metering snapshot."""
    values, agents = _allowance(db, row)
    task_id = row["task_id"]
    parallel = values["max_parallel"] - len(active_slots(db, task_id))
    if not available(parallel):
        raise ValueError("parallel budget exhausted")
    entries = balance(db, task_id, source=source)
    reservation = _estimate(entries, estimate)
    remaining = {k: v["remaining"] for k, v in entries.items() if v["limit"] is not None}
    capacity = min(batch.MAX_WRITERS, agents, parallel, *(left // reservation[k] for k, left in remaining.items()))
    return dict(capacity=capacity, agents=agents, parallel=parallel, remaining=remaining,
                limits=values, reservation=reservation)


def progress(metrics, *, unchanged_writer=False):
    tools, repeats = metrics.get("tools") or 0, metrics.get("repeats") or 0
    if tools >= 200 or repeats >= 5:
        return "stop"
    if repeats >= 3:
        return "change_approach"
    if tools >= 100:
        return "reassess"
    if (metrics.get("toolsWithoutEdits") or 0) >= 30 or unchanged_writer and tools >= 30:
        return "check_progress"
    return None


def backoff(db, step_id, role, item_id, details, retry_reason):
    """Scope retries to the work item (including fixer switches), or role/lens."""
    history = []
    excerpts = "excerpts" in details.get("review_packet_v1", {}).get("required", [])
    for job in db.execute("""SELECT * FROM agents WHERE step_id=? AND work_item_id IS ?
                             AND (work_item_id IS NOT NULL OR role=?) ORDER BY rowid DESC""",
                          (step_id, item_id, role)):
        previous = json.loads(job["details"])
        if any(previous.get(k) != details.get(k) for k in ("lens", "plan_id")):
            continue
        if job["status"] in ("completed", "not_dispatched"):
            break
        if history and any(history[0][1].get(k) != previous.get(k) for k in ("result", "problems", "before")):
            break
        history.append((job, previous))
        if len(history) == 2 and not excerpts:
            break
    if not history:
        return
    latest = history[0][1]
    if len(history) >= 2 or latest.get("progress") in ("stop", "change_approach"):
        changed = details["before"] != latest.get("before")
        if details["scope"] and isinstance(latest.get("before"), list):
            old, new = dict(latest["before"]), dict(details["before"])
            changed = any(old.get(path) != new.get(path) for path in details["scope"])
        elif not changed and retry_reason and excerpts:
            changed = reviews.adds_context(db, history, details)
        if not retry_reason or not changed:
            raise ValueError("repeated blocker requires a reason and new verified inputs")
        details["retry_reason"] = life._text(retry_reason)
