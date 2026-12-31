"""Task-window measurements. Missing or ambiguous intervals never count as zero."""
from collections import Counter, defaultdict
import json
import math

from . import dispatch, lifecycle, receipts, recovery, routing, t3
from .privacy import REDACTED
from .registry import change_blockers

REVIEW = ("5", "6", "7", "8")


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def valid_window(start, end):
    return _number(start) and _number(end) and start <= end


def union_seconds(intervals):
    """Measure overlapping intervals once. Do not approximate missing endpoints."""
    if not intervals or any(not valid_window(a, b) for a, b in intervals):
        return None
    total, previous = 0, None
    for start, end in sorted(intervals):
        if previous is None or start >= previous:
            total += end - start
        elif end > previous:
            total += end - previous
        previous = max(end, previous) if previous is not None else end
    return total


def concurrency(intervals):
    """Sweep half-open native runs. Triple overlap contributes once to wall time."""
    seconds = union_seconds(intervals)
    if seconds is None:
        return dict(active_s=None, peak=None, overlap_s=None)
    edges = Counter()
    for start, end in intervals:
        edges[start] += 1
        edges[end] -= 1
    active = peak = overlap = 0
    previous = None
    for stamp, delta in sorted(edges.items()):
        if active >= 2:
            overlap += stamp - previous
        active += delta
        peak = max(active, peak)
        previous = stamp
    return dict(active_s=seconds, peak=peak, overlap_s=overlap)


def group_status(db, task_id, group):
    key = group["group_id"]
    states = dispatch.submission_state(db, task_id, key)
    events = {r[0] for r in db.execute("""SELECT kind FROM events WHERE task_id=?
        AND kind IN ('accepted','integration_intent_v1','integration_finished_v1')
        AND json_extract(details,'$.group_id')=?""", (task_id, key))}
    if "accepted" in events:
        state = "accepted"
    elif "ambiguous" in states.values():
        state = "ambiguous"
    elif any(s not in ("unsent", "running", "completed") for s in states.values()):
        state = "failed"
    elif "running" in states.values():
        state = "running"
    elif "unsent" in states.values():
        state = "reserved"
    elif "integration_finished_v1" in events:
        state = "integrated"
    elif "integration_intent_v1" in events:
        state = "integrating"
    else:
        state = "settled"
    method = ("individual patches" if group["mode"] == "isolated" else
              "collective" if group["collective"] else
              "host changedFiles" if group["require_changed_files"] else "single writer delta")
    return dict(group_id=key, run_id=group["run_id"], mode=group["mode"], reason=group["reason"],
                attribution=method, warning=group.get("attribution"), state=state, submissions=states,
                positions=[m["number"] for m in group["members"]],
                patch_checks=(group.get("worktree") or {}).get("only"))


def execution_status(db, task_id):
    row = db.execute("SELECT json_extract(details,'$.execution') FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not row:
        raise ValueError("unknown task")
    latest = db.execute("""SELECT details FROM events WHERE task_id=? AND kind='execution_group_v1'
                           ORDER BY id DESC LIMIT 1""", (task_id,)).fetchone()
    blockers = change_blockers(db, task_id)
    return dict(policy=json.loads(row[0]) if row[0] else None,
                group=group_status(db, task_id, json.loads(latest[0])) if latest else None,
                unresolved_changes=[j["request_id"] for j in blockers[:12]], more_changes=len(blockers) > 12)


def settlements(db, task_id):
    """Keep the ordered takeover and result evidence for each unique request."""
    records = defaultdict(list)
    owners = {}
    for task, run, generation, kind, raw in db.execute("""SELECT e.task_id,e.run_id,r.generation,e.kind,e.details
            FROM events e LEFT JOIN runs r ON r.id=e.run_id AND r.task_id=e.task_id AND r.generation=e.generation
            WHERE (? IS NULL OR e.task_id=?) AND (e.kind IN ('new','resume')
            OR e.kind='agent_result' AND json_type(e.details,'$.settlement_v1')='object')
            ORDER BY e.id""", (task_id, task_id)):
        if kind == "new":
            owners[task] = (run, generation) if task not in owners else None
            continue
        event = json.loads(raw)
        if not isinstance(event, dict):
            event = {}
        # Follow every handoff, including resumes with no unresolved jobs. A
        # broken chain cannot authenticate this or any later adoption.
        if kind == "resume":
            if (not run or type(generation) is not int or not isinstance(event.get("jobs"), list)
                    or owners.get(task) != (event.get("previous_run"), generation - 1)):
                owners[task] = None
            else:
                owners[task] = (run, generation)
        if owners.get(task) != (run, generation):
            generation = None
        jobs = event.get("jobs") if kind == "resume" else [event]
        if not isinstance(jobs, list):
            continue
        for job in jobs:
            if isinstance(job, dict) and isinstance(job.get("request_id"), str):
                records[task, job["request_id"]].append((kind, run, generation, event.get("previous_run"), job))
    return records


def _settlement(agent, details, events):
    """An adoption may complete or replay exactly one matching takeover proof."""
    if not events or len(events) > 2:
        return
    kind, run, generation, previous, proof = events[0]
    if kind == "agent_result":
        if len(events) == 1 and run == agent["run_id"] and not proof.get("adopt"):
            return proof["settlement_v1"]
        return
    if kind != "resume" or previous != agent["run_id"] or not run or run == previous or generation is None:
        return
    recovered = proof.get("settlement_v1")
    try:
        t3.terminal_result(proof)
        identities = receipts.identities(agent, proof)
    except ValueError:
        return
    if recovered is not None and (not isinstance(recovered, dict) or not receipts.complete(agent, proof, identities)
                                  or recovered.get("host_status") != proof["status"]):
        return
    if len(events) == 1:
        return recovered
    kind, owner, result_generation, _, result = events[1]
    receipt = details.get("receipt_v1")
    if (kind != "agent_result" or not owner or result_generation is None or result_generation < generation
            or (owner == run) != (result_generation == generation)
            or not isinstance(receipt, dict) or result.get("adopt") is not True
            or result.get("agent_id") != agent["id"] or proof["status"] != "completed"
            or result.get("host_status") != "completed" or result["settlement_v1"].get("host_status") != "completed"
            or receipt.get("generation") != result_generation or receipt.get("event") != result
            or recovered is not None and recovered != result["settlement_v1"]):
        return
    return result["settlement_v1"]


def native_timing(agent, details, records):
    """Expose only timing for the bound native run. Never copy permission bodies."""
    record = _settlement(agent, details, records.get((agent["task_id"], agent["request_id"])))
    if (not isinstance(record, dict) or record != details.get("settlement_v1")
            or agent["status"] not in recovery.TERMINAL_JOBS or agent["status"] == "not_dispatched"):
        return
    ids = record.get("identities")
    if (not isinstance(ids, dict) or any(not agent[k] or REDACTED in agent[k] or agent[k] != ids.get(k)
            for k in ("t3_task_id", "thread_id", "t3_run_id"))
            or ids.get("environment_id") != agent["environment_id"]):
        return
    start, end = record.get("started"), record.get("ended")
    if not valid_window(start, end):
        return
    waits = record.get("permission_waits")
    intervals = None
    if isinstance(waits, list):
        intervals = []
        for wait in waits:
            if (not isinstance(wait, dict) or not valid_window(wait.get("requested"), wait.get("resolved"))
                    or not start <= wait["requested"] <= wait["resolved"] <= end):
                intervals = None
                break
            intervals.append((wait["requested"], wait["resolved"]))
    return dict(started=start, ended=end, permission_waits=intervals)


def _activity(rows):
    """Reservations, received running statuses and measured runs are distinct."""
    attempted = [a for a in rows if a["status"] != "not_dispatched"]
    measured = [a for a in attempted if a["timing"]]
    intervals = [(a["timing"]["started"], a["timing"]["ended"]) for a in measured]
    complete = len(intervals) == len(attempted)
    waits = [a["timing"]["permission_waits"] for a in measured]
    wait_s = None
    if waits and complete and None not in waits:
        observed = [pair for pairs in waits for pair in pairs]
        wait_s = union_seconds(observed) if observed else 0
    counts = [a["input_tokens"] + a["output_tokens"] for a in attempted
              if a["usage_coverage"]["status"] == "complete"
              and a["input_tokens"] is not None and a["output_tokens"] is not None]
    return dict(**concurrency(intervals if complete else []), measured=len(intervals), expected=len(attempted),
                open_reservations=sum(a["status"] not in recovery.TERMINAL_JOBS for a in rows),
                running=sum(a["status"] == "running" and not a["stopping"] for a in rows),
                permission_wait_s=wait_s, waits_measured=sum(w is not None for w in waits),
                usage=dict(measured=len(counts), expected=len(attempted),
                           total_tokens=sum(counts) if counts and len(counts) == len(attempted) else None,
                           known=sum(counts) if counts else None))


def _phases(db, task_id, groups):
    """Count each logical attempt once. Only unique, same-run boundaries measure time."""
    boundaries = dict(preparation=("submission_started_v1", "agent_result"),
                      integration=("integration_intent_v1", "integration_finished_v1"),
                      verification=("check_started", "check_finished"))
    phases = {name: defaultdict(list) for name in boundaries}
    isolated = {request: g["group_id"] for g in groups if g["mode"] == "isolated"
                for request in g["submissions"]}
    current = None
    members = set()
    for kind, run, stamp, raw in db.execute("""SELECT kind,run_id,created_at,details FROM events
            WHERE task_id=? AND kind IN ('execution_group_v1','accepted','integration_rejected_v1','discard',
            'submission_started_v1','agent_result','integration_intent_v1','integration_finished_v1',
            'check_started','check_finished')
            ORDER BY id""", (task_id,)):
        event = json.loads(raw)
        group = event.get("group_id")
        request = event.get("request_id")
        if kind == "execution_group_v1":
            current = group
            members = {member["request_id"] for member in event.get("members", [])}
        elif kind == "discard":
            # Recovery still requires an explicit discard for each invalidated
            # peer. A repair has its own request and cannot retire the group.
            if request in members:
                members.remove(request)
                if not members:
                    current = None
        elif kind in ("accepted", "integration_rejected_v1"):
            if group == current:
                current = None
        elif kind in ("submission_started_v1", "agent_result"):
            if request in isolated and (kind == "submission_started_v1" and group == isolated[request]
                                        or kind == "agent_result" and event.get("patch_start_v1")):
                phases["preparation"][request].append((kind, stamp, run, isolated[request]))
        elif kind.startswith("integration_"):
            phases["integration"][group].append((kind, stamp, run, group))
        elif event.get("verification_id"):
            phases["verification"][event["verification_id"]].append((kind, stamp, run, current))
    result = {}
    for phase, records in phases.items():
        intervals = []
        for key, pair in records.items():
            if not key or tuple(item[0] for item in pair) != boundaries[phase]:
                continue
            (_, start, run, group), (_, end, owner, target) = pair
            if run and run == owner and group == target and valid_window(start, end):
                intervals.append(dict(run_id=run, group_id=group, id=key, started=start, ended=end))
        result[phase] = dict(intervals=intervals, expected=len(records), measured=len(intervals),
                             seconds=union_seconds([(i["started"], i["ended"]) for i in intervals])
                             if len(intervals) == len(records) else None)
    return result


def _inside(run, start, end, until):
    if not run or run["status"] == "interrupted":
        return False
    stop = run["finished_at"]
    if stop is None and run["status"] == "running":
        stop = until
    return (all(_number(t) for t in (run["started_at"], start, end, stop, until))
            and run["started_at"] <= start <= end <= stop <= until)


def _stages(db, task, runs, until):
    stages = {}
    for step in db.execute("""SELECT id,name,status,started_at,finished_at,run_id,
        (SELECT count(*) FROM events e WHERE e.task_id=s.task_id AND e.run_id=s.run_id
         AND e.kind='step_started' AND json_extract(e.details,'$.step_id')=s.id) started,
        (SELECT count(*) FROM events e WHERE e.task_id=s.task_id AND e.run_id=s.run_id
         AND e.kind='step_finished' AND json_extract(e.details,'$.step_id')=s.id) finished
        FROM steps s WHERE task_id=? ORDER BY position""", (task["task_id"],)):
        start, end = step["started_at"], step["finished_at"]
        valid = (step["status"] == "done" and step["started"] == step["finished"] == 1
                 and _inside(runs.get(step["run_id"]), start, end, until)
                 and task["created_at"] <= start and step["name"] not in stages)
        stages[step["name"]] = end-start if valid else None
    return stages


def _share(rows, total):
    if not total or not rows or any(r["usage_coverage"]["status"] != "complete" for r in rows):
        return None
    counts = [r[k] for r in rows for k in ("input_tokens", "output_tokens")]
    if any(type(v) is not int or v < 0 for v in counts):
        return None
    return sum(counts) / total


def _interval(agent, runs, task, until, evidence):
    start, end = agent["created_at"], agent["updated_at"]
    run = runs.get(agent["run_id"])
    if (task["stalled"] or agent["status"] not in ("completed", "failed", "cancelled")
            or not agent["t3_task_id"] or agent["t3_task_id"] == REDACTED
            or not _inside(run, start, end, until) or start < task["created_at"]
            or evidence.get((agent["id"], agent["run_id"])) != Counter(dispatch_pending=1, agent_result=1)):
        return None
    return start, end


def _attempts(rows, elapsed, runs, task, until, evidence, reviewed):
    intervals = [_interval(r, runs, task, until, evidence) for r in rows]
    seconds = union_seconds(intervals) if None not in intervals else None
    known = all(type(r["attempt"]) is int and r["attempt"] > 0
                and r["role"] not in (None, REDACTED) for r in rows)
    retries = sum(r["attempt"] > 1 for r in rows) if known else None
    repair = sum(r["role"] == "fixer" for r in rows) if known else None
    return dict(attempts=len(rows), active_agents=sum(r["status"] == "running" and not r["stopping"] for r in rows),
                dispatch_pending=sum(r["status"] == "dispatch_pending" for r in rows),
                retries=retries, repair_attempts=repair,
                rework_ratio=repair / len(rows) if rows and known else None,
                reviewed_findings=sum(reviewed[r["id"]] for r in rows),
                covered_attempts=sum(t is not None for t in intervals), agent_active_s=seconds,
                utilization=seconds / elapsed if seconds is not None and elapsed else None,
                task_share=_share(rows, task["total_tokens"]))


def measure(db, task, sessions, now):
    key = task["task_id"]
    start, elapsed = task["created_at"], task["elapsed_s"]
    until = start + elapsed if elapsed is not None else None
    runs = {r["id"]: r for r in sessions}
    stages = _stages(db, task, runs, until)
    review = [stages.get(name) for name in REVIEW]
    overhead = sum(review) / elapsed if elapsed and None not in review and sum(review) <= elapsed else None
    attempts = defaultdict(Counter)
    first_edit = None
    for event in db.execute("""SELECT kind,run_id,created_at,json_extract(details,'$.agent_id') agent_id,
            json_type(details,'$.edit_v1') edited FROM events WHERE task_id=? AND
            kind IN ('dispatch_pending','agent_result','checkpoint','pre_compaction')
            AND json_extract(details,'$.status') IS NOT 'running' ORDER BY id""", (key,)):
        if event["agent_id"]:
            attempts[event["agent_id"], event["run_id"]][event["kind"]] += 1
        if first_edit is None and event["edited"] == "true":
            first_edit = event["created_at"]
    reviewed = Counter(r[0] for r in db.execute("""SELECT f.agent_id FROM findings f WHERE task_id=?
        AND EXISTS (SELECT 1 FROM events e WHERE e.task_id=f.task_id AND e.kind='verdict'
                    AND json_extract(e.details,'$.finding_id')=f.id
                    AND json_extract(e.details,'$.verdict') IN ('confirmed','fixed','rejected','advisory'))""",
                                               (key,)))
    roles = defaultdict(list)
    for row in task["agents"]:
        roles[row["role"] or "unknown"].append(row)

    complete = (task["active_s"] is not None and len(sessions) == len(runs)
                and _share(task["agents"] + task["parents"], task["total_tokens"]) is not None)

    def group(rows):
        metrics = _attempts(rows, elapsed, runs, task, until, attempts, reviewed)
        if not complete:
            metrics["task_share"] = None
        return metrics

    result = group(task["agents"])
    groups = [group_status(db, key, json.loads(r[0])) for r in db.execute(
        "SELECT details FROM events WHERE task_id=? AND kind='execution_group_v1' ORDER BY id", (key,))]
    members = defaultdict(list)
    for agent in task["agents"]:
        members[agent["group_id"]].append(agent)
    for entry in groups:
        entry["writers"] = _activity(members[entry["group_id"]])
    result.update(groups=groups, phases=_phases(db, key, groups),
                  writers=_activity([a for a in task["agents"] if a["role"] in routing.WRITERS]),
                  reviewers=_activity([a for a in task["agents"] if a["role"] in routing.REVIEWS]),
                  native=_activity(task["agents"]), reservation_s=result["agent_active_s"])
    parent = _share(task["parents"], task["total_tokens"]) if complete else None
    limits = lifecycle.budget_limits(json.loads(db.execute("SELECT details FROM tasks WHERE id=?",
                                                          (key,)).fetchone()[0]).get("budgets", {}))
    result.update(window_start=start, window_end=until, stage_seconds=stages, review_overhead=overhead,
                  first_edit_s=first_edit-start if valid_window(start, first_edit)
                  and valid_window(first_edit, until) else None,
                  first_green_s=task["first_green_s"], parent_share=parent,
                  reviewed_findings=sum(reviewed.values()), roles={k: group(v) for k, v in roles.items()},
                  limits=limits, leases=[dict(r) for r in db.execute("""SELECT resource,owner,generation,
                    expires_at FROM leases WHERE task_id=? ORDER BY resource""", (key,))])
    return result
