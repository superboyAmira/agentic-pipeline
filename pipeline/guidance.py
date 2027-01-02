"""Read-only, bounded continuation guidance. Host measurements never enter storage."""
from contextlib import closing, contextmanager
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import sqlite3
import stat
import struct
import subprocess
import sys
import time

from . import (analytics, batch, budgets, dispatch, integration, lifecycle as life, recovery, review_packet,
               reviews, routing, t3, usage, verification, workflow)
from .artifacts import read_artifact
from .privacy import redact
from .registry import Registry, SCHEMA_VERSION, active_slots, default_home, validate_profile

VIEWS = ("compact", "normal", "diagnostic")
_THRESHOLDS = ((90, "checkpoint_before_compaction"), (85, "checkpoint_now"),
               (75, "prepare_checkpoint"), (60, "summarize_progress"))


def _wal_image(data, wal, shm):
    """SQLite mode=ro still writes reader marks to -shm. Replay only the
    committed prefix identified by both wal-index headers, entirely in RAM.
    See sqlite.org/walformat.html and sqlite.org/fileformat2.html section 4.
    """
    def require(valid):
        if not valid:
            raise ValueError("inconsistent registry WAL, retry next")

    require(len(wal) >= 32 and len(shm) >= 32768 and len(shm) % 32768 == 0
            and shm[:48] == shm[48:96] and shm[12] == 1)
    magic, version, page = struct.unpack_from(">III", wal)
    encoded_page = 1 if page == 65536 else page
    frames, pages, first, second = struct.unpack_from("=4I", shm, 16)
    require(magic in (0x377f0682, 0x377f0683) and version == 3007000
            and struct.unpack_from("=I", shm)[0] == version and shm[32:40] == wal[16:24]
            and 512 <= page <= 65536 and page & (page - 1) == 0
            and shm[13] == (magic & 1) and struct.unpack_from("=H", shm, 14)[0] == encoded_page
            and struct.unpack_from("=I", shm, 96)[0] <= frames
            and len(wal) >= 32 + frames * (page + 24) and (len(wal) - 32) % (page + 24) == 0 and pages
            and data.startswith(b"SQLite format 3\0") and len(data) % page == 0
            and struct.unpack_from(">H", data, 16)[0] == encoded_page
            and pages * page <= len(data) + len(wal))
    words = struct.Struct(">II" if magic & 1 else "<II")

    def checksum(chunk, a=0, b=0, order=words):
        for x, y in order.iter_unpack(chunk):
            a = (a + x + b) & 0xffffffff
            b = (b + y + a) & 0xffffffff
        return a, b

    state = checksum(wal[:24])
    require(state == struct.unpack_from(">II", wal, 24))
    # Identical wal-index copies share a native-endian checksum, independent of WAL byte order.
    require(checksum(shm[:40], order=struct.Struct("=II")) == struct.unpack_from("=II", shm, 40))
    if not frames:
        # RESTART retains the prior frame checksum. Spilled frames after the
        # reset are uncommitted, so only the checkpointed base can be used.
        require(data[18:20] == b"\x02\x02" and len(data) == pages * page
                and struct.unpack_from(">I", data, 28)[0] == pages
                and data[24:28] == data[92:96])
        return bytearray(data)
    image = bytearray(data[:pages * page])
    image.extend(bytes(pages * page - len(image)))
    for offset in range(32, 32 + frames * (page + 24), page + 24):
        number, size = struct.unpack_from(">II", wal, offset)
        block = wal[offset+24:offset+24+page]
        state = checksum(block, *checksum(wal[offset:offset+8], *state))
        require(number and wal[offset+8:offset+16] == wal[16:24]
                and state == struct.unpack_from(">II", wal, offset+16))
        if number <= pages:
            image[(number-1)*page:number*page] = block
    require(size == pages and state == (first, second))
    return image


def _files(path, *, private=True):
    result = {}
    for suffix in ("", "-wal", "-shm", "-journal"):
        entry = Path(str(path) + suffix)
        try:
            info = entry.lstat()
        except FileNotFoundError:
            if not suffix:
                raise ValueError("registry unavailable")
            continue
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or info.st_mode & (0o077 if private else 0o022) or suffix == "-journal"):
            raise ValueError("unsafe or recovering registry")
        result[suffix] = (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size)
    return result


@dataclass(frozen=True)
class _View:
    root: Path
    db: sqlite3.Connection
    _storage: dict
    profile: str

    check_storage = Registry.check_storage
    projection_enabled = Registry.projection_enabled
    _other_registries = Registry._other_registries
    peer_conflict = Registry.peer_conflict

    @property
    def home(self):
        return self.root.parent.parent

    @property
    def path(self):
        return self.root / "registry.sqlite3"


@contextmanager
def readonly(home, profile):
    """Never initialize, migrate, chmod, lock or create SQLite sidecars."""
    validate_profile(profile)
    home = home.expanduser().absolute()
    if ".." in home.parts or any(p.is_symlink() and p not in (Path("/tmp"), Path("/var"))
                                for p in home.parents):
        raise ValueError("unsafe registry path")
    root = home / profile / "registry"
    storage = {}
    for directory in (home, root.parent, root):
        if not directory.exists():
            raise ValueError("registry unavailable")
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("unsafe registry directory")
        storage[directory] = info
    with _snapshot(root / "registry.sqlite3", private=True) as db:
        if (db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION
                or db.execute("SELECT profile FROM metadata").fetchall() != [(profile,)]):
            raise ValueError("registry schema or profile mismatch")
        db.row_factory = sqlite3.Row
        view = _View(root, db, storage, profile)
        view.check_storage()
        yield view
        view.check_storage()


# Closing any raw file descriptor can release this process's SQLite POSIX
# locks on the same inode. Keep all three opens and closes in one isolated
# interpreter. Only a directory descriptor and private pipes cross the boundary.
_READ_WAL = """
import json, os, stat, sys
directory, name, private, files = json.load(sys.stdin)
for suffix in ("", "-wal", "-shm"):
    fd = os.open(name + suffix, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or info.st_mode & (0o077 if private else 0o022)
                or [info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size] != files[suffix]):
            sys.exit(1)
        remaining = info.st_size
        while remaining:
            block = stream.read(min(remaining, 1024 * 1024))
            if not block:
                sys.exit(1)
            sys.stdout.buffer.write(block)
            remaining -= len(block)
"""


class _SnapshotChanged(ValueError):
    """The same registry changed during a snapshot read."""


def _check_snapshot(path, files, private):
    current = _files(path, private=private)
    if current[""][:2] != files[""][:2]:
        raise ValueError("registry changed, retry next")
    if current != files:
        raise _SnapshotChanged("registry changed, retry next")


def _read_wal(path, files, private):
    from .artifacts import _directory

    with _directory(path.parent, ()) as directory:
        result = subprocess.run(
            [sys.executable, "-I", "-S", "-B", "-c", _READ_WAL], pass_fds=(directory,),
            input=json.dumps([directory, path.name, private, files]).encode(),
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    base, log, index = (files[suffix][-1] for suffix in ("", "-wal", "-shm"))
    if result.returncode or len(result.stdout) != base + log + index:
        _check_snapshot(path, files, private)
        raise ValueError("registry changed, retry next")
    return _wal_image(result.stdout[:base], result.stdout[base:base+log], result.stdout[base+log:])


@contextmanager
def _snapshot(path, *, private):
    """Read a stable SQLite image without creating sidecars or updating WAL reader marks."""
    files = _files(path, private=private)
    active = files.get("-wal", (0,))[-1] > 0
    uri = ":memory:" if active else path.as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        if active:
            if "-shm" not in files or not hasattr(db, "deserialize"):
                _check_snapshot(path, files, private)
                raise ValueError("live registry snapshot unavailable")
            image = _read_wal(path, files, private)
            # SQLite deserialize only accepts rollback-format images.
            image[18:20] = b"\x01\x01"
            db.deserialize(image)
            del image
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("BEGIN")
        yield db
        _check_snapshot(path, files, private)


def occupancy(measurement, session, window, now, compaction=None, *, model=None):
    unknown = dict(percent=None, guidance="checkpoint_at_milestones")
    expected_model = model or t3._ASTRA[1]
    if (not isinstance(measurement, dict) or not session or type(window) is not int or window <= 0
            or set(measurement) != {"source", "consent", "session", "model", "window", "used", "at"}
            or measurement["source"] != "t3" or measurement["consent"] is not True
            or measurement["session"] != session or measurement["model"] != expected_model
            or type(measurement["window"]) is not int or measurement["window"] != window
            or type(measurement["used"]) is not int or not 0 <= measurement["used"] <= window < 2**63
            or type(measurement["at"]) not in (int, float) or not 0 <= measurement["at"] <= now
            or not math.isfinite(measurement["at"]) or now - measurement["at"] > 60):
        return unknown
    used = measurement["used"]
    percent = 100 * used // window
    pct_guidance = next((msg for n, msg in _THRESHOLDS if percent >= n), "continue")
    result = dict(percent=percent, guidance=pct_guidance)
    if isinstance(compaction, dict):
        soft, hard = compaction.get("target"), compaction.get("hard")
        if type(soft) is int and type(hard) is int and 0 < soft < hard:
            token_levels = ((hard, "checkpoint_before_compaction"), (int(hard * 0.90), "checkpoint_now"),
                            (soft, "prepare_checkpoint"), (int(soft * 0.80), "summarize_progress"))
            tok_guidance = next((msg for n, msg in token_levels if used >= n), "continue")
            order = ("continue", "summarize_progress", "prepare_checkpoint",
                     "checkpoint_now", "checkpoint_before_compaction")
            result["guidance"] = max((pct_guidance, tok_guidance), key=order.index)
            result["compact_target"] = soft
            result["compact_hard"] = hard
            if isinstance(compaction.get("priceCliff"), int):
                result["price_cliff"] = compaction["priceCliff"]
    return result


def _budget(db, task, limits, now, balance):
    count = budgets.agent_count(db, task["id"])
    parallel = len(active_slots(db, task["id"]))
    seconds = budgets.time_left(task["created_at"], limits["max_seconds"], now)
    return dict(agents=max(0, limits["max_agents"]-count), parallel=max(0, limits["max_parallel"]-parallel),
                max_retries=limits["max_retries"],
                seconds=None if seconds is None else math.ceil(seconds),
                usage={name: entry["remaining"] for name, entry in balance.items()},
                unknown=[name for name, entry in balance.items() if entry["unknown"]],
                limited=[name for name, entry in balance.items() if entry["limit"] is not None])


_BRIEFS = {
    "implementer": "Complete this item within the listed files and report changes, checks and blockers.",
    "fixer": "Repair the confirmed defects in this item within the listed files and report regression checks.",
    "bootstrap": "Identify missing mandatory checks and propose a safe verification baseline.",
    **review_packet.OBJECTIVES,
}


def _dispatch(registry, row, result, step, role, before, **fields):
    db = registry.db
    budget = result["remaining"]
    item = fields.get("item_id")
    prior, lens, attempts = dispatch.attempt_history(db, row, step["id"], role, item, before,
                                                    lens=fields.get("lens"), plan=fields.get("plan_id"))
    details = dict(before=before, scope=fields.get("files", []), lens=lens, plan_id=fields.get("plan_id"))
    if role in review_packet.OBJECTIVES and "review_context_v1" in before:
        missing = review_packet.amendment(db, prior, before, lens)
        packet_hint = dict(mode="packet-only", tools=[], missing=missing,
                           max_bytes=review_packet.MAX_BYTES if missing else review_packet.INITIAL_BYTES)
        redacted = review_packet.redaction_gaps(db, prior, before, lens)
        if redacted:
            packet_hint["redaction_gaps"] = redacted
        fields["review_packet_v1"] = packet_hint
        requirements = life.requirements(registry, row["task_id"])
        retry, _ = budgets.review_retry(db, requirements, role, prior, details, attempts)
    else:
        retry = None
    if retry is None:
        budget["retries"] = max(0, budget["max_retries"] - max(0, attempts-1))
        if not budgets.retry_allowed(attempts, budget["max_retries"]):
            return "checkpoint_budget_exhausted"
    else:
        result["review_retry"] = dict(retry, role=role, lens=lens, missing=missing)
        budget["max_retries"] = requirements["review_retries_v1"]["aggregate"]
        left = retry["remaining"].get(retry.get("cause"))
        remaining = [n for n in (left, retry["aggregate"]) if n is not None]
        budget["retries"] = min(remaining) if remaining else None
        if not retry["allowed"]:
            return "checkpoint_budget_exhausted"
    if not budgets.available(min(budget["agents"], budget["parallel"]), budget["seconds"]):
        return "checkpoint_budget_exhausted"
    for key in budget["limited"]:
        blocker = budgets.token_blocker(budget["usage"][key])
        if blocker == "unknown":
            return "refresh-usage"
        if blocker:
            return "checkpoint_budget_exhausted"
    if retry is not None and retry.get("strategy"):
        return "inspect_retry_inputs"
    if retry is None and attempts:
        try:
            budgets.backoff(db, step["id"], role, item, details, None)
        except ValueError:
            return "inspect_retry_inputs"
    result["brief"] = dict(role=role, access="scoped-write" if role in dispatch.WRITERS else "read-only",
                           step=step["name"], attempt=attempts+1, objective=_BRIEFS[role], **fields)
    return "dispatch"


def _action(registry, row, result, now, source, review):
    db, task_id = registry.db, row["task_id"]
    life._reservations(db, row)
    try:
        recovery._verify_plan(registry, row)
    except ValueError:
        return "restore_recorded_plan"
    if row["run_status"] in ("running", "awaiting_bind") and row["expires_at"] <= now:
        return "confirm_owner_stopped"
    permission = db.execute("""SELECT request_id,t3_task_id FROM agents WHERE task_id=?
        AND status IN ('dispatch_pending','running') AND json_extract(details,'$.review_permission_v1') IS NOT NULL
        AND json_extract(details,'$.cancel_requested_v1') IS NULL ORDER BY rowid LIMIT 1""", (task_id,)).fetchone()
    if permission:
        result.update(request_id=permission["request_id"], taskId=permission["t3_task_id"])
        return "task_cancel"
    execution = result["execution"]
    group = execution["group"]
    if group and group["state"] == "ambiguous":
        result["request_id"] = next(k for k, state in group["submissions"].items() if state == "ambiguous")
        return "reconcile"
    if group and group["state"] in ("reserved", "running") and row["run_status"] == "running":
        for request, state in group["submissions"].items():
            if state == "unsent" and group["run_id"] == row["run_id"]:
                result.update(group_id=group["group_id"], request_id=request)
                return "begin-submission"
    if job := recovery.unresolved(db, task_id).fetchone():
        result["request_id"] = job["request_id"]
        return "reconcile"
    if check := recovery._running_checks(db, task_id).fetchone():
        result["verification_id"] = check["verification_id"]
        return "confirm_check_stopped"
    paused = row["run_status"] in ("paused", "handoff")
    if not row["workspace"]:
        return "resume" if paused else "verify_and_bind_worktree"
    tree = []
    try:
        current = life.bound_proof(row, tree=tree)
    except ValueError:
        return "restore_recorded_workspace"
    pending = integration.pending(db, task_id, current) if group else None
    if pending:
        result.update(group_id=pending["group_id"], integration=pending)
        if pending["state"] == "intermediate":
            return "inspect_integration"
    if current["fingerprint"] != row["workspace"]["fingerprint"] and not (
            pending and pending["state"] == "applied" and not paused):
        return "reconcile_changes"
    if paused:
        return "resume"
    if job := recovery._pending_results(db, task_id).fetchone():
        result["request_id"] = job["request_id"]
        if outcome := review_packet.outcome(db, dict(job, task_id=task_id)):
            result["coverage"]["incomplete_review"] = outcome
        return recovery._result_action(registry, task_id, job, source)
    if pending:
        return "integrate"
    if finding := db.execute("""SELECT id,status FROM findings WHERE task_id=?
            AND status IN ('open','confirmed') ORDER BY status='open' DESC,rowid LIMIT 1""", (task_id,)).fetchone():
        result["finding_id"] = finding["id"]
        return "verdict" if finding["status"] == "open" else "resolve_confirmed_finding"
    history, order = workflow._steps(db, task_id, row["mode"])
    active = history[-1] if history and history[-1]["status"] == "in_progress" else None
    if not active and (len(history) == len(order) or history and history[-1]["status"] != "done"):
        raise ValueError("inconsistent step history")
    name = active["name"] if active else order[len(history)]
    result["step"] = name
    if not active and name == "3" and not row["plan_path"]:
        return "plan"
    if name == "4" and row["mode"] != "quick":
        if not row["plan_path"]:
            return "plan"
        try:
            workflow._approved_plan(registry, row)
            if row["mode"] == "eval":
                workflow._decision(db, task_id, "disposable", ("confirmed",))
        except ValueError:
            return "confirm_disposable" if row["mode"] == "eval" else "approve_current_plan"
    if not active and name not in workflow.REVIEWS + workflow.HANDOFF:
        if name == "4":
            workflow._pending_items(db, task_id, workflow._initial_items(registry, row))
        return "start"
    if name == "2" and not row["plan_path"]:
        return "plan"
    if name == "4":
        batch.accepted_positions(db.execute("SELECT position,status,accepted_at FROM work_items WHERE task_id=?",
                                            (task_id,)))
    if name == "4" and result["incomplete"]:
        ready = dispatch.ready(registry, task_id, tree)
        if not ready:
            return "inspect_batch"
        item = next((i for i in ready if i["role"] == "fixer" and i["status"] == "retry"), ready[0])
        if item["status"] not in ("pending", "completed", "retry"):
            return "inspect_batch"
        if item["status"] != "completed":
            if row["mode"] != "quick" or item["status"] != "pending":
                if not item["files"]:
                    return "confirm_writer_scope"
                action = _dispatch(registry, row, result, active, item["role"], tree,
                                   item_id=item["item_id"], files=item["files"])
                if (action == "dispatch" and item["role"] == "implementer"
                        and row["mode"] != "quick" and life.requirements(registry, task_id).get("execution")):
                    result["brief"]["command"] = "preview-group"
                    return "preview-group"
                return action
            if not db.execute("SELECT 1 FROM verifications WHERE task_id=?", (task_id,)).fetchone():
                return "inspect_quick_fix"
    proof = None
    if name != "-1":
        proof = verification._capture(registry, task_id, lambda _: current)[0]
        try:
            key = verification.require_green(registry, proof)
        except ValueError:
            return "verify"
        result["coverage"]["verification_id"] = key
        artifact = db.execute("SELECT artifact_id FROM verifications WHERE id=?", (key,)).fetchone()[0]
        criteria = json.loads(read_artifact(registry, artifact))["acceptance"]["criteria"]
        result["coverage"]["unverified"] = [c["id"] for c in criteria if c["status"] != "verified"]
        workflow.require_findings(db, task_id, proof)
        accepting = name == "4" and result["incomplete"] and item["status"] == "completed"
        grouped = accepting and group and group["state"] in ("settled", "integrated")
        positions = group["positions"] if grouped else [item["number"]] if accepting else []
        if (name == "4" or name == order[-1]) and any(
                c["critical"] and c["status"] != "verified" and
                (name != "4" or not result["incomplete"] or c["item"] is None or c["item"] in positions)
                for c in criteria):
            return "resolve_acceptance"
        if grouped:
            usage.require_routes(registry, task_id, source=source)
            result["group_id"] = group["group_id"]
            return "accept-group"
    if name == "4" and result["incomplete"] and item["status"] == "completed":
        usage.require_routes(registry, task_id, item_id=item["item_id"], source=source)
        result["item_id"] = item["item_id"]
        return "accept"
    if name == "4" and not result["incomplete"]:
        try:
            workflow.require_accepted(db, task_id, proof)
        except ValueError:
            return "restore_parent_accepted_tree"
    if name in workflow.HANDOFF:
        try:
            workflow._handoff(db, row, history, workflow._implementation(Path(row["path"]), proof, tree),
                              entering={} if not active and name == "9" else None)
        except ValueError:
            return "inspect_handoff_approval"
    if not active:
        return "start"
    if name in workflow.REVIEWS:
        try:
            verification.require_index(registry, active, proof)
        except ValueError:
            return "review-index"
    if name in workflow.REVIEWS + ("3", "-1"):
        required = ([f"plan-review/{lens}" for lens in dispatch.PLAN_LENSES]
                    if name == "3" else dispatch.ROLES[name])
        inputs = dispatch.review_inputs(registry, row, current)
        reused, eligible = [], []
        credited = [] if review is not None else None
        done = workflow.review_coverage(registry, row, active, inputs, source=source, reused=reused,
                                        eligible=eligible, credited=credited)
        if review is not None:
            review.update(before=inputs, done=done, carried=reused, eligible=eligible, credited=credited)
        missing = [role for role in required if role not in done]
        result["coverage"].update(reviewed=sorted(done), carried=reused, missing=missing)
        if name == "5" and result["review_policy"]["level"] == "adaptive":
            result["coverage"].update(eligible_carries=eligible,
                                      fresh_required=[role for role in missing if role not in eligible])
        if missing:
            role, _, lens = missing[0].partition("/")
            fields = dict(lens=lens, plan_id=proof["plan_id"]) if lens else {}
            if name in workflow.REVIEWS:
                fields["index_id"] = json.loads(active["details"])["index"]["artifact_id"]
            return _dispatch(registry, row, result, active, role, inputs, **fields)
        if name == "3":
            try:
                workflow._approved_plan(registry, row)
                if inputs["config"] != proof["config"]:
                    raise ValueError("changed review inputs")
                workflow.require_plan_approval_order(registry.db, row["task_id"], active["id"])
            except ValueError:
                return "approve_current_plan"
    if name == "10":
        if workflow._event_id(db, task_id, "check_started", "verification_id", key) <= workflow._event_id(
                db, task_id, "step_started", "step_id", active["id"]):
            return "verify"
        try:
            workflow._draft(registry, active, proof, key)
        except ValueError:
            return "draft"
    if name == "4" or name == order[-1]:
        usage.require_routes(registry, task_id, source=source)
    return "finish"


def next_action(registry, task_id, *, view="normal", context=None, window=None, review=None):
    if view not in VIEWS:
        raise ValueError("invalid guidance view")
    db, now = registry.db, time.time()
    task = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not task:
        raise ValueError("unknown task")
    details = json.loads(task["details"])
    items = db.execute("""SELECT id,position,status,attempt FROM work_items WHERE task_id=?
        AND accepted_at IS NULL AND status!='accepted' ORDER BY position""", (task_id,)).fetchall()
    limits = life.budget_limits(details.get("budgets", {}))
    source = usage.observations(registry, task_id)
    balance = budgets.balance(db, task_id, source=source)
    result = dict(task_id=task_id, mode=task["mode"], status=task["status"], stalled=False,
                  step=None, next_action=None, brief=None, coverage={}, incomplete=len(items),
                  remaining=_budget(db, task, limits, now, balance), context=occupancy(None, None, None, now))
    if task["status"] in ("completed", "abandoned"):
        return result
    row = life.state(db, task_id)
    sessions = db.execute("SELECT thread_id FROM sessions WHERE run_id=? AND status='running'",
                          (row["run_id"],)).fetchall()
    session = sessions[0][0] if len(sessions) == 1 and row["expires_at"] > now else None
    compaction = routing.global_compaction(registry.profile) if registry.home == default_home().resolve() else None
    parent_model = details.get("routing_v1", {}).get("parent", {}).get("model")
    result["context"] = occupancy(context, session, window, now, compaction=compaction, model=parent_model)
    result["stalled"] = row["run_status"] in ("running", "awaiting_bind") and row["expires_at"] <= now
    try:
        result["review_policy"] = reviews.selected(registry, row) or {"level": "strict"}
        result["execution"] = analytics.execution(registry, task_id)
        result["next_action"] = _action(registry, row, result, now, source, review)
    except (ValueError, OSError) as exc:
        result.update(next_action="inspect_blocker", stalled=True)
        if view == "diagnostic":
            result["blocker"] = str(exc)[:256]
    result["stalled"] |= result["next_action"] in (
        "checkpoint_budget_exhausted", "refresh-usage", "restore_recorded_workspace",
        "restore_recorded_plan", "restore_parent_accepted_tree", "reconcile_changes", "inspect_retry_inputs")
    note = db.execute("""SELECT details FROM checkpoints WHERE task_id=? AND status IN
                      ('checkpoint','pre_compaction') ORDER BY rowid DESC LIMIT 1""", (task_id,)).fetchone()
    result["continuation"] = dict(goal=row["title"][:240], step=result["step"],
                                  checkpoint=json.loads(note[0]).get("note", "")[:240] if note else None,
                                  remaining_items=len(items), next_action=result["next_action"])
    if view != "compact":
        result.update(items=[dict(item) for item in items[:12]], fixes=workflow.fix_groups(db, task_id)[:12])
    if view == "diagnostic":
        result.update(balance=balance, generation=row["generation"], run_id=row["run_id"],
                      journal=[r[0] for r in db.execute(
                          "SELECT kind FROM events WHERE task_id=? ORDER BY id DESC LIMIT 12", (task_id,))])
    return redact(result)
