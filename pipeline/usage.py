"""Read authorized T3 turn metrics. Never use context occupancy."""
from contextlib import nullcontext
from datetime import datetime
import hashlib
from itertools import groupby
import json
from pathlib import Path
import sqlite3
import time

from . import lifecycle as life, t3
from .privacy import safe_json, unique_fields


_AUTO = object()
_FIELDS = ("inputTokens", "outputTokens", "cachedInputTokens")
_SQL = """
    WITH turns AS (
        SELECT row_number() OVER () AS seq, thread_id, provider_turn_id,
               started_at, completed_at, json_valid(payload_json) AS valid, payload_json
        FROM orchestration_v2_projection_provider_turns
        WHERE thread_id IN (SELECT value FROM json_each(?))
    )
    SELECT seq, thread_id, provider_turn_id, started_at, completed_at, valid, field.key, field.type,
           CASE WHEN field.key='model' AND field.type='text' THEN field.atom
                WHEN field.key='turnTokenUsage' AND field.type='object' THEN field.value END
    FROM turns LEFT JOIN json_each(CASE WHEN valid THEN payload_json ELSE '{}' END) AS field
        ON field.key IN ('model', 'turnTokenUsage')
    ORDER BY started_at, seq
"""


def _decode(raw):
    # A malformed SQLite TEXT value must invalidate only its own field.
    try:
        return raw.decode()
    except UnicodeDecodeError:
        return raw


def _instant(value):
    """Native run timestamps need an explicit zone. Never infer one from this machine."""
    if isinstance(value, str):
        try:
            stamp = datetime.fromisoformat(value)
            if stamp.tzinfo is not None:
                return stamp.timestamp()
        except (ValueError, OverflowError, OSError):
            pass
    return None


def settlement(host, identities, metrics):
    """Keep only run-bound times and counters, never approval or command bodies.

    permissionWaits is the caller's projection of host request/resolution pairs.
    A missing observation differs from an explicitly empty list.
    """
    start, end = _instant(host.get("startedAt")), _instant(host.get("completedAt"))
    if start is not None and end is not None and end < start:
        start = end = None
    waits = None
    if isinstance(host.get("permissionWaits"), list):
        waits = []
        for entry in host["permissionWaits"]:
            if not isinstance(entry, dict) or entry.get("runId") != identities["t3_run_id"]:
                waits = None
                break
            begin, finish = _instant(entry.get("requestedAt")), _instant(entry.get("resolvedAt"))
            if (begin is None or start is not None and begin < start or end is not None and begin > end
                    or finish is not None and (finish < begin or end is not None and finish > end)):
                waits = None
                break
            waits.append(dict(requested=begin, resolved=finish))
    return dict(host_status=host["status"], identities=identities, started=start, ended=end,
                permission_waits=waits, reported={k: metrics.get(k) for k in _FIELDS})


def duration(record):
    if record["started"] is not None and record["ended"] is not None:
        return record["ended"] - record["started"]


def mark_conflict(metrics):
    metrics.update(conflict=True, usageCoverage="conflict", **dict.fromkeys(_FIELDS))
    if "projection_v1" in metrics:
        metrics["projection_v1"] = dict(metrics["projection_v1"], covered=0)


def _count(n):
    return type(n) is int and 0 <= n < 2**63


def _deduplicate(rows):
    unique = {}
    for row in rows:
        key = (row["thread"], row["turn"])
        if key not in unique:
            unique[key] = row
        elif unique[key] != row:
            # Conflicting observations must never increase the reported coverage.
            prior = unique[key]
            models = _models((prior, row))
            unique[key] = dict(prior, conflict=True, models=sorted(models),
                               **dict.fromkeys(_FIELDS))
    return list(unique.values())


def _turn(fields):
    # json_each preserves repeated top-level keys, including escaped spellings.
    # Collect all route evidence even when timing or accounting is unusable.
    models, seen, usage = set(), set(), {}
    invalid = False
    for _, thread, turn, start, end, valid, key, kind, value in fields:
        if not valid or key in seen:
            invalid = True
        seen.add(key)
        if key is None or kind == "null":
            continue
        if key == "model" and isinstance(value, str):
            models.add(value)
        elif key == "turnTokenUsage" and isinstance(value, str):
            try:
                usage = json.loads(value, object_pairs_hook=unique_fields)
            except (ValueError, RecursionError):
                invalid = True
        else:
            invalid = True
    begin = finish = None
    zoned = False
    try:
        first = datetime.fromisoformat(start)
        begin = first.timestamp()
        if end is not None:
            last = datetime.fromisoformat(end)
            finish = last.timestamp()
            zoned = first.tzinfo is not None and last.tzinfo is not None
    except (ValueError, OverflowError, OSError, TypeError):
        invalid = True
    if not isinstance(turn, str) or not turn:
        turn = None
        invalid = True
    complete = (finish is not None and finish >= begin and usage.get("usageScope") == "main_agent"
                and usage.get("usageStatus") == "complete")
    counts = {k: usage[k] if complete and _count(usage.get(k)) else None for k in _FIELDS}
    cached = usage.get("cachedInputTokens")
    if complete and (any(usage.get(k) is not None and not _count(usage[k]) for k in _FIELDS)
                     or cached is not None and (counts["inputTokens"] is None or cached > counts["inputTokens"])):
        invalid = True
    return dict(thread=thread, turn=turn, started=begin, ended=finish, zoned=zoned, conflict=invalid,
                incomplete=invalid or not complete, models=sorted(models),
                model=next(iter(models)) if len(models) == 1 else None,
                **(dict.fromkeys(_FIELDS) if invalid else counts))


class _Measurements:
    """One operation's sanitized rows. Never retain an open connection or host payload."""

    def __init__(self, database, threads):
        from .guidance import _snapshot

        self.rows = {}
        if not threads:
            return
        try:
            # A repair during takeover already owns a validated host snapshot.
            context = (nullcontext(database) if isinstance(database, sqlite3.Connection)
                       else _snapshot(database.absolute(), private=False))
            with context as db:
                db.execute("PRAGMA trusted_schema=OFF")
                grouped = {}
                factory = db.text_factory
                try:
                    db.text_factory = _decode
                    rows = db.execute(_SQL, (json.dumps(list(threads)),))
                    for _, fields in groupby(rows, key=lambda row: row[0]):
                        turn = _turn(fields)
                        grouped.setdefault(turn["thread"], []).append(turn)
                finally:
                    db.text_factory = factory
            # A shared repair snapshot is checked before the takeover can commit.
            for thread, rows in grouped.items():
                self.rows[thread] = _deduplicate(rows)
        except (sqlite3.Error, OSError, ValueError, OverflowError, TypeError):
            pass


def observations(registry, task_id, *, database=None, extra=(), repair_snapshot=None):
    """Limit host reads to this task, or this profile for aggregate reports."""
    path = database if database is not None else repair_snapshot or t3.projection(registry)
    if path is None:
        return None
    threads = set(extra)
    for thread, native in registry.db.execute(
            """SELECT thread_id,t3_task_id FROM agents WHERE ? IS NULL OR task_id=?
               UNION ALL SELECT thread_id,NULL FROM sessions WHERE ? IS NULL OR task_id=?""",
            (task_id, task_id, task_id, task_id)):
        if thread:
            threads.add(thread)
        elif database is not None and (native or "").startswith("node:delegated-task:"):
            threads.add("thread:" + native[5:])
    return _Measurements(path, threads)


def turns(database, thread: str) -> list[dict]:
    """Missing, busy or incompatible projections supply no measurements."""
    if not thread or database is None:
        return []
    if not isinstance(database, _Measurements):
        database = _Measurements(database, [thread])
    return database.rows.get(thread, [])


def summarize(rows) -> dict:
    """Preserve unknown totals independently for each metric, including cache hits."""
    rows = _deduplicate(rows)
    covered = sum(all(_count(r.get(k)) for k in ("inputTokens", "outputTokens")) for r in rows)
    totals = {k: sum(r[k] for r in rows) if rows and all(_count(r.get(k)) for r in rows) else None
              for k in _FIELDS}
    totals = {k: v if _count(v) else None for k, v in totals.items()}
    return dict(**totals, turns=len(rows), covered=covered,
                coverage="unknown" if not rows else "complete" if covered == len(rows) else "incomplete")


def child(job: dict, *, database: Path | _Measurements) -> dict:
    """A child thread belongs to one job. Preserve explicit counts, including zero."""
    thread = job.get("childThreadId")
    task = job.get("taskId") or ""
    if not thread and task.startswith("node:delegated-task:"):
        thread = "thread:" + task[5:]
    rows = turns(database, thread) if thread else []
    totals = summarize(rows)
    result = dict(job)
    for key in _FIELDS:
        if result.get(key) is None:
            result[key] = totals[key]
        elif not _count(result[key]):
            raise ValueError(f"invalid {key}")
    result["usageCoverage"] = totals["coverage"]
    result["usageModels"] = sorted(_models(rows))
    return result


def _windows(events):
    active = None
    for event in events:
        kind = event.get("type")
        if kind not in ("mark", "resume", "loop_init", "finished", "status"):
            continue
        if kind == "resume" and active and all(active.get(k) == event.get(k)
                                               for k in ("thread", "step", "attempt", "run_id")):
            continue
        if active:
            yield active, event["ts"]
        active = event if kind in ("mark", "resume") and event.get("thread") and event.get("step") else None
    if active:
        yield active, time.time()


def parent_turns(events: list[dict], *, database: Path | _Measurements) -> list[dict]:
    """Merge saved measurements with live turns. Do not prorate across attempts."""
    saved = _deduplicate(r for e in events if e.get("type") == "t3_usage" for r in e["turns"])
    rows = {(r["thread"], r["turn"]): r for r in saved}
    windows = list(_windows(events))
    if not isinstance(database, _Measurements):
        database = _Measurements(database, {mark["thread"] for mark, _ in windows})
    for mark, until in windows:
        thread = mark["thread"]
        for row in turns(database, thread):
            end = row["ended"]
            if row["started"] is None:
                rows[thread, row["turn"]] = dict(row, run_id=None, session=None, step=None, attempt=None)
                continue
            if row["started"] >= until or (end is not None and end <= mark["ts"]):
                continue
            inside = end is not None and mark["ts"] <= row["started"] and end <= until
            item = dict(row, run_id=mark.get("run_id"), session=mark.get("session"),
                        step=mark["step"] if inside else None, attempt=mark.get("attempt") if inside else None)
            key = (thread, row["turn"])
            if key in rows and rows[key].get("run_id") != item["run_id"]:
                item.update(run_id=None, session=None, step=None, attempt=None)
            rows[key] = item
    return sorted(rows.values(), key=lambda r: (r["started"] is None, r["started"]))


def validate(metrics):
    if (not isinstance(metrics, dict) or metrics.keys() - {*_FIELDS, "tools", "repeats", "toolsWithoutEdits"}
            or any(v is not None and not _count(v) for v in metrics.values())
            or metrics.get("cachedInputTokens") is not None and (
                metrics.get("inputTokens") is None or metrics["cachedInputTokens"] > metrics["inputTokens"])):
        raise ValueError("invalid child measurements")


def with_explicit(previous, metrics):
    """Merge a receipt without turning previously projected totals into claims."""
    validate(metrics)
    supplied = {k: v for k, v in metrics.items() if v is not None}
    saved = previous.get("projection_v1")
    explicit = saved["explicit"] if saved else {}
    if any(previous.get(k) not in (None, v) or explicit.get(k, v) != v for k, v in supplied.items()):
        raise ValueError("conflicting saved measurements")
    result = {**previous, **supplied}
    if saved:
        claims = {**explicit, **{k: supplied[k] for k in _FIELDS if k in supplied}}
        result["projection_v1"] = dict(saved, explicit=claims)
        if _below_known(claims, saved["confirmed"].values()):
            raise ValueError("conflicting saved measurements")
        if saved["turns"] > len(saved["confirmed"]):
            result.update(dict.fromkeys(_FIELDS))
    return result


def receipt(previous, reported, problems, *, settle):
    """Keep contradictory counters unknown without reopening a confirmed native attempt."""
    reported = {} if reported is None else reported
    try:
        return with_explicit(previous, reported), reported
    except ValueError:
        if not settle:
            raise
        problems.append("invalid measurements")
        metrics = dict(previous)
        mark_conflict(metrics)
        return metrics, {}


def review_measurements(details, setup, metrics, reported):
    """Combine individual READY and review counters exactly once, including lost launches."""
    from .review_transport import measurements

    if _review_packet(details).get("transport_v2") != "ready":
        return metrics
    binding = details.get("receipt_v1", {}).get("event", {}).get("review_delivery_v2", {})
    setup = setup or binding.get("setup")
    if not setup:
        return dict(metrics, **dict.fromkeys(_FIELDS))
    return measurements(dict(setup=setup), metrics, reported)


def _below_known(explicit, confirmed):
    """Missing counters can add spend, never offset already measured turns."""
    inputs = outputs = cached = uncached = 0
    for _, _, count, out, hits in confirmed:
        inputs += count if count is not None else hits or 0
        outputs += out or 0
        cached += hits or 0
        if count is not None and hits is not None:
            uncached += count - hits
    # A cache claim must leave room for every known uncached token.
    return (explicit.get("inputTokens", inputs) < inputs
            or explicit.get("outputTokens", outputs) < outputs
            or explicit.get("cachedInputTokens", cached) < cached
            or "inputTokens" in explicit and explicit["inputTokens"] < uncached + explicit.get("cachedInputTokens", cached))


def _execution(model, provider, details):
    if isinstance(details, str):
        details = json.loads(details)
    launch = details.get("launch")
    target = launch.get("target") if isinstance(launch, dict) else None
    if (not isinstance(target, dict) or target.get("model") != model
            or target.get("providerInstanceId") != provider or details.get("route_mismatch")):
        return None
    try:
        return t3.validate_observed(target, details.get("observed"))
    except ValueError:
        return None


def route_mismatch(model, metrics, *, provider=None, details=None):
    """Only the exact native execution proven for this launch can supplement its model."""
    extra = set(metrics.get("usageModels", ())) - {model}
    if not extra:
        return False
    if len(extra) != 1 or not details or metrics.get("conflict"):
        return True
    executed = _execution(model, provider, details)
    return executed is None or executed not in extra


def _models(rows):
    return {m for r in rows for m in r.get("models", [r["model"]]) if m is not None}


def _completed_settlement(job, record):
    identities = record.get("identities") if isinstance(record, dict) else None
    return (isinstance(identities, dict) and record.get("host_status") == "completed"
            and all(identities.get(k) and identities[k] == job[k] for k in ("thread_id", "t3_task_id", "t3_run_id"))
            and identities.get("environment_id") == dict(job).get("environment_id"))


def pending_alias(job, details, models, rows=()):
    """Only an otherwise clean recovered writer can still supply execution at adoption."""
    if job is None or job["status"] != "stopped":
        return False
    if isinstance(details, str):
        details = json.loads(details)
    record = details.get("settlement_v1") or {}
    target = details.get("launch", {}).get("target", {})
    if (not details.get("scope") or details.get("observed") is not None or details.get("route_mismatch")
            or details.get("problems") != [] or details.get("disposition") or not _completed_settlement(job, record)
            or not isinstance(target, dict) or target.get("providerInstanceId") != job["provider"]
            or target.get("model") != job["model"]):
        return False
    try:
        aliases = t3.execution_aliases(target)
    except ValueError:
        return False
    extra = set(models) - {job["model"]}
    if not aliases or len(extra) != 1 or next(iter(extra)) not in aliases:
        return False
    start, end = record.get("started"), record.get("ended")
    return all(r["thread"] == job["thread_id"]
               and (start is None or r.get("zoned") and start <= r["started"])
               and (end is None or r.get("zoned") and r["ended"] <= end) for r in rows)


def current_mismatch(registry, job, metrics, *, source=_AUTO):
    """Read fresh evidence without changing counters, receipts or prior contradictions."""
    if route_mismatch(job["model"], metrics, provider=job["provider"], details=job["details"]):
        return True
    if not job["thread_id"]:
        return False
    database = source if source is not _AUTO else t3.projection(registry)
    return bool(database and route_mismatch(
        job["model"], {"usageModels": _models(turns(database, job["thread_id"]))},
        provider=job["provider"], details=job["details"]))


def contradicted(registry, task_id, *, item_id=None, source=_AUTO):
    jobs = registry.db.execute("""SELECT provider,model,thread_id,details,json_extract(details,'$.metrics') AS metrics
                                  FROM agents WHERE task_id=? AND status='completed'
                                  AND (? IS NULL OR work_item_id=?)""", (task_id, item_id, item_id)).fetchall()
    if source is _AUTO:
        threads = {job["thread_id"] for job in jobs if job["thread_id"]}
        path = t3.projection(registry) if threads else None
        source = _Measurements(path, threads) if path else None
    return any(current_mismatch(registry, job, json.loads(job["metrics"] or "{}"), source=source)
               for job in jobs)


def require_routes(registry, task_id, *, item_id=None, source=_AUTO):
    if contradicted(registry, task_id, item_id=item_id, source=source):
        raise ValueError("completed agent usage model mismatch")


def _review_packet(details):
    packet = details.get("review_packet_v1")
    if isinstance(packet, dict) and isinstance(packet.get("digest"), str) and packet["digest"]:
        return packet
    return {}


def _review_projection(rows, job, details, explicit):
    """Distinguish a proven review-only receipt from a pending post-READY projection."""
    from .routing import REVIEWS

    if len(rows) not in (1, 2) or job["status"] != "completed" or job["role"] not in REVIEWS:
        return None
    if isinstance(details, str):
        details = json.loads(details)
    result = details.get("review_result_v1") or {}
    record = details.get("settlement_v1") or {}
    packet = _review_packet(details)
    if (details.get("result") != "completed" or details.get("problems") != [] or details.get("scope") != []
            or not packet or "transport_v2" in packet or result.get("complete") is not True
            or result.get("missing") != [] or not _completed_settlement(job, record)
            or record.get("reported") != explicit or not all(_count(explicit.get(k)) for k in _FIELDS)):
        return None
    executed = _execution(job["model"], job["provider"], details)
    if not executed or any(r.get("incomplete") or not r.get("zoned") or r["model"] != executed
                           or r["thread"] != job["thread_id"]
                           or not all(_count(r.get(k)) for k in _FIELDS) for r in rows):
        return None
    ready, *rest = sorted(rows, key=lambda r: r["started"])
    start, end = record.get("started"), record.get("ended")
    if start is None or end is None or not ready["ended"] < start <= end:
        return None
    if not rest:
        return "pending"
    review, = rest
    if start <= review["started"] <= review["ended"] <= end and all(review[k] == explicit[k] for k in _FIELDS):
        return "matched"
    return None


def _merge(rows, model, previous, *, provider=None, details=None, defer_route=False, job=None):
    """Compare immutable completed turns. New turns can extend, never replace, evidence."""
    models = _models(rows)
    evidence = models.union(previous.get("usageModels", ()))
    if previous.get("conflict"):
        # A counter conflict must not hide a later execution on the wrong model.
        return dict(previous, usageModels=sorted(evidence),
                    **dict.fromkeys(_FIELDS))
    if not rows:
        return previous
    result = dict(previous)
    saved = previous.get("projection_v1", {})
    explicit = saved.get("explicit", {k: previous[k] for k in _FIELDS if previous.get(k) is not None})
    totals = summarize(rows)
    # Preserve the original run counters. Only thread-wide claims constrain thread totals.
    review = _review_projection(rows, job, details, explicit) if job is not None and explicit else None
    claims = {} if review else explicit
    saved_details = json.loads(details) if isinstance(details, str) else details or {}
    setup_only = job is not None and job["status"] == "not_dispatched" and saved_details.get("review_setup_v2")
    pending_ready = not setup_only and len(rows) < 2 and _review_packet(saved_details).get("transport_v2") == "ready"
    conflict = (not defer_route and route_mismatch(model, {"usageModels": evidence}, provider=provider, details=details)
                and not pending_alias(job, details, evidence, rows)
                or any(r.get("conflict") for r in rows)
                or not pending_ready
                and any(totals[k] is not None and totals[k] != value for k, value in claims.items()))
    # Keep only digests of host turn IDs, timestamps and counts, never host bodies.
    confirmed = {}
    for row in rows:
        if row.get("incomplete") or row["ended"] is None:
            continue
        key = hashlib.sha256(json.dumps([row["thread"], row["turn"]]).encode()).hexdigest()
        confirmed[key] = [row[k] for k in ("started", "ended", *_FIELDS)]
    for key, old in saved.get("confirmed", {}).items():
        if key not in confirmed or any(a is not None and a != b for a, b in zip(old, confirmed[key])):
            conflict = True
            confirmed[key] = old
    # Thread ownership establishes spend even when T3 omits the turn model.
    # Never fill gaps in model evidence from the requested route.
    model_coverage = ("unknown" if not models else
                      "complete" if all(r["model"] for r in rows) else "incomplete")
    result.update(usageModels=sorted(evidence), usageModelCoverage=model_coverage, usageCoverage=totals["coverage"],
                  projection_v1=dict(confirmed=confirmed, explicit=explicit,
                                     turns=totals["turns"], covered=totals["covered"]))
    if conflict or _below_known(claims, confirmed.values()):
        mark_conflict(result)
    elif review == "pending" or pending_ready or any(row.get("incomplete") for row in rows):
        # Retain explicit evidence for the next refresh without charging an unfinished turn.
        result.update(dict.fromkeys(_FIELDS))
        result["usageCoverage"] = "incomplete"
    else:
        result.update({k: claims.get(k, totals[k]) for k in _FIELDS})
    return result


def measure_child(job, database, previous, *, legacy=False):
    thread = job["thread_id"]
    if legacy and not thread and (job["t3_task_id"] or "").startswith("node:delegated-task:"):
        thread = "thread:" + job["t3_task_id"][5:]
    if database is None or not thread:
        return previous
    rows = turns(database, thread)
    # During settlement the row predates the receipt. Dispatch checks the merged
    # models against the incoming observation before saving any counters.
    if "status" in job.keys() and job["status"] in ("dispatch_pending", "running"):
        return _merge(rows, job["model"], previous, defer_route=True)
    return _merge(rows, job["model"], previous, provider=job["provider"], details=job["details"], job=job)


def unique_parent(db, run_id, thread, start, end):
    """Reject child threads and overlapping parent ownership within the requested window."""
    return (db.execute("SELECT count(*) FROM sessions WHERE run_id=?", (run_id,)).fetchone()[0] == 1
            and not db.execute("SELECT 1 FROM agents WHERE thread_id=?", (thread,)).fetchone()
            and not db.execute("""SELECT 1 FROM sessions s JOIN runs r ON r.id=s.run_id
                WHERE s.thread_id=? AND r.id<>? AND r.started_at<?
                AND (r.finished_at IS NULL OR r.finished_at>?)""", (thread, run_id, end, start)).fetchone())


def _parent_rows(db, run, database):
    thread, start = run["thread_id"], run["started_at"]
    if not thread or start is None:
        return []
    end = run["finished_at"] if run["finished_at"] is not None else time.time()
    if not unique_parent(db, run["id"], thread, start, end):
        return None
    rows = []
    for row in turns(database, thread):
        finish = row["ended"]
        if row["started"] is None:
            # Keep the gap, but do not attribute an undated model to a run.
            rows.append(dict(row, model=None, models=[]))
            continue
        if row["started"] >= end or finish is not None and finish <= start:
            continue
        if row["started"] < start or finish is not None and finish > end:
            return None
        rows.append(row)
    return rows


def measure_parent(db, run, database, previous, *, model=None):
    rows = _parent_rows(db, run, database)
    if rows is None:
        return dict(previous, usageCoverage="ambiguous", **dict.fromkeys(_FIELDS))
    return _merge(rows, model or t3._ASTRA[1], previous)


def save(db, job, metrics, duration=None):
    """One child row per attempt, including adoption after a delayed refresh."""
    args = (metrics.get("inputTokens"), metrics.get("outputTokens"), safe_json(metrics), duration)
    changed = db.execute("""UPDATE usage SET input_tokens=?,output_tokens=?,details=?,
                            duration_s=coalesce(?,duration_s)
                            WHERE task_id=? AND agent_id=? AND run_id=?""",
                         (*args, job["task_id"], job["id"], job["run_id"]))
    if changed.rowcount > 1:
        raise ValueError("ambiguous saved child measurements")
    if not changed.rowcount:
        db.execute("""INSERT INTO usage(input_tokens,output_tokens,details,duration_s,task_id,agent_id,run_id,source)
                      VALUES(?,?,?,?,?,?,?,'t3')""", (*args, job["task_id"], job["id"], job["run_id"]))


def changes(db, task_id, database, *, parents_only=False):
    """Calculate the same terminal measurements for guidance and guarded refresh."""
    if database is None:
        return
    if not parents_only:
        for job in db.execute("""SELECT * FROM agents WHERE task_id=? AND thread_id IS NOT NULL
                                 AND status IN ('stopped','completed','failed','cancelled','not_dispatched')""",
                              (task_id,)):
            prior = json.loads(job["details"]).get("metrics", {})
            metrics = measure_child(job, database, prior)
            if metrics != prior:
                yield job, job["run_id"], metrics
    task_row = db.execute("SELECT details FROM tasks WHERE id=?", (task_id,)).fetchone()
    parent_model = (json.loads(task_row[0]).get("routing_v1", {}).get("parent", {}).get("model")
                    if task_row else None)
    for run in db.execute("""SELECT r.*,s.thread_id FROM runs r JOIN sessions s ON s.run_id=r.id
                             WHERE r.task_id=? AND s.thread_id IS NOT NULL""", (task_id,)):
        saved = db.execute("SELECT * FROM usage WHERE run_id=? AND agent_id IS NULL", (run["id"],)).fetchall()
        if saved and (len(saved) != 1 or saved[0]["source"] != "t3.parent.v1"):
            continue  # Never combine host totals with a legacy/manual aggregate.
        prior = json.loads(saved[0]["details"]) if saved else {}
        metrics = measure_parent(db, run, database, prior, model=parent_model)
        if metrics != prior:
            yield None, run["id"], metrics


def update(registry, task_id, *, parents_only=False, source=_AUTO):
    """Refresh within the caller's transaction. Never weaken a saved conflict."""
    db = registry.db
    database = source if source is not _AUTO else observations(registry, task_id)
    if database is None:
        return None
    changed = 0
    for job, run_id, metrics in changes(db, task_id, database, parents_only=parents_only):
        if job is not None:
            save(db, job, metrics)
            details = json.loads(job["details"])
            details["metrics"] = metrics
            db.execute("UPDATE agents SET details=? WHERE id=?", (safe_json(details), job["id"]))
        else:
            args = (metrics.get("inputTokens"), metrics.get("outputTokens"), safe_json(metrics))
            if not db.execute("""UPDATE usage SET input_tokens=?,output_tokens=?,details=?
                                 WHERE run_id=? AND agent_id IS NULL""", (*args, run_id)).rowcount:
                db.execute("""INSERT INTO usage(input_tokens,output_tokens,details,task_id,run_id,source)
                              VALUES(?,?,?,?,?,'t3.parent.v1')""", (*args, task_id, run_id))
        changed += 1
    return changed


def refresh(registry, task_id, owner, generation):
    """No new checkpoint when every measurement is unchanged."""
    row = life.state(registry.db, task_id)
    life._check_owner(row, owner, generation)
    life.inspect_bound(row)
    with life._live(registry, row) as db:
        changed = update(registry, task_id)
        if changed is None:
            raise ValueError("authorized local T3 projection unavailable")
        if changed:
            life._record(registry, db, row, "usage_refreshed", {"changed": changed})
        return {"changed": changed}
