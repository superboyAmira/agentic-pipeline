"""Local packet coordination. Only the parent submits launches and decides findings."""
import json
import sqlite3
import time

from . import (budgets, dispatch, guidance, lifecycle as life, receipts, review_packet,
               review_transport as transport, reviews, usage, workflow)
from .privacy import REDACTED, redact, safe_json


def _key(role, lens):
    return f"{role}/{lens}" if lens else role


def _selection(registry, row, step, snapshot=None):
    db, task = registry.db, row["task_id"]
    name = step["name"]
    if name not in dispatch.REVIEW:
        raise ValueError("expected an active review step")
    requirements = life.requirements(registry, task)
    adaptive = name == "5" and requirements.get("review_policy", {}).get("level") == "adaptive"
    # An empty guidance snapshot means a prerequisite took priority over coverage.
    deferred = adaptive and snapshot is not None and not snapshot
    if not requirements.get("routing_v1", {}).get("review_packet_v1"):
        raise ValueError("review commands require packet reviews")
    required = ([_key("plan-review", lens) for lens in dispatch.PLAN_LENSES]
                if name == "3" else list(dispatch.REVIEW[name]))
    active = []
    unresolved = []
    for job in dispatch.outstanding(db, task):
        details = json.loads(job["details"])
        item = dict(request_id=job["request_id"], status=job["status"],
                    key=_key(job["role"], details.get("lens")))
        if job["status"] in ("dispatch_pending", "running"):
            active.append(item)
        else:
            unresolved.append(dict(item, outcome=review_packet.outcome(db, job)))
    if snapshot is None and unresolved:
        raise ValueError("reconcile or discard outstanding review results first")
    if deferred:
        before, done, carried, credited = None, set(), [], []
    elif snapshot:
        before = snapshot["before"]
        done, carried = snapshot["done"], snapshot["carried"]
        credited, eligible = snapshot["credited"], snapshot["eligible"]
    else:
        # Guidance can stop before the review gate, for example on a live request.
        before = dispatch.inputs(registry, row)
        carried, credited, eligible = [], [], []
        done = workflow.review_coverage(registry, row, step, before, reused=carried, credited=credited,
                                        eligible=eligible)
    missing = [key for key in required if key not in done]
    waiting = [] if deferred else [key for key in missing if not any(job["key"] == key for job in active)]
    retries = {}
    for key in waiting:
        role, _, lens = key.partition("/")
        plan = before["review_context_v1"]["plan"] if lens else None
        prior, _, attempts = dispatch.attempt_history(db, row, step["id"], role, None, before,
                                                       lens=lens or None, plan=plan)
        details = dict(before=before, lens=lens or None, plan_id=plan)
        retry, _ = budgets.review_retry(db, requirements, role, prior, details, attempts)
        if retry and ("cause" in retry or not retry["allowed"]):
            retries[key] = dict(retry, missing=review_packet.amendment(db, prior, before, lens or None))
            if "cause" in retry and "strategy" not in retry:
                retries[key]["suggested_strategy"] = budgets._REVIEW_STRATEGIES[retry["cause"]]
    state = dict(task_id=task, step=name, required=required, reviewed=sorted(done), carried=carried,
                 missing=missing, active=active, unresolved=unresolved, waiting=waiting, retries=retries)
    if adaptive and not deferred:
        state.update(eligible_carries=eligible, fresh_required=[key for key in missing if key not in eligible])
    return state, before, credited


def next_review(registry, task_id, *, include_summary=False):
    snapshot = {}
    advice = guidance.next_action(registry, task_id, view="compact", review=snapshot)
    row = life.state(registry.db, task_id)
    step = dispatch.active(registry.db, task_id)
    state, _, credited = _selection(registry, row, step, snapshot)
    for key in ("next_action", "request_id", "taskId", "finding_id", "remaining", "review_policy", "stalled"):
        if key in advice:
            state[key] = advice[key]
    if include_summary:
        state["reviews"] = [dict(agent_id=job["id"], key=_key(job["role"], details.get("lens")),
                                 summary=receipts.parse(details["summary"])["summary"])
                            for job, details in credited]
        state["finding_groups"] = workflow._finding_groups(registry.db, step)
        state["fix_groups"] = workflow.fix_groups(registry.db, task_id)
        state["decisions"] = workflow._stage_decisions(registry.db, step, json.loads(step["details"]))
        # Suggested matches are independent of the parent's explicit duplicate links.
        matches = {}
        for finding in registry.db.execute("""SELECT id,path,line,summary FROM findings
                WHERE task_id=? AND json_extract(details,'$.step')=? ORDER BY rowid""", (task_id, step["name"])):
            key = (finding["path"], finding["line"], " ".join(finding["summary"].casefold().split()))
            matches.setdefault(key, []).append(finding["id"])
        state["possible_duplicates"] = [ids for ids in matches.values() if len(ids) > 1]
    return state


def _output(state, compact):
    """Project only parent output after reservation and coverage checks."""
    if not compact:
        return state
    result = {k: v for k, v in state.items() if k not in ("required", "reviewed")}
    if "requests" in state:
        result["requests"] = []
        for job in state["requests"]:
            submission = "review_setup" if "review_setup" in job else "launch"
            fields = ("request_id", "agent_id", "role", "lens", "review_packet_v1", submission)
            result["requests"].append({k: job[k] for k in fields if k in job})
        return result
    result["reviews"] = []
    for review in state["reviews"]:
        report = redact(review["summary"])
        preview = dict(review, summary=report[:512])
        # Cutting a computed assignment can make safe_json expand its partial value.
        if len(redact(preview["summary"])) > 512:
            preview["summary"] = REDACTED
        if preview["summary"] != report:
            preview["truncated"] = True
        result["reviews"].append(preview)
    return result


def summary(registry, task_id, *, compact=False):
    return _output(next_review(registry, task_id, include_summary=True), compact)


def prepare(registry, task_id, owner, generation, *, capabilities, host_workspace, review_transport="direct",
            estimate=None, role=None, lens=None, request_id=None, batch=False, compact=False,
            exact_delegation=False, **options):
    """Commit one independently fenced request at a time. Never resubmit active requests."""
    db = registry.db
    row = life.state(db, task_id)
    life._check_owner(row, owner, generation)
    step = dispatch.active(db, task_id)
    dispatch._host_root(row, host_workspace)
    state, before, _ = _selection(registry, row, step)
    if review_transport == "auto":
        review_transport = "direct" if exact_delegation is True else "ready"
    if lens and role not in (None, "plan-review"):
        raise ValueError("only plan-review accepts a lens")
    choices = []
    for key in state["waiting"]:
        selected, _, assigned = key.partition("/")
        retry = state["retries"].get(key, {})
        if request_id is not None and (not request_id or retry.get("request_id") != request_id):
            continue
        if (role is not None and role != selected) or (lens and lens != assigned):
            continue
        if batch and (retry.get("strategy") or not retry.get("allowed", True)):
            continue
        choices.append((key, selected, assigned or None))
    state["requests"] = []
    if not choices:
        if batch:
            return _output(state, compact)
        raise ValueError("no matching outstanding review or retry")
    limits = life.budget_limits(row["details"]["budgets"])
    if batch and len(state["active"]) >= limits["max_parallel"]:
        return _output(state, compact)
    capacity = budgets.group_capacity(db, row, estimate, source=usage.observations(registry, task_id),
                                      maximum=len(choices) if batch else 1,
                                      agent_cost=2 if review_transport == "ready" else 1)["capacity"]
    if not capacity:
        raise ValueError("task dispatch budget exhausted")
    for key, selected, assigned in choices[:capacity]:
        retry_id = state["retries"].get(key, {}).get("request_id")
        try:
            job = dispatch.reserve(registry, task_id, owner, generation, role=selected, lens=assigned,
                                   capabilities=capabilities, host_workspace=host_workspace, estimate=estimate,
                                   review_transport=review_transport, expected_review=(step["id"], before, retry_id),
                                   **options)
        except (ValueError, OSError, sqlite3.Error, TypeError, OverflowError, RuntimeError) as exc:
            if not state["requests"]:
                raise
            state.update(error=str(exc) if isinstance(exc, ValueError) else type(exc).__name__,
                         failed=key, recovery="review-next")
            break
        if key in state["retries"]:
            job["review_retry"] = state["retries"][key]
        state["requests"].append(job)
        state["active"].append(dict(request_id=job["request_id"], status="dispatch_pending", key=key))
        state["waiting"].remove(key)
    return _output(state, compact)


def _fields(raw, keys):
    if not isinstance(raw, dict) or raw.keys() != set(keys):
        raise ValueError("invalid review observation fields")


def _receipt(raw):
    fields = receipts.project(raw)
    if any(key.startswith("review") for key in fields["host"]):
        raise ValueError("expected native observations without precomputed review proof")
    return fields


def _activity(raw, target, fields):
    return transport.activity(raw["thread"], raw["items"], truncated=raw["truncated"],
                              target=target, observed=fields["observed"])


def _setup(raw, target):
    _fields(raw, ("receipt", "arguments", "thread", "items", "truncated"))
    fields = _receipt(raw["receipt"])
    if fields.pop("summary") not in (None, "READY"):
        raise ValueError("invalid READY reply")
    return dict(fields, submission=transport.submission(raw["arguments"]), activity=_activity(raw, target, fields))


def _record_setup(registry, row, job, details, setup, rejection=None):
    """Charge once. A deferred send can obtain authorization on a later fenced replay."""
    ids = setup["identities"]
    with registry.allocation_lock(), life._live(registry, row) as db:
        if dispatch._job(db, job["task_id"], job["request_id"])[0] != job:
            raise ValueError("concurrent READY transition")
        previous = receipts.saved_setup(db, job, details)
        if previous is not None:
            if not transport.exact({k: v for k, v in previous.items() if k != "blocked"}, setup):
                raise ValueError("conflicting READY setup")
            if previous.get("blocked") not in (None, "budget"):
                return previous["blocked"]
            blocker = rejection or budgets.ready_blocker(registry, row, job, setup)
            if not blocker and previous.get("blocked") == "budget":
                life._record(registry, db, row, "review_send_authorized",
                             dict(request_id=job["request_id"], agent_id=job["id"]))
            return blocker
        receipts.unique(registry, job, ids)
        blocker = rejection or budgets.ready_blocker(registry, row, job, setup)
        if blocker:
            setup["blocked"] = rejection or "budget"
        details["review_setup_v2"] = setup
        db.execute("""UPDATE agents SET thread_id=?,environment_id=?,details=?,updated_at=? WHERE id=?""",
                   (ids["thread_id"], ids.get("environment_id"), safe_json(details), time.time(), job["id"]))
        usage.save(db, job, setup["settlement"]["reported"], usage.duration(setup["settlement"]))
        life._record(registry, db, row, "review_setup", dict(
            request_id=job["request_id"], agent_id=job["id"], review_setup_v2=setup))
        return blocker


def ingest(registry, task_id, owner, generation, *, request_id, phase):
    """Project actual submitted arguments and native activity, then use the normal receipt gate."""
    row = life.state(registry.db, task_id)
    life._check_owner(row, owner, generation)
    job, details = dispatch._job(registry.db, task_id, request_id)
    method = details.get("review_packet_v1", {}).get("transport_v2")
    if method not in transport.METHODS or not reviews._reserved(registry.db, job, details):
        raise ValueError("expected a verified review reservation")
    raw = receipts.read()
    if phase == "setup":
        if (method != "ready" or job["status"] != "dispatch_pending" or job["run_id"] != row["run_id"]
                or job["generation"] != generation):
            raise ValueError("expected a pending READY review")
        args = (details["launch"], job["role"], details.get("lens"), transport.parent_thread(registry.db, row))
        rejection = None
        try:
            setup = transport.verify_setup(_setup(raw, details["launch"]["target"]), *args)
        except ValueError:
            # A wrong reply or unusable activity can still prove a billable native turn.
            if not isinstance(raw, dict) or "receipt" not in raw or "arguments" not in raw:
                raise
            evidence = dict(_receipt(raw["receipt"]), submission=transport.submission(raw["arguments"]))
            setup = transport.setup_settlement(evidence, *args)
            rejection = "settled setup did not prove a clean READY reply"
        try:
            if details["before"] != dispatch.inputs(registry, row):
                rejection = "changed READY review inputs"
        except (OSError, ValueError):
            rejection = "unavailable READY review inputs"
        blocker = _record_setup(registry, row, job, details, setup, rejection)
        if blocker:
            raise ValueError(blocker)  # Commit the charge before reporting the refusal.
        return dict(request_id=request_id, send=transport.send_request(details["launch"],
                                                                       setup["identities"]["thread_id"]))
    if phase == "running":
        keys = ("receipt", "arguments")
        _fields(raw, (*keys, "started") if method == "ready" else keys)
        fields = _receipt(raw["receipt"])
        delivery = dict(submission=transport.submission(raw["arguments"]))
        if method == "ready":
            if "review_setup_v2" not in details:
                raise ValueError("missing recorded READY setup")
            delivery.update(started=raw["started"])
        fields["host"]["reviewDeliveryV2"] = delivery
    else:
        if not isinstance(raw, dict) or "receipt" not in raw:
            raise ValueError("missing review receipt")
        fields = _receipt(raw["receipt"])
        if fields["host"].get("status") == "completed":
            _fields(raw, ("receipt", "thread", "items", "truncated"))
            fields["host"]["reviewActivityV2"] = _activity(raw, details["launch"]["target"], fields)
        else:
            _fields(raw, ("receipt",))
    return dispatch.record(registry, task_id, owner, generation, request_id=request_id, structured=True,
                           status="running" if phase == "running" else None, **fields)
