"""Structured T3 evidence. Native identifiers are opaque, never URL components."""
from contextlib import contextmanager, nullcontext
import hashlib
import json
import re
import sqlite3
import sys

from . import lifecycle as life, t3
from .privacy import REDACTED, redact, unique_fields


_RUN_ORDINAL = re.compile(r"^(.+:ordinal:)([1-9][0-9]*)$")


def same_run_lineage(initial, terminal) -> bool:
    """True when terminal is the same T3 child thread run or a later :ordinal:N continuation."""
    if initial == terminal:
        return True
    if not isinstance(initial, str) or not isinstance(terminal, str):
        return False
    a, b = _RUN_ORDINAL.fullmatch(initial), _RUN_ORDINAL.fullmatch(terminal)
    return bool(a and b and a.group(1) == b.group(1) and int(b.group(2)) >= int(a.group(2)))


COLUMNS = {"taskId": "t3_task_id", "childThreadId": "thread_id",
           "environmentId": "environment_id", "runId": "t3_run_id"}
_HOST = {*COLUMNS, *t3.RUN_IDS, *t3.SETTLEMENT_FIELDS, *t3.TIMING_FIELDS,
         "status", "clientRequestId", "changedFiles", "checkout", "reviewDelivery", "reviewActivity",
         "reviewDeliveryV2", "reviewActivityV2"}
_ROUTE = {"providerInstanceId", "driverKind", "model", "options", "executedModel"}


def read():
    """Do not echo stdin, even when malformed. Ignore native output and briefs."""
    raw = sys.stdin.read(2**20 + 1)
    if len(raw) > 2**20:
        raise ValueError("oversized T3 receipt")
    return parse(raw)


def parse(raw):
    try:
        return json.loads(raw, object_pairs_hook=unique_fields, parse_constant=lambda _: _invalid())
    except (ValueError, RecursionError) as exc:
        raise ValueError("invalid or duplicate JSON receipt fields") from exc


def _invalid():
    raise ValueError("invalid T3 receipt")


def project(raw):
    """Accept a native result or {host, observed, metrics, summary}."""
    if not isinstance(raw, dict):
        _invalid()
    host = raw.get("host", raw)
    if not isinstance(host, dict) or ("host" in raw and raw.keys() - {"host", "observed", "metrics", "summary"}):
        _invalid()
    # Do not silently drop differently spelled binding or settlement evidence.
    aliases = {k.lower() for k in _HOST | _ROUTE} | {
        "threadid", "requestid", "childtaskid", "resultrunid", "provider", "actualmodel", "modelid"}
    for key in host.keys() - _HOST - _ROUTE:
        if (key.lower().replace("_", "").replace("-", "") in aliases
                or key.lower().startswith(("review", "tool", "activity"))
                or "pending" in key.lower() or "timeout" in key.lower()):
            _invalid()
    direct = {k: host[k] for k in _ROUTE if k in host}
    routes = [r for r in (raw.get("observed"), host.get("observed"), direct or None) if r is not None]
    if any(r != routes[0] for r in routes):
        raise ValueError("conflicting T3 routes")
    observed = routes[0] if routes else None
    if observed is not None and (not isinstance(observed, dict) or observed.keys() - _ROUTE):
        _invalid()
    projected = {k: host[k] for k in _HOST if k in host}
    if "checkout" in projected:
        projected["checkout"] = t3.checkout(projected["checkout"])
    return dict(host=projected, observed=observed,
                metrics=raw.get("metrics"), summary=raw.get("summary"))


def submit(registry, task_id, owner, generation, *, request_id, status=None, adopt=False, summary=None,
           settle=False):
    """Omit status for native settlement. Use settle=True for a partial delivery."""
    from .dispatch import record

    fields = project(read())
    if summary is not None:
        if fields["summary"] is not None and fields["summary"] != summary:
            raise ValueError("conflicting receipt summaries")
        fields["summary"] = summary
    return record(registry, task_id, owner, generation, request_id=request_id, status=status,
                  adopt=adopt, structured=True, settle=settle, **fields)


def digest(host, status, observed, summary, metrics, adopt):
    # Only compare submitted evidence. Metering may arrive later or be offline.
    fields = {k: host[k] for k in _HOST if k in host}
    encoded = json.dumps([fields, status, observed, summary, metrics, adopt],
                         sort_keys=True, allow_nan=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def identities(job, host):
    if not isinstance(host, dict) or host.get("clientRequestId", job["request_id"]) != job["request_id"]:
        raise ValueError("invalid host request")
    if any(key in host for key in t3.RUN_IDS):
        primary = [life._label(host[key], key) for key in ("childRunId", "runId") if host.get(key) is not None]
        if len(set(primary)) > 1:
            raise ValueError("T3 run identity mismatch")
        terminal = (life._label(host["latestTerminalRunId"], "latestTerminalRunId")
                    if host.get("latestTerminalRunId") is not None else None)
        base = primary[0] if primary else None
        if base is not None and terminal is not None and not same_run_lineage(base, terminal):
            raise ValueError("T3 run identity mismatch")
        canonical = base if base is not None else terminal
        if base is None and terminal is not None and job["t3_run_id"] and same_run_lineage(job["t3_run_id"], terminal):
            canonical = job["t3_run_id"]
        host = dict(host, runId=canonical)
    result = {}
    for key, column in COLUMNS.items():
        value = host.get(key) if key == "taskId" else host.get(key, job[column])
        if value is None and key != "taskId" and job[column] is None:
            continue
        life._label(value, key)
        if job[column] and value != job[column]:
            raise ValueError("T3 identity mismatch")
        result[column] = value
    return result


def complete(job, host, values):
    """Require all four bindings on this receipt, never inferred from an earlier turn."""
    return (host.get("clientRequestId") == job["request_id"] and bool(host.get("childThreadId"))
            and any(host.get(k) for k in t3.RUN_IDS)
            and all(values.get(k) and REDACTED not in values[k]
                    for k in ("t3_task_id", "thread_id", "t3_run_id")))


def saved_setup(db, job, details):
    """Authenticate the optional pre-send READY record against its fenced event."""
    from .review_transport import exact

    setup = details.get("review_setup_v2")
    packet = details.get("review_packet_v1")
    if setup is None and (not isinstance(packet, dict) or packet.get("transport_v2") != "ready"):
        return None
    events = db.execute("""SELECT details FROM events WHERE kind='review_setup'
        AND task_id=? AND run_id=? AND generation=? AND json_extract(details,'$.request_id')=?""",
        (job["task_id"], job["run_id"], job["generation"], job["request_id"])).fetchall()
    if not events and setup is None:
        return None
    if (len(events) != 1 or not isinstance(setup, dict)
            or not exact(json.loads(events[0][0]), dict(request_id=job["request_id"], agent_id=job["id"],
                                                        review_setup_v2=setup))
            or any(job[k] != setup["identities"].get(k) for k in ("thread_id", "environment_id"))):
        raise ValueError("inconsistent READY setup evidence")
    if setup.get("blocked") == "budget":
        # Preserve the original setup event and authenticate the later release separately.
        authorized = db.execute("""SELECT details FROM events WHERE kind='review_send_authorized'
            AND task_id=? AND run_id=? AND generation=? AND json_extract(details,'$.request_id')=?""",
            (job["task_id"], job["run_id"], job["generation"], job["request_id"])).fetchall()
        if len(authorized) == 1 and exact(json.loads(authorized[0][0]),
                                          dict(request_id=job["request_id"], agent_id=job["id"])):
            return {k: v for k, v in setup.items() if k != "blocked"}
    return setup


def unique(registry, job, values, *, setup=False):
    def conflict(db):
        own = db is registry.db
        for column, value in values.items():
            if column == "environment_id":
                continue
            if (db.execute(f"SELECT 1 FROM agents WHERE {column}=? AND id IS NOT ?",
                           (value, job["id"] if own else None)).fetchone()
                    or db.execute("""SELECT 1 FROM events WHERE kind='identity_repaired'
                                     AND json_extract(details,?)=?""",
                                  ("$.previous." + column, value)).fetchone()
                    and (not own or job[column] != value)
                    or column in ("t3_task_id", "t3_run_id") and db.execute(
                        """SELECT 1 FROM events WHERE kind='agent_result'
                           AND json_extract(details,?)=?
                           UNION ALL SELECT 1 FROM events WHERE kind='review_setup'
                           AND json_extract(details,?)=? AND json_extract(details,'$.agent_id') IS NOT ?""",
                        ("$.review_delivery_v2.setup.identities." + column, value,
                         "$.review_setup_v2.identities." + column, value, job["id"] if own and setup else None)
                    ).fetchone()
                    or (column == "thread_id" and db.execute(
                        "SELECT 1 FROM sessions WHERE thread_id=?", (value,)).fetchone())):
                return True
        return False

    if conflict(registry.db) or registry.peer_conflict(conflict):
        raise ValueError("duplicate T3 identity")


def bind(registry, job, values):
    unique(registry, job, values)
    for column, value in values.items():
        registry.db.execute(f"UPDATE agents SET {column}=? WHERE id=?", (value, job["id"]))


@contextmanager
def host_snapshot(registry):
    """Open the authorized host once, including all repairs in one takeover."""
    from .guidance import _snapshot

    path = t3.projection(registry)
    if path is None:
        raise ValueError("authorized local T3 projection unavailable")
    try:
        with _snapshot(path, private=False) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            yield db
    except (sqlite3.Error, OSError) as exc:
        raise ValueError("cannot verify local T3 projection") from exc


def _native(registry, parent, request_id, environment, snapshot=None):
    """Require a unique dispatch and both native nodes in one host snapshot."""
    with host_snapshot(registry) if snapshot is None else nullcontext(snapshot) as db:
        rows = db.execute("""
            SELECT thread_id, json_extract(payload_json,'$.input.clientRequestId'),
                   json_extract(payload_json,'$.output.taskId'),
                   json_extract(payload_json,'$.output.childThreadId'),
                   json_extract(payload_json,'$.output.childRunId'),
                   json_extract(payload_json,'$.output.runId'),
                   json_extract(payload_json,'$.output.latestTerminalRunId'),
                   json_extract(payload_json,'$.output.clientRequestId'),
                   json_extract(payload_json,'$.output.environmentId')
            FROM orchestration_v2_projection_turn_items
            WHERE type='dynamic_tool'
              AND json_extract(payload_json,'$.toolName')='t3-code-direct.delegate_task'
              AND json_extract(payload_json,'$.input.clientRequestId')=? LIMIT 2
        """, (request_id,)).fetchall()
        if len(rows) != 1 or rows[0][:2] != (parent, request_id):
            raise ValueError("missing or ambiguous original T3 dispatch")
        task, thread, run = (life._label(v, "projected identity") for v in rows[0][2:5])
        run_id, latest_run, out_req, out_env = rows[0][5:]
        if (run_id is not None and run_id != run
                or latest_run is not None and not same_run_lineage(run, latest_run)
                or out_req is not None and out_req != request_id
                or out_env is not None and out_env != environment):
            raise ValueError("conflicting projected T3 identities")
        # Also reject reuse under a different request, even outside this session.
        count = db.execute("""
            SELECT count(*) FROM orchestration_v2_projection_turn_items
            WHERE type='dynamic_tool'
              AND json_extract(payload_json,'$.toolName')='t3-code-direct.delegate_task'
              AND (json_extract(payload_json,'$.output.taskId')=?
                OR json_extract(payload_json,'$.output.childThreadId')=?
                OR json_extract(payload_json,'$.output.childRunId')=?
                OR json_extract(payload_json,'$.output.runId')=?
                OR json_extract(payload_json,'$.output.latestTerminalRunId')=?)
        """, (task, thread, run, run, run)).fetchone()[0]
        if count != 1:
            raise ValueError("duplicate T3 dispatch identity")
        nodes = "orchestration_v2_projection_nodes"
        fields = {row[1] for row in db.execute(f"PRAGMA table_info({nodes})")}
        status = "status" if "status" in fields else "NULL"
        parents = db.execute(f"SELECT kind,thread_id,{status} FROM {nodes} WHERE node_id=? LIMIT 2",
                             (task,)).fetchall()
        children = db.execute(f"""SELECT thread_id,run_id,{status} FROM {nodes}
            WHERE kind='root_turn' AND (thread_id=? OR run_id=?) LIMIT 2""", (thread, run)).fetchall()
        if (len(parents) != 1 or parents[0][:2] != ("subagent", parent)
                or len(children) != 1 or children[0][:2] != (thread, run)
                or "status" in fields and any(row[2] != "completed" for row in parents + children)):
            raise ValueError("ambiguous or unconfirmed T3 nodes")
        return dict(t3_task_id=task, thread_id=thread, t3_run_id=run)


def _proposal(registry, row, request_id, snapshot=None):
    from .dispatch import _job

    db = registry.db
    job, details = _job(db, row["task_id"], request_id)
    if (job["status"] != "running" or not job["t3_task_id"]
            or details.get("receipt_v1", {}).get("structured")
            or db.execute("""SELECT 1 FROM events WHERE task_id=? AND kind='identity_repaired'
                             AND json_extract(details,'$.request_id')=?""", (row["task_id"], request_id)).fetchone()
            or job["run_id"] != row["run_id"] or job["generation"] != row["generation"]
            or details.get("launch", {}).get("clientRequestId") != request_id):
        raise ValueError("expected a legacy live binding for this generation")
    sessions = db.execute("""SELECT thread_id,environment_id,owner,generation FROM sessions
                          WHERE task_id=? AND run_id=?""", (row["task_id"], row["run_id"])).fetchall()
    events = db.execute("""SELECT run_id,generation,json_extract(details,'$.agent_id') FROM events
                        WHERE task_id=? AND kind='dispatch_pending'
                        AND json_extract(details,'$.request_id')=?""", (row["task_id"], request_id)).fetchall()
    if (len(sessions) != 1 or sessions[0][2:] != (row["owner"], row["generation"])
            or not sessions[0][0] or len(events) != 1
            or tuple(events[0]) != (job["run_id"], job["generation"], job["id"])):
        raise ValueError("missing original session or dispatch evidence")
    parent, env = sessions[0][:2]
    if job["environment_id"] is not None and job["environment_id"] != env:
        raise ValueError("foreign T3 environment")
    values = _native(registry, parent, request_id, env, snapshot)
    previous = {k: job[k] for k in values}
    if not any(v is not None and v != values[k] for k, v in previous.items()):
        raise ValueError("no historical identity mismatch")
    return job, dict(request_id=request_id, agent_id=job["id"], previous=previous, proposed=values,
                     parent=parent, environment=env, original_generation=job["generation"])


def inspect(registry, task_id, *, request_id):
    row = life.state(registry.db, task_id)
    job, audit = _proposal(registry, row, request_id)
    unique(registry, job, audit["proposed"])
    return audit


def correct(registry, row, request_id, host, reason, snapshot=None):
    """Called only inside a guarded transition or the atomic resume transaction."""
    db = registry.db
    if not db.in_transaction:
        raise ValueError("repair requires a transaction")
    t3.validate_status(host, "completed")
    job, audit = _proposal(registry, row, request_id, snapshot)
    t3.validate_access(host, json.loads(job["details"]))
    blank = dict(job, t3_task_id=None, thread_id=None, t3_run_id=None)
    values = identities(blank, host)
    if (values.get("environment_id", audit["environment"]) != audit["environment"]
            or {k: v for k, v in values.items() if k != "environment_id"} != audit["proposed"]
            or host.get("clientRequestId", request_id) != request_id):
        raise ValueError("settled T3 evidence does not match original dispatch")
    audit.update(reason=life._text(reason), source="local_t3_projection", status="completed",
                 settlement={k: host[k] for k in t3.SETTLEMENT_FIELDS if k in host})
    if redact(audit) != audit:
        raise ValueError("unsafe identity evidence")
    bind(registry, job, values)
    db.execute("""UPDATE agents SET details=json_set(json_remove(details,'$.receipt_v1'),
                  '$.repaired_v1','completed'),updated_at=unixepoch() WHERE id=?""", (job["id"],))
    from .verification import invalidate
    invalidate(db, row["task_id"])
    return audit


def repair(registry, task_id, owner, generation, *, request_id, reason):
    fields = project(read())
    event = {}
    with registry.allocation_lock(), life.guard(
            registry, task_id, owner, generation, kind="identity_repaired", details=event) as (db, _):
        job = db.execute("SELECT details FROM agents WHERE task_id=? AND request_id=?",
                         (task_id, request_id)).fetchone()
        if fields["observed"] is not None and job:
            t3.validate_observed(json.loads(job[0])["launch"]["target"], fields["observed"])
        event.update(correct(registry, life.state(db, task_id), request_id, fields["host"], reason))
        return event
