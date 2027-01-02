"""Task-bound dispatch quotas. Reservations do not interrupt a running provider."""
import json
import time

from . import batch, lifecycle as life, review_packet, reviews, routing, t3, usage
from .registry import active_slots

_DIMENSIONS = dict(total="max_tokens", input="max_input_tokens", output="max_output_tokens",
                   uncached_input="max_uncached_input_tokens")
_REVIEW_RETRIES = dict(delivery=3, invalid_reply=2, missing_evidence=2)
_REVIEW_STRATEGIES = dict(delivery="change review transport or use an authorized fallback",
                          invalid_reply="use reinforced reply instructions",
                          missing_evidence="supply new verified excerpts or resolve packet gaps")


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


def agent_count(db, task_id):
    return db.execute("""SELECT count(*) + count(CASE
                         WHEN json_extract(details,'$.review_packet_v1.transport_v2')='ready' THEN 1
                         END) FROM agents WHERE task_id=?""", (task_id,)).fetchone()[0]


def _allowance(db, row, *, agent_cost=1):
    values = life.budget_limits(row["details"]["budgets"])
    count = agent_count(db, row["task_id"])
    started = db.execute("SELECT created_at FROM tasks WHERE id=?", (row["task_id"],)).fetchone()[0]
    if (values["max_agents"] - count < agent_cost
            or not available(agent_cost, time_left(started, values["max_seconds"], time.time()))):
        raise ValueError("task dispatch budget exhausted")
    return values, values["max_agents"] - count


def limits(db, row, *, agent_cost=1):
    return _allowance(db, row, agent_cost=agent_cost)[0]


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


def balance(db, task_id, *, source=None, sending=None):
    """Count one observation per terminal attempt and each attributed parent row.

    A missing legacy reservation is unknown. An unsent review can still have a settled setup.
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
        details = json.loads(raw)
        if status in ("dispatch_pending", "running"):
            if key == sending:
                continue  # The send gate replaces its own reservation with settled setup spend.
            reservation = details.get("reservation_v1", {})
            if details.get("review_setup_v2"):
                # READY estimates cover both turns. Move the measured portion to spent.
                spent = agents.get(key, {})
                account("consumed", spent)
                reservation = {k: max(0, v - (spent.get(k) or 0)) for k, v in reservation.items()
                               if type(v) is int}
            account("reserved", reservation)
        elif status != "not_dispatched" or details.get("review_setup_v2") or key in agents:
            if details.get("route_mismatch") or "route mismatch" in details.get("problems", []):
                account("consumed", {})
            else:
                account("consumed", agents.get(key, {}))
    for entry in result.values():
        entry["remaining"] = (None if entry["unknown"] or entry["limit"] is None else
                              entry["limit"] - entry["consumed"] - entry["reserved"])
    return result


def ready_blocker(registry, row, job, setup):
    """Recheck elapsed time and hard caps before authorizing the already reserved review."""
    db, task = registry.db, row["task_id"]
    limits = life.budget_limits(row["details"]["budgets"])
    if any(limits.get(key) is not None for key in life.TOKEN_LIMITS):
        reservation = json.loads(job["details"]).get("reservation_v1", {})
        entries = balance(db, task, source=usage.observations(registry, task), sending=job["id"])
        counts = setup["settlement"]["reported"]
        spent = _amounts(counts["inputTokens"], counts["outputTokens"], counts["cachedInputTokens"])
        for name, entry in entries.items():
            if entry["limit"] is None:
                continue
            if spent[name] is None or entry["remaining"] is None or type(reservation.get(name)) is not int:
                return f"unknown {name} budget usage after READY setup"
            if spent[name] >= min(entry["remaining"], reservation[name]):
                return f"{name} budget exhausted after READY setup"
    started = db.execute("SELECT created_at FROM tasks WHERE id=?", (task,)).fetchone()[0]
    if time_left(started, limits["max_seconds"], time.time()) == 0:
        return "task time budget exhausted after READY setup"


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


def group_capacity(db, row, estimate=None, *, source=None, maximum=batch.MAX_WRITERS, agent_cost=1):
    """Preview identical per-member estimates against one metering snapshot."""
    values, agents = _allowance(db, row)
    task_id = row["task_id"]
    parallel = values["max_parallel"] - len(active_slots(db, task_id))
    if not available(parallel):
        raise ValueError("parallel budget exhausted")
    entries = balance(db, task_id, source=source)
    reservation = _estimate(entries, estimate)
    remaining = {k: v["remaining"] for k, v in entries.items() if v["limit"] is not None}
    capacity = min(maximum, agents // agent_cost, parallel, *(left // reservation[k] for k, left in remaining.items()))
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


def _review_failure(job, event):
    outcome = event.get("review_result_v1", {})
    violation = outcome.get("violation")
    problems = set(event.get("problems", ()))
    if (event.get("review_delivery_failed_v1")
            or violation in ("delivery", "permission request or cancellation") or problems - {"missing result"}
            or not usage._completed_settlement(job, event.get("settlement_v1"))):
        return "delivery"
    if "missing result" in problems:
        return "invalid_reply"
    if not event.get("executed_model"):
        return "delivery"
    if violation or outcome.get("legacy"):
        return "invalid_reply"
    if job["status"] == event.get("status") == "completed" and outcome.get("complete") is True:
        return None
    return "missing_evidence"


def review_retry(db, requirements, role, prior, details, attempts):
    """Read the budget and repeated failures for the proposed packet input."""
    policy = requirements.get("review_retries_v1")
    if (not policy or role not in routing.REVIEWS
            or "review_context_v1" not in details["before"]):
        return None, []

    def material(before):
        return {k: v for k, v in before.items() if k not in ("run_id", "generation")}

    identity = (details.get("lens"), details.get("plan_id"), material(details["before"]))
    failures = {cause: [] for cause in _REVIEW_RETRIES}
    last = None
    for job in prior:
        previous = json.loads(job["details"])
        if not isinstance(previous["before"], dict) or identity != (
                previous.get("lens"), previous.get("plan_id"), material(previous["before"])):
            continue
        event = review_packet.terminal_event(db, job)
        cause = _review_failure(job, event)
        if cause is not None:
            failures[cause].append((job, previous))
            if last is None:
                last = cause, job["request_id"], event.get("progress")

    remaining = {cause: max(0, limit - max(0, len(failures[cause]) - 1))
                 for cause, limit in _REVIEW_RETRIES.items()}
    cap = policy["aggregate"]
    aggregate = None if cap is None else max(0, cap - max(0, attempts - 1))
    retry = dict(remaining=remaining, aggregate=aggregate, allowed=cap is None or retry_allowed(attempts, cap))
    if last is None:
        return retry, []
    cause, request, progress = last
    history = failures[cause]
    retry.update(cause=cause, request_id=request, allowed=retry["allowed"] and remaining[cause] > 0)
    if len(history) >= 2 or progress in ("stop", "change_approach"):
        retry["strategy"] = _REVIEW_STRATEGIES[cause]
    return retry, history


def review_backoff(db, retry, history, details, retry_reason):
    if not retry.get("strategy"):
        return
    latest = history[0][1]
    packet, previous = details["review_packet_v1"], latest["review_packet_v1"]
    changed = False
    if retry_reason and all(reviews._reserved(db, job, old) for job, old in history):
        if retry["cause"] == "delivery":
            method, old_method = packet.get("transport_v2"), previous.get("transport_v2")
            changed = ((method is not None and method != old_method)
                       or (method == old_method and details["launch"]["target"] != latest["launch"]["target"]))
        elif retry["cause"] == "invalid_reply":
            changed = packet.get("reinforced_reply") is True and not previous.get("reinforced_reply")
        else:
            changed = (set(previous["gaps"]) - set(packet["gaps"])
                       or set(packet.get("acknowledged_gaps", ())) - set(previous.get("acknowledged_gaps", ()))
                       or reviews.adds_context(db, history, details))
    if not changed:
        raise ValueError(f"repeated blocker requires a reason and changed strategy. To retry, {retry['strategy']}")
    details["retry_reason"] = life._text(retry_reason)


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
