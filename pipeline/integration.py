"""Preflight isolated patches, journal one parent write and resume at its exact boundary."""
import json
from pathlib import Path
import stat
import subprocess
from tempfile import TemporaryDirectory

from . import dispatch, execution, lifecycle as life, patches, routing, settings, usage, verification, workspace
from .privacy import safe_json, unique_fields
from .registry import active_slots


_INTENT = "integration_intent_v1"
_DONE = "integration_finished_v1"
_REJECTED = "integration_rejected_v1"


def _event(db, task, kind, group_id):
    rows = db.execute("""SELECT details FROM events WHERE task_id=? AND kind=?
                         AND json_extract(details,'$.group_id')=?""", (task, kind, group_id)).fetchall()
    if len(rows) > 1:
        raise ValueError("ambiguous integration journal")
    return json.loads(rows[0][0], object_pairs_hook=unique_fields) if rows else None


def result(db, task, group_id):
    intent = _event(db, task, _INTENT, group_id)
    done = _event(db, task, _DONE, group_id)
    if (not done or not intent or done["intent_digest"] != settings.layers_digest(intent)
            or done["fingerprint"] != intent["expected"]
            or done["group_result_v1"] != dict(group_id=group_id, delta=intent["delta"])):
        raise ValueError("missing or inconsistent integration result")
    return done


def _index(root):
    return workspace._git(root, "ls-files", "--stage", "-v", "-z")


def _position(current, intent):
    if intent["expected"] == intent["baseline"]["fingerprint"]:
        raise ValueError("invalid integration intent")
    if patches._sha(_index(Path(current["path"]))) == intent["index"]:
        if current["fingerprint"] == intent["expected"]:
            return "applied"
        if current["fingerprint"] == intent["baseline"]["fingerprint"]:
            if "dirty" not in current:  # Read-only guidance starts with a fingerprint-only proof.
                current = workspace.reconcile_workspace(current)
            if not current["dirty"]:
                return "base"
    return "intermediate"


def _latest(db, task):
    entry = db.execute("""SELECT details FROM events WHERE task_id=? AND kind='execution_group_v1'
                          ORDER BY id DESC LIMIT 1""", (task,)).fetchone()
    return json.loads(entry[0]) if entry else None


def pending(db, task, current):
    """Read-only restart guidance. Never infer success from the presence of files."""
    group = _latest(db, task)
    if not group or group["mode"] != "isolated":
        return
    key = group["group_id"]
    if _event(db, task, _DONE, key) or _event(db, task, _REJECTED, key):
        return
    intent = _event(db, task, _INTENT, key)
    if intent:
        return dict(group_id=key, state=_position(current, intent))
    if set(dispatch.submission_state(db, task, key).values()) == {"completed"}:
        return dict(group_id=key, state="preflight", on_preflight_failure="reject-group")


def _git(root, *args, data=None, expected=0):
    try:
        run = subprocess.run(["git", *args], cwd=root, env=workspace.git_environment(),
                             input=data or b"", capture_output=True, timeout=workspace.GIT_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError("isolated Git operation unavailable") from exc
    if run.returncode != expected:
        raise ValueError("isolated patch conflict or unsupported Git operation")
    return run.stdout


def _apply(root, data, *, check=False):
    _git(root, "apply", "--whitespace=nowarn", "-p2", *(["--check"] if check else []), "-", data=data)


def _put(root, name, file):
    if file is not None:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as stream:
            stream.write(file[0])
        path.chmod(file[1])


def _diff(directory, root, files, index):
    """Generate hunks only from the checked net contents, never the child's index."""
    before, after = directory / "before", directory / "after"
    before.mkdir(parents=True)
    after.mkdir()
    changes = []
    for entry in files:
        name = entry["path"]
        original = patches._file(root, name)
        final = entry["after"]
        value = (entry["text"].encode(), final["mode"]) if final else None
        if (patches._description(original) != entry["before"] or patches._description(value) != final
                or (original is None) != (name not in index)):
            raise ValueError("patch content or preimage mismatch")
        if original is None and workspace._git(root, "check-ignore", "--", name, absent=(1,)):
            raise ValueError("ignored patch destination")
        _put(before, name, original)
        _put(after, name, value)
        content = workspace.file_content(final["mode"], bytes.fromhex(final["sha256"])) if final else b"missing"
        meta = index[name][0] if name in index else b""
        changes.append([name, workspace.writer_digest(meta, content)])
    data = _git(directory, "diff", "--no-index", "--binary", "--no-renames", "--no-ext-diff",
                "--no-textconv", "--no-color", "--src-prefix=a/", "--dst-prefix=b/",
                "before", "after", expected=1)
    if not data:
        raise ValueError("empty isolated patch")
    return data, changes


def _base(root, scratch, head, index):
    """Copy regular tracked files and stage metadata into a disposable, independent Git directory."""
    scratch.mkdir()
    algorithm = "sha256" if len(head) == 64 else "sha1"
    _git(scratch, "init", "-q", "--template=", "--object-format=" + algorithm)
    _git(scratch, "update-index", "-z", "--index-info",
         data=workspace._git(root, "ls-files", "--stage", "-z"))
    for path in index:
        _put(scratch, path, patches._file(root, path))


def _replay_patch(registry, task, parent, evidence, member, ref, binding):
    """Only a missing checkout root can be replaced by its journaled evidence."""
    start, patch = patches._checked_pair(registry, task, **ref)
    if (start["parent"] != parent or start["binding"] != binding
            or start["scope"] != patches._scope(member["files"])
            or start["only"] != evidence["only"] or start["config"] != evidence["config"]
            or any(start["child"][k] != binding[k] for k in ("path", "branch"))):
        raise ValueError("changed isolated patch binding")
    root = Path(binding["path"])
    try:
        root.lstat()
    except FileNotFoundError:
        if root.resolve() != root:
            raise ValueError("changed isolated checkout path")
        if patches._config(registry, task, start["only"])["digest"] != start["config"]:
            raise ValueError("patch check configuration changed")
    else:
        patches._check_live(registry, task, start, patch)
    return patch


def _preflight(registry, row, group, refs, *, recorded=None):
    root = Path(row["path"])
    parent = life.inspect_bound(row)
    if patches.clean_base(parent) != group["baseline"]:
        raise ValueError("isolated base drift")
    index = patches._index(root)
    registry.check_storage()
    protected = settings.protected_paths(registry, row)
    checked, digests = [], []
    for member, (ref, binding) in zip(group["members"], refs, strict=True):
        if recorded is None:
            patch = patches.read_patch(registry, row["task_id"], **ref)
        else:
            patch = _replay_patch(registry, row["task_id"], parent, group["worktree"], member, ref, binding)
        checked.append((member, patch))
        digests.append([ref, settings.layers_digest(patch)])
    patch_digest = settings.layers_digest(digests)
    if recorded is not None and recorded.get("patches") != patch_digest:
        raise ValueError("changed integration intent")
    with TemporaryDirectory(dir=registry.root) as tmp:
        scratch = Path(tmp) / "base"
        _base(root, scratch, parent["head"], index)
        before, after = [], []
        args = scratch, parent["head"], parent["branch"]
        if workspace._fingerprint(*args, before)[0] != parent["fingerprint"]:
            raise ValueError("temporary base mismatch")
        operations, delta = [], []
        modes = {}
        for member, patch in checked:
            names = [f["path"] for f in patch["files"]]
            if not names or not set(names) <= set(member["files"]):
                raise ValueError("patch outside reserved scope")
            execution.protect([dict(files=names)], protected)
            data, changes = _diff(Path(tmp) / str(member["number"]), root, patch["files"], index)
            _apply(scratch, data, check=True)
            operations.append(data)
            delta.extend(changes)
            modes.update((f["path"], f["after"]["mode"]) for f in patch["files"] if f["after"])
        patches._scope([path for path, _ in delta])
        data = b"".join(operations)
        _apply(scratch, data)
        # Git patches carry the executable bit, but file creation also reflects the CLI's umask.
        for name, mode in modes.items():
            try:
                actual = stat.S_IMODE((scratch / name).lstat().st_mode)
            except FileNotFoundError as exc:
                raise ValueError("unexpected integrated tree or index") from exc
            if actual != mode:
                raise ValueError(f"isolated integration permission mode mismatch (child {mode:04o}, "
                                 f"scratch {actual:04o}). Check the CLI umask. Keep private output settings "
                                 "separate and retry in the original checkout environment without changing permissions.")
        expected = workspace._fingerprint(*args, after)[0]
        if execution.delta(before, after) != sorted(delta) or _index(scratch) != _index(root):
            raise ValueError("unexpected integrated tree or index")
    _apply(root, data, check=True)
    intent = dict(group_id=group["group_id"], baseline=group["baseline"], expected=expected,
                  index=patches._sha(_index(root)), delta=sorted(delta), patches=patch_digest,
                  operation=patches._sha(data), config=group["worktree"]["config"])
    return intent, data


def _checkout_binding(db, group, job, details, ref):
    """Match the start artifact to the original running receipt and the settled native job."""
    launches = db.execute("""SELECT details FROM events WHERE task_id=? AND kind='agent_result'
                           AND json_extract(details,'$.request_id')=? AND json_extract(details,'$.status')='running'""",
                          (job["task_id"], job["request_id"])).fetchall()
    pinned = details.get("patch_start_v1")
    if (len(launches) != 1 or not isinstance(pinned, dict)
            or json.loads(launches[0][0], object_pairs_hook=unique_fields).get("patch_start_v1") != pinned
            or pinned.get("start_id") != ref["start_id"]):
        raise ValueError("missing or inconsistent isolated checkout binding")
    binding = pinned.get("binding")
    if (not isinstance(binding, dict) or binding.get("parent") != group["worktree"]["parent"]["threadId"]
            or any(binding.get(k) != job[field] for k, field in
                   (("task", "t3_task_id"), ("thread", "thread_id"), ("run", "t3_run_id")))):
        raise ValueError("changed isolated checkout binding")
    return binding


def _closed_members(registry, row, group):
    """Bind the settled reservation and its receipts without authorizing a parent write."""
    from . import workflow

    db, task = registry.db, row["task_id"]
    dispatch.require_idle(db, task)
    verification.no_check(db, row["run_id"])
    step = dispatch.active(db, task)
    requirements = life.requirements(registry, task)
    if (group["mode"] != "isolated" or step["name"] != "4" or step["id"] != group["step_id"]
            or requirements["execution"] != group["policy"] or group["plan_id"] != dispatch.plan_id(registry, row)
            or group["plan_digest"] != patches._sha(workflow._approved_plan(registry, row).encode())):
        raise ValueError("stale isolated group")
    members = group["members"]
    execution.isolated_order(members)
    pending_write = not _event(db, task, _DONE, group["group_id"])
    if pending_write and group != _latest(db, task):
        raise ValueError("stale isolated group")
    refs = []
    for member in members:
        job, details = dispatch._job(db, task, member["request_id"])
        routing.validate_job(db, job, details, requirements["routing_v1"])
        receipt = dispatch.group_completion(db, job, details)
        ref = receipt.get("individual_patch_v1")
        item = db.execute("""SELECT attempt FROM work_items WHERE task_id=? AND step_id=? AND id=? AND position=?
                           AND accepted_at IS NULL AND status='completed'""",
                          (task, group["step_id"], member["item_id"], member["number"])).fetchone()
        if (not isinstance(ref, dict) or ref.keys() != {"request_id", "start_id", "artifact_id"}
                or details.get("individual_patch_v1") != ref or details.get("problems") != []
                or ref["request_id"] != job["request_id"] or receipt["status"] != "completed"
                or receipt.get("agent_id") != job["id"] or details.get("result") != "completed"
                or job["id"] != member["agent_id"] or job["status"] != "completed"
                or job["role"] != "implementer" or job["run_id"] != group["run_id"]
                or job["generation"] != group["generation"] or job["attempt"] != member["attempt"]
                or job["work_item_id"] != member["item_id"] or details["scope"] != member["files"]
                or details.get("writer_group") != group["group_id"]
                or details.get("execution_group_v1") != group["group_id"]
                or details["launch"]["isolation"] != "worktree" or not item):
            raise ValueError("missing or inconsistent isolated evidence")
        if pending_write and item["attempt"] != member["attempt"]:
            raise ValueError("stale isolated writer attempt")
        refs.append((ref, _checkout_binding(db, group, job, details, ref)))
    return refs


def _members(registry, row, group):
    refs = _closed_members(registry, row, group)
    config = settings.checked_config(registry, row)
    if config["digest"] != group["worktree"]["config"]:
        raise ValueError("stale isolated group")
    usage.require_routes(registry, row["task_id"])
    execution.protect(group["members"], settings.resolved_protected_paths(Path(row["path"]), config))
    return refs


def reject_group(registry, task_id, owner, generation, *, group_id, reason):
    """Retire a settled isolated group before intent. Never touch either checkout."""
    row = life.state(registry.db, task_id)
    life._check_owner(row, owner, generation)
    event = dict(group_id=group_id, reason=life._text(reason), request_ids=[])
    with life._live(registry, row) as db:
        group = execution.group(db, task_id, group_id)
        if (group != _latest(db, task_id) or group["task_id"] != task_id or group["mode"] != "isolated"
                or active_slots(db, task_id) or db.execute("""SELECT 1 FROM events WHERE task_id=?
                    AND json_extract(details,'$.group_id')=? AND kind IN (?,?,?,'accepted','group_decision_v1')""",
                    (task_id, group_id, _INTENT, _DONE, _REJECTED)).fetchone()):
            raise ValueError("expected latest settled isolated group before integration intent")
        _closed_members(registry, row, group)
        writers = db.execute("""SELECT * FROM agents WHERE task_id=? AND
            (json_extract(details,'$.writer_group')=? OR json_extract(details,'$.execution_group_v1')=?)""",
            (task_id, group_id, group_id)).fetchall()
        by_id = {job["id"]: job for job in writers}
        if by_id.keys() != {m["agent_id"] for m in group["members"]}:
            raise ValueError("changed isolated group membership")
        if patches.clean_base(life.inspect_bound(row)) != group["baseline"]:
            raise ValueError("isolated base drift before rejection")
        for member in group["members"]:
            job = by_id[member["agent_id"]]
            retry = db.execute("""UPDATE work_items SET status='retry' WHERE task_id=? AND step_id=?
                               AND id=? AND attempt=? AND status='completed' AND accepted_at IS NULL""",
                               (task_id, group["step_id"], member["item_id"], member["attempt"]))
            if not retry.rowcount:
                raise ValueError("stale isolated writer attempt")
            details = json.loads(job["details"])
            details["disposition"] = dict(request_id=job["request_id"], group_id=group_id, reason=event["reason"])
            details["problems"].append("isolated group rejected")
            db.execute("UPDATE agents SET status='failed',details=? WHERE id=?", (safe_json(details), job["id"]))
            event["request_ids"].append(job["request_id"])
        verification.invalidate(db, task_id)
        life._record(registry, db, row, _REJECTED, event)
    return event


def integrate(registry, task_id, owner, generation, *, group_id):
    """Apply once, including across takeover, then run the ordinary full parent gate.

    Acceptance remains a separate parent decision. A scoped fixer uses normal
    dispatch and verification after a failed gate, never a second application.
    """
    db = registry.db
    row = life.state(db, task_id)
    life._check_owner(row, owner, generation)
    group = execution.group(db, task_id, group_id)
    refs = _members(registry, row, group)
    if not _event(db, task_id, _DONE, group_id):
        intent = _event(db, task_id, _INTENT, group_id)
        position = _position(life.inspect_bound(row), intent) if intent else "base"
        if position == "intermediate":
            raise ValueError("intermediate integration state requires inspection")
        data = None
        if position == "base":
            fresh, data = _preflight(registry, row, group, refs, recorded=intent)
            if intent and settings.layers_digest(intent) != settings.layers_digest(fresh):
                raise ValueError("changed integration intent")
            if not intent:
                intent = fresh
                with life._live(registry, row) as db:
                    if _event(db, task_id, _REJECTED, group_id):
                        raise ValueError("isolated group already rejected")
                    if patches.clean_base(life.inspect_bound(row)) != intent["baseline"]:
                        raise ValueError("isolated base drift before intent")
                    verification.invalidate(db, task_id)
                    life._record(registry, db, row, _INTENT, intent)
                row = life.state(db, task_id)
                life._check_owner(row, owner, generation)
        with life._live(registry, row) as db:
            if (_event(db, task_id, _INTENT, group_id) != intent or _event(db, task_id, _DONE, group_id)
                    or _event(db, task_id, _REJECTED, group_id) or group != execution.group(db, task_id, group_id)
                    or refs != _members(registry, row, group)):
                raise ValueError("stale integration intent")
            current = life.inspect_bound(row)
            if _position(current, intent) != position:
                raise ValueError("integration tree changed before write")
            if position == "base":
                if patches.clean_base(current) != intent["baseline"]:
                    raise ValueError("isolated base drift before write")
                registry.check_fence(life.fence_for(row))
                _apply(Path(row["path"]), data)
                current = life.inspect_bound(row)
            if _position(current, intent) != "applied":
                raise ValueError("unexpected parent tree after integration, inspect partial changes")
            event = dict(group_id=group_id, status="completed", fingerprint=current["fingerprint"],
                         intent_digest=settings.layers_digest(intent),
                         group_result_v1=dict(group_id=group_id, delta=intent["delta"]))
            life._record(registry, db, row, _DONE, event, current)
    result(db, task_id, group_id)
    return verification.verify(registry, task_id, owner, generation)
