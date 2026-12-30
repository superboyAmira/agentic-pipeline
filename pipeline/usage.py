"""Read T3 turn metrics from an explicit database. Never use context occupancy."""
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import time


_FIELDS = ("inputTokens", "outputTokens", "cachedInputTokens")
_SQL = """
    SELECT provider_turn_id, started_at, completed_at,
           json_extract(payload_json, '$.model'),
           json_extract(payload_json, '$.turnTokenUsage')
    FROM orchestration_v2_projection_provider_turns
    WHERE thread_id = ?
    ORDER BY started_at
"""


def _epoch(stamp):
    return datetime.fromisoformat(stamp).timestamp()


def _count(n):
    return type(n) is int and n >= 0


def _deduplicate(rows):
    unique = {}
    for row in rows:
        key = (row["thread"], row["turn"])
        if key not in unique:
            unique[key] = row
        elif unique[key] != row:
            # Conflicting observations must never increase the reported coverage.
            unique[key] = dict(unique[key], **dict.fromkeys(_FIELDS))
    return list(unique.values())


def turns(database: Path, thread: str) -> list[dict]:
    """Missing, busy or incompatible projections supply no measurements."""
    if not thread or not database.is_file():
        return []
    try:
        with closing(sqlite3.connect(database.absolute().as_uri() + "?mode=ro",
                                     uri=True, timeout=0.2)) as db:
            rows = []
            for turn, start, end, model, raw in db.execute(_SQL, (thread,)):
                usage = json.loads(raw) if raw else {}
                if not isinstance(turn, str) or not turn or not isinstance(usage, dict):
                    return []
                begin = _epoch(start)
                finish = _epoch(end) if end else None
                complete = (finish is not None and finish >= begin and usage.get("usageScope") == "main_agent"
                            and usage.get("usageStatus") == "complete"
                            and all(_count(usage.get(k)) for k in ("inputTokens", "outputTokens")))
                counts = {k: usage[k] if complete and _count(usage.get(k)) else None for k in _FIELDS}
                rows.append(dict(thread=thread, turn=turn, started=begin, ended=finish,
                                 model=model if isinstance(model, str) else None, **counts))
            return _deduplicate(rows)
    except (sqlite3.Error, OSError, ValueError, OverflowError, TypeError):
        return []


def summarize(rows) -> dict:
    """Preserve unknown totals independently for each metric, including cache hits."""
    rows = _deduplicate(rows)
    covered = sum(all(_count(r.get(k)) for k in ("inputTokens", "outputTokens")) for r in rows)
    totals = {k: sum(r[k] for r in rows) if rows and all(_count(r.get(k)) for r in rows) else None
              for k in _FIELDS}
    return dict(**totals, turns=len(rows), covered=covered,
                coverage="unknown" if not rows else "complete" if covered == len(rows) else "incomplete")


def child(job: dict, *, database: Path) -> dict:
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
    result["usageModels"] = sorted({r["model"] for r in rows if r["model"]})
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


def parent_turns(events: list[dict], *, database: Path) -> list[dict]:
    """Merge saved measurements with live turns. Do not prorate across attempts."""
    saved = _deduplicate(r for e in events if e.get("type") == "t3_usage" for r in e["turns"])
    rows = {(r["thread"], r["turn"]): r for r in saved}
    sources = {}
    for mark, until in _windows(events):
        thread = mark["thread"]
        if thread not in sources:
            sources[thread] = turns(database, thread)
        for row in sources[thread]:
            end = row["ended"]
            if row["started"] >= until or (end is not None and end <= mark["ts"]):
                continue
            inside = end is not None and mark["ts"] <= row["started"] and end <= until
            item = dict(row, run_id=mark.get("run_id"), session=mark.get("session"),
                        step=mark["step"] if inside else None, attempt=mark.get("attempt") if inside else None)
            key = (thread, row["turn"])
            if key in rows and rows[key].get("run_id") != item["run_id"]:
                item.update(run_id=None, session=None, step=None, attempt=None)
            rows[key] = item
    return sorted(rows.values(), key=lambda r: r["started"])
