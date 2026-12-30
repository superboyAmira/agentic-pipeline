"""Read bounded legacy evidence into quarantine. No live tasks or leases."""
import hashlib
import itertools
import json
import os
from pathlib import Path
import re
import stat
from uuid import uuid4

from .artifacts import _directory
from .privacy import redact, safe_json, sensitive_name

_MAX_BYTES = 512 * 1024
_MAX_TOTAL = 4 * 1024 * 1024
_MAX_FILES = 128
_MAX_ENTRIES = 256
_MAX_SCAN = 6 * _MAX_ENTRIES  # Five evidence trees and the current session.
# Retain structured evidence, never arbitrary logs, prompts, provider responses or commands.
_FIELDS = frozenset("""
schema client id run_id task_id session session_dir plan branch entry goal status current_step
steps gates gates_passed verify counters limits open_findings blocked_reason created updated
decisions attempts attempt step position name title reason scope verdict summary severity path line
t3 jobs request_id taskId childThreadId runId environmentId clientRequestId role provider providerInstanceId
model executedModel observed requested type ts thread start end started_at finished_at duration_s
wall_s active_steps_wall_s session_wall_s inputTokens outputTokens cachedInputTokens input_tokens
output_tokens cost cost_usd tools repeats metrics usage usageScope usageStatus usageCoverage
head fingerprint digest exit_code green partial passed failed not_run results checks change
label artifact_id verification_id source next_action note target findings review_yield turns turn
at started ended approved result replan_history reentered cleared resets counter value limit from
thread_id environment_id requestId agent_id work_item_id step_id job_id session_id jobId
parent_in parent_out sub_in sub_out subagents_in subagents_out available
task_retries verify_repairs replan_cycles limit_hits review_rounds attempts_by_step count
""".split())
_MAPS = {"steps", "gates", "counters", "limits", "jobs", "attempts", "attempts_by_step", "decisions"}
_KEY = re.compile(r"[a-zA-Z0-9_.:-]{1,128}")
_PRIVATE_FIELD = re.compile(r"prompt|transcript|messages|command|content|raw|stdout|stderr|chat|payload", re.I)


def read_text(root: Path, relative: Path, *, limit=_MAX_BYTES):
    """Open a regular file through pinned directories. No links or special files."""
    if relative.is_absolute() or not relative.parts or ".." in relative.parts:
        raise ValueError("unsafe relative path")
    with _directory(root, relative.parts[:-1]) as directory:
        fd = os.open(relative.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
                raise ValueError("unsafe or oversized file")
            data = stream.read(limit + 1)
    if len(data) > limit or b"\0" in data:
        raise ValueError("oversized or binary file")
    return data.decode("utf-8")


def _project(value, field="", depth=0):
    if depth > 12:
        raise ValueError("excessive nesting")
    if isinstance(value, list):
        if len(value) > 1024:
            raise ValueError("oversized list")
        # List members are records, not keyed maps of job IDs or decision scopes.
        return [_project(v, depth=depth + 1) for v in value]
    if isinstance(value, dict):
        if "role" in value and "content" in value:
            return None
        result = {}
        for k, v in value.items():
            if k == "tokens" and isinstance(v, dict):
                # Keep legacy counts without treating unmeasured token fields as zero.
                result["usage_counts"] = _project(v, k, depth + 1)
            elif field == "counter_scopes" and _KEY.fullmatch(k) and not sensitive_name(k) and type(v) is int:
                result[k] = v
            elif k in _FIELDS or (field in _MAPS and _KEY.fullmatch(k)
                                  and not _PRIVATE_FIELD.search(k) and not sensitive_name(k)):
                result[k] = _project(v, "counter_scopes" if field == "counters" else k, depth + 1)
        return result
    if isinstance(value, str) and (len(value) > 4096 or value.lstrip().startswith(("{", "["))):
        raise ValueError("unbounded or embedded data")
    return value


def _decode(text, kind):
    if kind in ("plan", "session"):
        if not text.strip() or re.search(r"(?im)^\s*(?:#+\s*)?(user|assistant|system|transcript)\b", text):
            raise ValueError("empty or transcript-like document")
        return redact(text)
    rows = [json.loads(s) for s in text.splitlines() if s.strip()] if kind == "telemetry" else [json.loads(text)]
    if not rows or len(rows) > 1024 or any(not isinstance(row, dict) for row in rows):
        raise ValueError("expected bounded records")
    if any(type(row.get("schema", 1)) is not int or row.get("schema", 1) != 1 for row in rows):
        raise ValueError("unknown schema")
    records = [_project(row) for row in rows]
    if not all(records):
        raise ValueError("unsupported record")
    return records if kind == "telemetry" else records[0]


def _reference(state, key):
    """Allow only the same components and depths as bounded discovery."""
    value = state.get(key)
    if not isinstance(value, str):
        return None
    path = Path(value)
    prefix = Path("docs/plans" if key == "plan" else "docs/agentic")
    if not path.is_relative_to(prefix) or not 1 <= len(path.parts) - len(prefix.parts) <= 2:
        return None
    if any(part == ".." or not _KEY.fullmatch(part) or sensitive_name(part) for part in path.parts):
        return None
    if key == "plan" and not path.name.endswith(".md"):
        return None
    return path


def import_legacy(registry, path: Path):
    """Read priority evidence first, then discover additional files in known trees."""
    if path.expanduser().is_symlink():
        raise ValueError("expected direct legacy project directory")
    try:
        root = path.expanduser().resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ValueError("missing or inaccessible legacy project") from exc
    home = registry.home.resolve()
    if not root.is_dir() or root.is_relative_to(home) or home.is_relative_to(root):
        raise ValueError("expected separate legacy project directory")
    source_id = hashlib.sha256(os.fsencode(root)).hexdigest()
    warnings, records = [], []
    remaining = _MAX_TOTAL
    scanned = 0
    attempted, visited = set(), set()

    def collect(rel, kind):
        nonlocal remaining
        if rel in attempted or len(attempted) >= _MAX_FILES or remaining <= 0:
            return
        attempted.add(rel)
        try:
            text = read_text(root, rel, limit=min(_MAX_BYTES, remaining))
            remaining -= len(text.encode())
            data = _decode(text, kind)
            payload = safe_json(dict(kind=kind, relative_path=str(rel), evidence=data,
                                     requires_reconciliation=True))
            sha = hashlib.sha256(payload.encode()).hexdigest()
            records.append((rel, kind, data, payload, sha))
            return data
        except FileNotFoundError:
            attempted.discard(rel)
        except (ValueError, OSError, RecursionError, OverflowError):
            warnings.append(f"invalid or unsupported evidence: {rel}")

    def visit(folder, kind, depth):
        nonlocal scanned
        if folder in visited:
            return
        visited.add(folder)
        try:
            with _directory(root, folder.parts) as fd, os.scandir(fd) as entries:
                limit = min(_MAX_ENTRIES + 1, _MAX_SCAN - scanned)
                names = sorted(e.name for e in itertools.islice(entries, limit))
                scanned += len(names)
                if len(names) == limit:
                    warnings.append("directory scan limit reached")
                skipped_logs = 0
                for name in names[:_MAX_ENTRIES]:
                    if len(attempted) >= _MAX_FILES or len(visited) >= _MAX_FILES or remaining <= 0:
                        warnings.append("import budget reached")
                        break
                    rel = folder / name
                    if kind == "state" and not re.fullmatch(r"loop-state(?:\.[\w.+-]+)?\.json", name):
                        continue
                    if rel in attempted or rel in visited:
                        continue
                    if sensitive_name(name) or not _KEY.fullmatch(name):
                        warnings.append("unsafe name omitted")
                        continue
                    try:
                        mode = os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode
                        if stat.S_ISDIR(mode) and depth:
                            visit(rel, kind, depth - 1)
                            continue
                        if kind == "verification" and stat.S_ISREG(mode) and name.endswith(".log"):
                            skipped_logs += 1
                            continue
                        suffix = {"plan": ".md", "session": ".md", "telemetry": ".jsonl"}.get(kind, ".json")
                        if not stat.S_ISREG(mode) or not name.endswith(suffix):
                            warnings.append(f"unsupported evidence: {rel}")
                            continue
                        collect(rel, kind)
                    except OSError:
                        warnings.append(f"invalid or unsupported evidence: {rel}")
                if skipped_logs:
                    warnings.append(f"unsupported verification logs omitted: {skipped_logs} in {folder}")
        except FileNotFoundError:
            pass
        except OSError:
            warnings.append(f"unsafe or inaccessible directory: {folder}")

    state = collect(Path(".llm/loop-state.json"), "state") or {}
    for name in ("checkpoint.json", "last.json"):
        collect(Path(".llm/verify") / name, "verification")
    collect(Path(".llm/telemetry/t3/events.jsonl"), "telemetry")
    plan = _reference(state, "plan")
    if plan:
        collect(plan, "plan")
    session = _reference(state, "session_dir")
    if session:
        for name in ("progress.md", "README.md", "planning.md", "brainstorm.md",
                     "needs-documenting.md", "telemetry.md"):
            collect(session / name, "session")
        visit(session, "session", 4 - len(session.parts))
    for folder, kind, depth in ((".llm", "state", 0), (".llm/verify", "verification", 1),
                                (".llm/telemetry", "telemetry", 1), ("docs/agentic", "session", 2),
                                ("docs/plans", "plan", 1)):
        visit(Path(folder), kind, depth)
    found = {str(rel) for rel, *_ in records}
    if ".llm/loop-state.json" not in found:
        warnings.append("missing current loop state")
    for rel, kind, data, *_ in records:
        if kind == "state":
            if not all(data.get(key) for key in ("run_id", "session", "status")):
                warnings.append(f"incomplete state: {rel}")
            for key in ("session_dir", "plan"):
                if data.get(key) is None:
                    continue
                ref = _reference(data, key)
                if not ref or not any(p.startswith(f"{ref}/") if key == "session_dir" else p == str(ref)
                                      for p in found):
                    warnings.append(f"missing or unsafe {key}: {rel}")
    imported = []
    with registry.transaction() as db:
        for rel, kind, _, payload, sha in records:
            source = f"{source_id}/{rel}"
            key = uuid4().hex
            added = db.execute("""INSERT INTO imports(id,source,sha256,status,details)
                VALUES(?,?,?,'quarantined',?) ON CONFLICT(source,sha256) DO NOTHING""",
                               (key, source, sha, payload)).rowcount
            if not added:
                key = db.execute("SELECT id FROM imports WHERE source=? AND sha256=?", (source, sha)).fetchone()[0]
            imported.append(dict(id=key, kind=kind, path=str(rel), added=bool(added)))
    return dict(records=imported, added=sum(r["added"] for r in imported), warnings=warnings,
                requires_reconciliation=True, status="quarantined")


def imports(registry, import_id=None):
    """List metadata or inspect one checksummed record without promoting it."""
    if import_id is None:
        return [dict(row) for row in registry.db.execute("""
            SELECT id,source,sha256,status,created_at,substr(source,instr(source,'/')+1) path
            FROM imports ORDER BY rowid DESC""")]
    row = registry.db.execute("SELECT * FROM imports WHERE id=?", (import_id,)).fetchone()
    if not row:
        raise ValueError("unknown import")
    if hashlib.sha256(row["details"].encode()).hexdigest() != row["sha256"]:
        raise ValueError("import checksum mismatch")
    data = json.loads(row["details"])
    return dict(id=row["id"], sha256=row["sha256"], source=row["source"], status=row["status"],
                kind=data["kind"], path=data["relative_path"], evidence=data["evidence"],
                requires_reconciliation=True)
