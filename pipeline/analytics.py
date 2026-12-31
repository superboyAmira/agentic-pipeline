"""Read-only operator projections. Time is in seconds, missing measurements are null."""
from collections import Counter, defaultdict
import json
from pathlib import Path
import time

from . import budgets, evals, lifecycle, operations, recovery, settings, t3, usage
from .artifacts import read_artifact
from .privacy import REDACTED, redact

_TERMINAL = ("completed", "abandoned")


def _rows(db, sql, *params):
    return [dict(r) for r in db.execute(sql, params)]


def _task(db, task_id):
    if not db.execute("SELECT 1 FROM tasks WHERE id=?", (task_id,)).fetchone():
        raise ValueError("unknown task")


def tasks(registry, search=None, *, task_id=None, include_completed=True):
    db = registry.db
    if task_id is not None:
        _task(db, task_id)
    rows = _rows(db, """
        SELECT t.id task_id,t.title,t.mode,t.status,t.project_id,t.workspace_id,t.created_at,t.updated_at,
        p.name project,p.path project_path,r.id run_id,r.owner,r.generation,l.expires_at,
        json_extract(t.details,'$.proposal.branch') branch,
        json_extract(t.details,'$.proposal.base_sha') base_sha,
        CASE WHEN w.status='bound' THEN w.path END path,
        (SELECT name FROM steps WHERE task_id=t.id ORDER BY position DESC LIMIT 1) step,
        (SELECT count(*) FROM agents WHERE task_id=t.id AND
            (status IS NULL OR status!='completed') AND json_extract(details,'$.disposition') IS NULL) outstanding,
        (SELECT count(*) FROM findings WHERE task_id=t.id AND status IN ('open','confirmed')) blockers
        FROM tasks t LEFT JOIN projects p ON p.id=t.project_id
        LEFT JOIN workspaces w ON w.id=t.workspace_id
        LEFT JOIN runs r ON r.id=(SELECT id FROM runs WHERE task_id=t.id ORDER BY generation DESC LIMIT 1)
        LEFT JOIN leases l ON l.run_id=r.id AND l.resource=?
        WHERE (? IS NULL OR t.id=?) AND (? OR t.status NOT IN (?,?))
        ORDER BY t.updated_at DESC,t.id DESC
    """, lifecycle.WORKSPACE, task_id, task_id, include_completed, *_TERMINAL)
    now = time.time()
    for row in rows:
        row["stalled"] = (row["status"] in ("running", "awaiting_bind") and
                          (row["expires_at"] is None or row["expires_at"] <= now))
    return [r for r in rows if not search or any(search.casefold() in str(v).casefold()
                                                  for v in r.values() if isinstance(v, str))]


def history(registry, task_id):
    _task(registry.db, task_id)
    events = [dict(r, details=json.loads(r["details"])) for r in registry.db.execute(
        "SELECT * FROM events WHERE task_id=? ORDER BY id", (task_id,))]
    findings = {row["finding_id"]: redact(dict(row)) for row in registry.db.execute(
        """SELECT id finding_id,summary,status,path,line,agent_id FROM findings WHERE task_id=?""", (task_id,))}
    decisions = defaultdict(dict)
    for row in registry.db.execute("""SELECT id,verdict,reason,details FROM decisions
                                    WHERE task_id=? AND finding_id IS NULL ORDER BY rowid""", (task_id,)):
        data = json.loads(row["details"])
        decisions[data.get("run_id"), data.get("scope")][row["id"]] = row
    legacy = defaultdict(list)
    for event in events:
        if event["kind"] == "finding":
            finding_id = event["details"].get("finding_id")
            if isinstance(finding_id, str) and finding_id in findings:
                event["details"].update(findings[finding_id])
        if event["kind"] != "decision":
            continue
        details = event["details"]
        key = event["run_id"], details.get("scope")
        if "decision_id" not in details:
            legacy[key].append(details)
            continue
        decision_id = details.pop("decision_id")
        if isinstance(decision_id, str):
            row = decisions[key].pop(decision_id, None)
            if row:
                details.update(verdict=row["verdict"], reason=row["reason"])
    # Pair only unmatched legacy rows in insertion order, never guess across gaps.
    for key, entries in legacy.items():
        if len(entries) == len(decisions[key]):
            for details, row in zip(entries, decisions[key].values()):
                details.update(verdict=row["verdict"], reason=row["reason"])
    return events


def worktrees(registry):
    return _rows(registry.db, """
        SELECT w.id workspace_id,w.project_id,w.path,w.branch,w.base_branch,w.base_sha,w.status,
               l.task_id,l.owner,l.generation,l.expires_at
        FROM workspaces w LEFT JOIN leases l ON l.workspace_id=w.id AND l.resource=?
        ORDER BY w.path""", lifecycle.WORKSPACE)


def cleanup(registry):
    """Only inventory registered paths. An expired lease is still a reservation."""
    db = registry.db
    trees = worktrees(registry)
    for tree in trees:
        tree["action"] = "retain" if tree["task_id"] or tree["status"] != "bound" else "inspect"
    return dict(dry_run=True, worktrees=trees,
                artifacts=_rows(db, "SELECT task_id,kind,count(*) files,sum(size) bytes FROM artifacts GROUP BY task_id,kind"),
                quarantine=db.execute("SELECT count(*) FROM imports").fetchone()[0],
                incomplete_evals=[dict(id=r["id"], name=r["name"]) for r in evals.unresolved(registry)])


def recover(registry, search=None):
    rows = tasks(registry, search, include_completed=False)
    for row in rows:
        row["next_action"] = _action(row)
    return rows


def _action(row):
    if row["status"] in _TERMINAL:
        return None
    if row["stalled"]:
        return "confirm_owner_stopped"
    if row["expires_at"] is None:
        return "inspect_reservation"
    if row["outstanding"]:
        return "reconcile_jobs"
    if row["status"] in ("paused", "handoff"):
        return "resume"
    if row["status"] == "awaiting_bind":
        return "verify_and_bind_worktree"
    return "inspect"


def execution(registry, task_id, *, inspected=None):
    result = operations.execution_status(registry.db, task_id)
    result["required_checks"] = None
    if inspected is False:
        return result
    try:
        config = (settings.checked_config(registry, lifecycle.state(registry.db, task_id))
                  if inspected else settings.effective_config(registry, task_id))
        result["required_checks"] = [s["name"] for s in config["steps"] if not s.get("optional")]
    except (ValueError, OSError):
        pass
    return result


def recovery_report(registry, task_id, job_offset=0):
    result = recovery.bundle(registry, task_id, job_offset=job_offset)
    result["execution"] = recovery._bounded(execution(registry, task_id, inspected="fingerprint" in result))
    return result


def status(registry, task_id):
    row = tasks(registry, task_id=task_id)[0]
    if row["status"] not in _TERMINAL:
        row.update(recovery_report(registry, task_id))
    else:
        row["execution"] = operations.execution_status(registry.db, task_id)
        row["next_action"] = None
        if row["status"] == "abandoned":
            row["stop"] = dict(registry.db.execute("""SELECT json_extract(details,'$.reason') reason
                                FROM runs WHERE id=?""", (row["run_id"],)).fetchone())
        row["checks"] = dict(entries=_rows(registry.db, """SELECT name,status,head,fingerprint,id FROM
                            verifications WHERE task_id=? ORDER BY rowid DESC LIMIT 12""", task_id))
    return row


def changes(registry, task_id):
    """Return recorded paths only. Never render a patch, file contents or check logs."""
    row = registry.db.execute("""SELECT id,created_at FROM artifacts WHERE task_id=? AND kind='index'
                              ORDER BY rowid DESC LIMIT 1""", (task_id,)).fetchone()
    if not row:
        return None
    try:
        data = json.loads(read_artifact(registry, row["id"]))
        if isinstance(data, dict) and isinstance(data.get("files"), dict):
            return dict(row, files=data["files"], commit=data.get("commit"))
    except ValueError:
        pass
    return dict(row, error="unavailable change index")


def _total(rows, key):
    values = [r.get(key) for r in rows]
    return sum(values) if values and all(isinstance(v, (int, float)) and v >= 0 for v in values) else None


def _usage(rows):
    keys = ("input_tokens", "output_tokens", "cached_tokens", "cost", "duration_s")
    covered = sum(all(type(r.get(k)) is int and r[k] >= 0 for k in keys[:2]) for r in rows)
    totals = {k: _total(rows, k) for k in keys}
    return dict(**totals, measured=covered, expected=len(rows),
                total_tokens=(totals["input_tokens"] + totals["output_tokens"]
                              if rows and covered == len(rows) else None),
                coverage="unknown" if not covered else "complete" if covered == len(rows) else "incomplete",
                missing={k: sum(r.get(k) is None for r in rows) for k in keys})


def _effort(route):
    try:
        options = t3._options(route.get("options"))
    except (AttributeError, ValueError):
        return None
    effort = options.get("reasoningEffort", options.get("variant"))
    return effort if isinstance(effort, str) else None


def _coverage(row, metrics):
    projection = metrics.get("projection_v1", {})
    if not isinstance(projection, dict):
        projection = {}
    for key in ("input_tokens", "output_tokens", "cached_tokens"):
        if type(row[key]) is not int or row[key] < 0:
            row[key] = None
    inputs, outputs, cached = (row[k] for k in ("input_tokens", "output_tokens", "cached_tokens"))
    if metrics.get("conflict"):
        row.update(input_tokens=None, output_tokens=None, cached_tokens=None)
        inputs = outputs = cached = None
    row["uncached_input_tokens"] = (inputs - cached if inputs is not None and cached is not None
                                    and 0 <= cached <= inputs else None)
    status = metrics.get("usageCoverage", _usage([row])["coverage"])
    if row.get("advisory"):
        status = "advisory"
    row["usage_coverage"] = dict(status=status,
                                 turns=projection.get("turns"), covered=projection.get("covered"))
    row["usage_model_coverage"] = metrics.get("usageModelCoverage", "unknown")


def _apply(row, metrics):
    for key, field in (("input_tokens", "inputTokens"), ("output_tokens", "outputTokens"),
                       ("cached_tokens", "cachedInputTokens")):
        if field in metrics:
            row[key] = metrics[field]
    row["usage_models"] = metrics.get("usageModels", [])


def agents(registry, task_id=None, database: Path | None = None):
    source = usage.observations(registry, task_id, database=database)
    return _agents(registry, task_id, source, database is not None)


def _agents(registry, task_id, source, advisory):
    db = registry.db
    if task_id is not None:
        _task(db, task_id)
    rows = _rows(db, """SELECT a.id,a.task_id,a.run_id,a.step_id,a.work_item_id,a.request_id,a.role,
        a.status,a.attempt,a.provider requested_provider,a.model requested_model,a.t3_task_id,a.thread_id,
        a.environment_id,a.t3_run_id,a.created_at,a.updated_at,a.details,
        CASE WHEN a.attempt=w.attempt AND a.status='completed' THEN w.accepted_at END accepted_at
        FROM agents a LEFT JOIN work_items w ON w.task_id=a.task_id AND w.id=a.work_item_id
        WHERE (? IS NULL OR a.task_id=?) ORDER BY a.rowid""", task_id, task_id)
    measurements = defaultdict(list)
    records = operations.settlements(db, task_id)
    for item in _rows(db, """SELECT *,json_extract(details,'$.cachedInputTokens') cached_tokens FROM usage
                              WHERE agent_id IS NOT NULL AND (? IS NULL OR task_id=?)""", task_id, task_id):
        measurements[item["agent_id"]].append(item)
    for row in rows:
        details = json.loads(row.pop("details"))
        row.update(group_id=details.get("execution_group_v1"), timing=operations.native_timing(row, details, records),
                   stopping=bool(details.get("review_permission_v1") or details.get("cancel_requested_v1")))
        observed = details.get("observed") or details.get("running_route") or {}
        if not isinstance(observed, dict):
            observed = {}
        launch = details.get("launch")
        if not isinstance(launch, dict):
            launch = {}
        accepted = None
        if row["work_item_id"]:
            if row["accepted_at"] is not None:
                accepted = True
            elif details.get("disposition") or row["status"] in ("failed", "cancelled"):
                accepted = False
        row.update(observed_provider=observed.get("providerInstanceId"), observed_model=observed.get("model"),
                   executed_model=observed.get("executedModel"), scope=details.get("scope"),
                   result=details.get("result"), summary=details.get("summary"),
                   lens=details.get("lens"), accepted=accepted,
                   launch_role=launch.get("role"), runtime_mode=launch.get("runtimeMode"),
                   requested_effort=_effort(launch.get("target", {})),
                   observed_effort=_effort(observed),
                   problems=details.get("problems"), disposition=details.get("disposition"))
        saved = measurements[row["id"]]
        for key in ("input_tokens", "output_tokens", "cached_tokens", "cost", "duration_s"):
            row[key] = _total(saved, key)
        metrics = details.get("metrics")
        if not isinstance(metrics, dict):
            metrics = {}
        row["usage_models"] = metrics.get("usageModels", [])
        row.update(reservation=details.get("reservation_v1"), progress=details.get("progress"))
        if source and not advisory and row["status"] in ("completed", "failed", "cancelled", "stopped"):
            job = dict(row, model=row["requested_model"], provider=row["requested_provider"], details=details)
            metrics = usage.measure_child(job, source, metrics)
            _apply(row, metrics)
        if advisory:
            # Explicit reports retain the legacy advisory overlay. Never use it for quotas.
            row["advisory"] = True
            live = usage.child(dict(childThreadId=row["thread_id"], taskId=row["t3_task_id"]), database=source)
            for key, field in (("input_tokens", "inputTokens"), ("output_tokens", "outputTokens"),
                               ("cached_tokens", "cachedInputTokens")):
                if row[key] is None:
                    row[key] = live[field]
            row["usage_models"] = sorted(set(row["usage_models"] + live["usageModels"]))
        _coverage(row, metrics)
    return redact(rows)


def _parent(db, run, database, automatic=None):
    saved = _rows(db, """SELECT *,json_extract(details,'$.cachedInputTokens') cached_tokens FROM usage
                        WHERE agent_id IS NULL AND run_id=?""", run["id"])
    result = {key: _total(saved, key) for key in ("input_tokens", "output_tokens", "cached_tokens",
                                                  "cost", "duration_s")}
    result.update(run_id=run["id"], thread_id=run["thread_id"], usage_models=[])
    metrics = json.loads(saved[0]["details"]) if len(saved) == 1 else {}
    if not saved or len(saved) == 1 and saved[0]["source"] == "t3.parent.v1":
        if automatic:
            metrics = usage.measure_parent(db, run, automatic, metrics)
        _apply(result, metrics)
    if (database is not None and run["thread_id"] and run["started_at"] is not None
            and usage.unique_parent(db, run["id"], run["thread_id"], run["started_at"],
                                    run["finished_at"] if run["finished_at"] is not None else time.time())):
        result["advisory"] = True
        events = [dict(type="mark", ts=run["started_at"], thread=run["thread_id"],
                       step="run", run_id=run["id"])]
        if run["finished_at"] is not None:
            events.append(dict(type="finished", ts=run["finished_at"]))
        turns = usage.parent_turns(events, database=database)
        totals = usage.summarize(turns)
        # A turn crossing a handoff cannot be safely charged to either run.
        if all(t["step"] for t in turns):
            for key, field in (("input_tokens", "inputTokens"), ("output_tokens", "outputTokens"),
                               ("cached_tokens", "cachedInputTokens")):
                if result[key] is None:
                    result[key] = totals[field]
        result["usage_models"] = sorted(usage._models(t for t in turns if t["step"]))
    _coverage(result, metrics)
    return redact(result)


def _timing(task, runs, now):
    """Active is time in a bound running session. Wait includes pauses and pending worktrees."""
    end = runs[-1]["finished_at"] if runs and task["status"] in _TERMINAL else now
    elapsed = (end - task["created_at"] if operations.valid_window(task["created_at"], end) else None)
    # For interrupted runs finished_at records takeover, not when the owner stopped.
    if (not runs or elapsed is None or task["stalled"]
            or any(not operations.valid_window(r["started_at"], end if r["finished_at"] is None else r["finished_at"])
                   or r["status"] == "interrupted" for r in runs)):
        return dict(elapsed_s=elapsed, active_s=None, wait_s=None)
    active = 0
    previous = task["created_at"]
    bound_at = None if task["path"] is None else next(
        (r["bound_at"] for r in runs if r["bound_at"] is not None), task["created_at"])
    for run in runs:
        start = max(previous, run["started_at"], bound_at if bound_at is not None else end)
        finish = run["finished_at"] if run["finished_at"] is not None else end
        if run["status"] != "awaiting_bind":
            active += max(0, finish - start)
        previous = max(previous, finish)
    return dict(elapsed_s=elapsed, active_s=min(active, elapsed), wait_s=max(0, elapsed - active))


def _groups(rows, key):
    grouped = defaultdict(list)
    for row in rows:
        value = row[key]
        grouped[value if isinstance(value, str) and value != REDACTED else "unknown"].append(row)
    return {name: dict(attempts=len(group), completed=sum(r["status"] == "completed" for r in group),
                       accepted=sum(r["accepted"] is True for r in group),
                       acceptance_known=sum(r["accepted"] is not None for r in group),
                       usage=_usage(group)) for name, group in grouped.items()}


def _outcomes(db, task):
    key = task["task_id"]
    checks = defaultdict(Counter)
    for scope, outcome, count in db.execute("""SELECT name,status,count(*) FROM verifications
                                            WHERE task_id=? GROUP BY name,status""", (key,)):
        checks[scope or "unknown"][outcome or "unknown"] = count
    # Legacy registries checkpointed every transition. Count only explicit checkpoints,
    # including preparation for compaction, which does not confirm a host reset.
    checkpoints, pre = db.execute("""SELECT count(*),count(*) FILTER (WHERE status='pre_compaction')
        FROM checkpoints WHERE task_id=? AND status IN ('checkpoint','pre_compaction')""", (key,)).fetchone()
    # Verification rows are timestamped at start and can later be invalidated.
    green = db.execute("""SELECT min(created_at) FROM events WHERE task_id=? AND kind='check_finished'
                       AND json_extract(details,'$.name')='full' AND json_extract(details,'$.status')='pass'""",
                       (key,)).fetchone()[0]
    latency = (green - task["created_at"] if operations.valid_window(task["created_at"], green)
               and task["elapsed_s"] is not None and green-task["created_at"] <= task["elapsed_s"] else None)
    first_pass = None
    if task["status"] == "completed":
        if (task["rework"] or any((r["attempt"] or 0) > 1 for r in task["agents"])
                or any(task["counters"].get(k) for k in ("task_retries", "verify_repairs"))
                or any(c["fail"] or c["interrupted"] for c in checks.values())
                or any(a["status"] in ("failed", "cancelled", "stopped") for a in task["agents"])):
            first_pass = False
        elif green is not None:
            first_pass = True
    return dict(verifications=dict(checks), checkpoints=checkpoints, pre_compaction_checkpoints=pre,
                first_green_s=latency, first_pass_success=first_pass)


def _aggregate(tasks, children, parents):
    findings = sum(r["findings"] for r in tasks)
    accepted = sum(r["accepted_findings"] for r in tasks)
    done = [r for r in tasks if r["status"] == "completed"]
    completed = len(done)
    first_passes = _total(done, "first_pass_success")
    latencies = [t["first_green_s"] for t in tasks if t["first_green_s"] is not None]
    total = _total(done, "total_tokens")
    counters = Counter()
    checks = defaultdict(Counter)
    for task in tasks:
        counters.update(task["counters"])
        for scope, outcomes in task["verifications"].items():
            checks[scope].update(outcomes)
    return dict(tasks=len(tasks), completed=completed,
                running=sum(t["status"] == "running" and not t["stalled"] for t in tasks),
                stalled=sum(t["stalled"] for t in tasks),
                active_agents=sum(t["operations"]["active_agents"] for t in tasks),
                reviewed_findings=sum(t["operations"]["reviewed_findings"] for t in tasks),
                abandoned=sum(t["status"] == "abandoned" for t in tasks),
                success_rate=completed / len(tasks) if tasks else None,
                sessions=sum(t["sessions"] for t in tasks), checkpoints=sum(t["checkpoints"] for t in tasks),
                pre_compaction_checkpoints=sum(t["pre_compaction_checkpoints"] for t in tasks),
                verifications=dict(checks), first_pass_successes=first_passes,
                first_pass_rate=first_passes / completed if first_passes is not None else None,
                mean_first_green_s=sum(latencies) / len(latencies) if latencies else None,
                first_green_tasks=len(latencies),
                usage_per_completed_task=dict(unit="tokens", mean=total / completed if total is not None else None),
                findings=findings, accepted_findings=accepted, review_yield=accepted / findings if findings else None,
                attempts=len(children), rework=sum(r["rework"] for r in tasks), counters=dict(counters),
                roles=_groups(children, "role"), requested_models=_groups(children, "requested_model"),
                observed_models=_groups(children, "observed_model"), executed_models=_groups(children, "executed_model"),
                usage=_usage(children + parents), child_usage=_usage(children), parent_usage=_usage(parents),
                **{key: _total(tasks, key) for key in ("elapsed_s", "active_s", "wait_s")})


def stats(registry, task_id=None, database=None, *, stored_only=False):
    """Repeated dashboard polls use persisted measurements, without a T3 database scan."""
    db = registry.db
    selected = tasks(registry, task_id=task_id)
    if stored_only and database is not None:
        raise ValueError("stored metrics cannot include a projection")
    source = None if stored_only else usage.observations(registry, task_id, database=database)
    children = _agents(registry, task_id, source, database is not None)
    automatic = source if database is None else None
    advisory = source if database is not None else None
    now = time.time()
    projects = defaultdict(list)
    by_task = defaultdict(list)
    for agent in children:
        by_task[agent["task_id"]].append(agent)
    parents = []
    for task in selected:
        key = task["task_id"]
        runs = _rows(db, """SELECT r.*,s.thread_id,s.id session_id,
                          (SELECT min(created_at) FROM events WHERE task_id=r.task_id
                           AND run_id=r.id AND kind='bind') bound_at
                          FROM runs r LEFT JOIN sessions s ON s.run_id=r.id
                          WHERE r.task_id=? ORDER BY r.generation""", key)
        task["parents"] = [_parent(db, run, advisory, automatic) for run in runs]
        task["budget_balance"] = budgets.balance(db, key, source=automatic)
        task["sessions"] = sum(run["session_id"] is not None for run in runs)
        parents.extend(task["parents"])
        task["agents"] = by_task[key]
        findings = _rows(db, "SELECT status FROM findings WHERE task_id=?", key)
        task.update(_timing(task, runs, now), findings=len(findings),
                    accepted_findings=sum(r["status"] in ("confirmed", "fixed") for r in findings),
                    rework=sum(r["role"] == "fixer" for r in task["agents"]),
                    counters=dict(db.execute("""SELECT c.key,sum(c.value)
                                FROM steps s, json_each(s.details,'$.counters') c
                                WHERE s.task_id=? GROUP BY c.key""", (key,))))
        task.update(_outcomes(db, task))
        task["total_tokens"] = _usage(task["agents"] + task["parents"])["total_tokens"] if runs else None
        task["next_action"] = _action(task)
        task["operations"] = operations.measure(db, task, runs, now)
        task["summary"] = _aggregate([task], task["agents"], task["parents"])
        projects[task["project_id"]].append(task)
    groups = {key: _aggregate(rows, [a for r in rows for a in r["agents"]],
                              [p for r in rows for p in r["parents"]]) for key, rows in projects.items()}
    result = dict(summary=_aggregate(selected, children, parents), projects=groups, tasks=selected)
    if task_id is None:
        report = evals.report(registry)
        labels = defaultdict(list)
        for row in report.pop("results"):
            labels[row["label"]].append(row)
        result["evals"] = dict(report, labels={label: evals.summarize(rows, label)
                                               for label, rows in labels.items()})
    return result
