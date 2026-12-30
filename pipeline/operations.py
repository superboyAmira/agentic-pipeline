"""Task-window measurements. Missing or ambiguous intervals never count as zero."""
from collections import Counter, defaultdict
import json
import math

from . import lifecycle
from .privacy import REDACTED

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
    return dict(attempts=len(rows), active_agents=sum(r["status"] == "running" for r in rows),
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
