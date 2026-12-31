"""Private individual patches for parent-verified T3 checkouts.

The parent supplies a reservation's request, scope and baseline, native metadata
and authorized check names. Pin the checkout while the child is still clean.
Capture after settlement. Read again immediately before integration. None of
these operations applies changes or marks a job accepted.
"""
import hashlib
import json
import os
from pathlib import Path
import stat
import unicodedata

from . import artifacts, batch, checks, execution, lifecycle, policy, settings, t3, workspace
from .privacy import redact, safe_json, unique_fields


_START = "patch_start_v1"
_PATCH = "individual_patch_v1"


class PatchChecksFailed(ValueError):
    """Individual verification failed on the unchanged patch."""


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _binding(host):
    """Consume only typed fields copied by the parent, never child output."""
    try:
        status, thread = host["status"], host["thread"]
        fields = dict(parent=host["parent_thread_id"], task=status["taskId"],
                      thread=status["childThreadId"], run=status["childRunId"],
                      path=thread["worktreePath"], branch=thread["branch"])
        if (not all(isinstance(v, str) and v.strip() == v and v and v.isprintable()
                    for v in fields.values())
                or fields["thread"] == fields["parent"]
                or thread["threadId"] != fields["thread"]
                or thread["parentThreadId"] != fields["parent"]
                or thread["relationshipToParent"] != "subagent"
                or thread["latestRunId"] != fields["run"]
                or host["recent_runs"][0]["runId"] != fields["run"]
                or redact(fields) != fields):
            raise ValueError("mismatched native checkout binding")
        return fields
    except (KeyError, IndexError, TypeError) as exc:
        raise ValueError("missing native checkout binding") from exc


def _scope(paths):
    if not isinstance(paths, (list, tuple)) or not paths:
        raise ValueError("missing file scope")
    for name in paths:
        if not isinstance(name, str) or not name.isprintable() or "\\" in name:
            raise ValueError("invalid file scope")
        artifacts._source_path(name)
    # Normalize before folding too. Folding a combining mark can otherwise
    # change its order relative to an accent in a canonically equivalent path.
    if batch._conflict((unicodedata.normalize("NFC", name) for name in paths), set()):
        raise ValueError("ambiguous file scope")
    return sorted(paths)


def _native(parent_id, status, checkout):
    projected = t3.checkout(checkout)
    thread, runs = projected["thread"], projected["recentRuns"]
    host = dict(parent_thread_id=parent_id, status=status, thread=thread, recent_runs=runs)
    binding = _binding(host)
    if (any(status.get(k) not in (None, status["childRunId"]) for k in t3.RUN_IDS)
            or thread.get("runtimeMode", "auto") != "auto"
            or thread.get("interactionMode", "default") != "default"
            or status.get("status") == "completed" and runs[0].get("status") != "completed"):
        raise ValueError("contradictory native thread evidence")
    return host, binding


def confirmation(registry, row, capabilities, current, evidence):
    """Require an actual readable, settled native probe at this same clean base."""
    if (not isinstance(evidence, dict) or evidence.get("head") != current["head"]
            or evidence.keys() - {"head", "source", "parent", "project", "probe", "only"}):
        raise ValueError("invalid or stale worktree evidence")
    source = lifecycle._label(evidence.get("source"), "worktree evidence source")
    sessions = registry.db.execute("""SELECT thread_id,environment_id FROM sessions
        WHERE task_id=? AND run_id=? AND owner=? AND generation=?""",
        (row["task_id"], row["run_id"], row["owner"], row["generation"])).fetchall()
    parent = capabilities.get("parentThreadId")
    # Old offline planning clients can still inspect a reservation. Such a
    # reservation cannot be submitted or supply patch evidence.
    if (len(sessions) == 1 and sessions[0][0] is None and parent is None
            and evidence.keys() == {"head", "source"}):
        return evidence
    if not parent or len(sessions) != 1 or sessions[0][0] != parent:
        raise ValueError("native parent session mismatch")
    bound = t3.parent_checkout(evidence.get("parent"), evidence.get("project"), parent, current)
    probe = evidence.get("probe")
    if not isinstance(probe, dict):
        raise ValueError("missing native worktree probe")
    status = probe.get("status")
    t3.validate_status(status, "completed")
    environment = sessions[0]["environment_id"]
    if status.get("environmentId", environment) != environment:
        raise ValueError("native probe environment mismatch")
    _, binding = _native(parent, status, probe)
    lifecycle._outside_registry(registry, Path(binding["path"]).resolve())
    child = workspace.inspect_linked_child(current, binding["path"], binding["branch"])
    _no_hidden_inputs(Path(child["path"]))
    only = evidence.get("only")
    config = _config(registry, row["task_id"], only, child)
    return dict(head=current["head"], source=source, parent=bound, probe=binding, environment=environment,
                only=list(only), config=config["digest"])


def attest(registry, row, job, details, host, observed, running):
    """Pin before edits and capture outside SQLite transactions after native settlement."""
    db, task = registry.db, row["task_id"]
    group = execution.group(db, task, details["execution_group_v1"])
    evidence = group["worktree"]
    request = job["request_id"]
    if (group["mode"] != "isolated" or not evidence or not evidence.get("parent")
            or not db.execute("""SELECT 1 FROM events WHERE task_id=? AND kind='submission_started_v1'
                AND json_extract(details,'$.request_id')=? AND json_extract(details,'$.group_id')=?""",
                              (task, request, group["group_id"])).fetchone()
            or not any(m["request_id"] == request and m["agent_id"] == job["id"]
                       and m["files"] == details["scope"] for m in group["members"])):
        raise ValueError("missing isolated submission evidence")
    config = settings.checked_config(registry, row)
    execution.protect(group["members"], settings.resolved_protected_paths(Path(row["path"]), config))
    if config["digest"] != evidence["config"]:
        raise ValueError("changed isolated verification configuration")
    native, binding = _native(evidence["parent"]["threadId"], host, host.get("checkout"))
    run = native["recent_runs"][0]
    if (host.get("environmentId", evidence["environment"]) != evidence["environment"]
            or any(binding[k] == evidence["probe"][k] for k in ("task", "thread", "run", "path", "branch"))
            or any(run.get(k, v) != v for k, v in details["launch"]["target"].items() if k != "options")
            or not running and run.get("executedModel", observed["executedModel"]) != observed["executedModel"]):
        raise ValueError("mismatched native worktree run")
    identity = registry, task, row["owner"], row["generation"]
    if running:
        if run.get("status") not in ("preparing", "queued", "starting", "running", "waiting"):
            raise ValueError("clean running checkout required")
        start = start_patch(*identity, request_id=request, baseline=group["baseline"],
                            scope=details["scope"], host=native, only=evidence["only"])
        return dict(start_id=start, binding=binding)
    pinned = details.get("patch_start_v1")
    if not pinned or binding != pinned["binding"]:
        raise ValueError("missing or changed clean checkout binding")
    artifact = capture_patch(*identity, request_id=request, start_id=pinned["start_id"], host=native)
    if "recovered_paths_v1" in details:
        saved = _load(registry, task, _PATCH, request, artifact)
        if details["recovered_paths_v1"] != settings.layers_digest([f["path"] for f in saved["files"]]):
            raise ValueError("changed recovered isolated attribution")
    return dict(start_id=pinned["start_id"], artifact_id=artifact, request_id=request)


def _index(root):
    entries = {}
    for record in workspace._git(root, "ls-files", "--stage", "-v", "-z").split(b"\0")[:-1]:
        meta, raw = record.split(b"\t", 1)
        tag, mode, oid, stage = meta.split()
        path = raw.decode()
        if tag != b"H" or stage != b"0" or mode not in (b"100644", b"100755") or path in entries:
            raise ValueError("unsupported index entry, link, submodule or hidden change")
        entries[path] = (meta, mode, oid)
    return entries


def _no_hidden_inputs(root):
    # The normal workspace fingerprint excludes ignored files. A freshly
    # provisioned child must not depend on inputs invisible to integration.
    if workspace._git(root, "ls-files", "--others", "--ignored", "--exclude-standard", "-z"):
        raise ValueError("ignored files in isolated checkout")


def _file(root, name):
    """Return exact bytes and permissions without following links or special files."""
    *parts, leaf = name.split("/")
    try:
        with artifacts._directory(root, parts) as directory:
            mode = os.stat(leaf, dir_fd=directory, follow_symlinks=False).st_mode
            if not stat.S_ISREG(mode) or mode & 0o7000:
                raise ValueError("expected ordinary file")
            return artifacts._read(directory, leaf), stat.S_IMODE(mode)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError("unsafe patch file") from exc


def clean_base(recorded):
    """Pre-launch eligibility check against the actual Git blobs, including modes."""
    current = workspace.reconcile_workspace(recorded)
    if current["dirty"]:
        raise ValueError("dirty parent cannot be isolated")
    root = Path(current["path"])
    index = _index(root)
    entries = workspace._git(root, "ls-tree", "-rz", current["head"]).split(b"\0")[:-1]
    if len(entries) != len(index):
        raise ValueError("incomplete base index")
    for entry in entries:
        meta, raw = entry.split(b"\t", 1)
        mode, kind, oid = meta.split()
        name = raw.decode()
        if name not in index or kind != b"blob" or index[name][1:] != (mode, oid):
            raise ValueError("base index differs from commit")
        file = _file(root, name)
        if file is None:
            raise ValueError("missing base file")
        data, permissions = file
        if not workspace.matches_blob(data, permissions, oid, mode):
            raise ValueError("base content or executable mode differs from commit")
    return {k: current[k] for k in ("head", "fingerprint", "dirty")}


def _name(kind, request):
    if not isinstance(request, str) or not request.strip() or not request.isprintable():
        raise ValueError("invalid patch request")
    return f"{kind}-{_sha(request.encode())}.json"


def _save(registry, identity, kind, request, value, parent):
    name = _name(kind, request)
    if json.loads(safe_json(value)) != value or redact(request) != request:
        raise ValueError("unsafe patch evidence")
    event = dict(request_id=request)
    with lifecycle.guard(registry, *identity, kind=kind, details=event,
                         expected_fingerprint=parent["fingerprint"]) as (db, _):
        item = artifacts.write_artifact(registry, identity[0], name, value, kind=kind, db=db)
        event.update(artifact_id=item["id"], sha256=item["sha256"])
    return item["id"]


def _saved(registry, task_id, kind, request):
    """Recover a committed artifact if the enclosing native receipt was interrupted."""
    row = registry.db.execute("SELECT id FROM artifacts WHERE task_id=? AND kind=? AND name=?",
                              (task_id, kind, _name(kind, request))).fetchone()
    if row:
        return row[0], _load(registry, task_id, kind, request, row[0])


def _load(registry, task_id, kind, request, artifact_id):
    text = artifacts.read_task_artifact(registry, task_id, artifact_id, kind=kind, name=_name(kind, request))
    event = dict(request_id=request, artifact_id=artifact_id, sha256=_sha(text.encode()))
    rows = registry.db.execute("""SELECT details FROM events WHERE task_id=? AND kind=?
                                AND json_extract(details,'$.request_id')=?""", (task_id, kind, request)).fetchall()
    value = json.loads(text, object_pairs_hook=unique_fields)
    if len(rows) != 1 or rows[0][0] != safe_json(event) or safe_json(value) != text:
        raise ValueError("unbound or tampered patch evidence")
    return value


def _config(registry, task_id, only, child=None):
    config = settings.effective_config(registry, task_id)
    if (not isinstance(only, (list, tuple)) or not only
            or not all(isinstance(k, str) for k in only) or len(set(only)) != len(only)
            or not set(only) <= {s["name"] for s in config["steps"]} or policy.preflight(config)):
        raise ValueError("unauthorized patch checks")
    if child:
        row = lifecycle.state(registry.db, task_id)
        child_row = dict(row, path=child["path"], workspace=child)
        if settings.checked_config(registry, child_row)["digest"] != config["digest"]:
            raise ValueError("child verification inputs differ from parent")
    return config


def start_patch(registry, task_id, owner, generation, *, request_id, baseline, scope, host, only):
    """Pin one clean child. host contains parent_thread_id, status, thread, recent_runs."""
    row = lifecycle.state(registry.db, task_id)
    lifecycle._check_owner(row, owner, generation)
    scope = _scope(scope)
    binding = _binding(host)
    lifecycle._outside_registry(registry, Path(binding["path"]).resolve())
    config = _config(registry, task_id, only)
    parent_tree, child_tree = [], []
    parent = lifecycle.inspect_bound(row, tree=parent_tree)
    if clean_base(parent) != baseline:
        raise ValueError("parent differs from pinned baseline")
    if prior := _saved(registry, task_id, _START, request_id):
        key, saved = prior
        if (saved["binding"] != binding or saved["parent"] != parent or saved["scope"] != scope
                or saved["config"] != config["digest"] or saved["only"] != list(only)):
            raise ValueError("conflicting prior patch start")
        return key
    child = workspace.inspect_linked_child(parent, binding["path"], binding["branch"], tree=child_tree)
    _no_hidden_inputs(Path(child["path"]))
    if parent_tree != child_tree:
        raise ValueError("child differs from exact parent base")
    start = dict(binding=binding, parent=parent, child=child, scope=scope,
                 config=config["digest"], only=list(only))
    return _save(registry, (task_id, owner, generation), _START, request_id, start, parent)


def _description(file):
    if file is None:
        return None
    data, mode = file
    artifacts._source_text(data.decode())
    return dict(sha256=_sha(data), mode=mode)


def _verified_file(root, name, tree, index):
    """Tie the bytes being saved to the exact index and content fingerprint."""
    file = _file(root, name)
    if name not in tree:
        if file is not None or name in index:
            raise workspace.WorkspaceDrift("hidden change or workspace drift")
        return None
    content = b"missing"
    if file is not None:
        data, mode = file
        content = workspace.file_content(mode, hashlib.sha256(data).digest())
    meta = index[name][0] if name in index else b""
    if workspace.writer_digest(meta, content) != tree[name]:
        raise workspace.WorkspaceDrift("file changed during capture")
    return file


def _delta(start):
    before, after = [], []
    parent = workspace.inspect_recorded(start["parent"], tree=before)
    if parent["dirty"] or parent["fingerprint"] != start["parent"]["fingerprint"]:
        raise workspace.WorkspaceDrift("parent drift since binding")
    host = start["binding"]
    child = workspace.inspect_linked_child(parent, host["path"], host["branch"],
                                           recorded=start["child"], tree=after)
    root = Path(child["path"])
    _no_hidden_inputs(root)
    old, new = dict(before), dict(after)
    changed = sorted(p for p in old.keys() | new.keys() if old.get(p) != new.get(p))
    if not changed or not set(changed) <= set(start["scope"]):
        raise ValueError("empty patch or changes outside scope")
    parent_root = Path(parent["path"])
    base_index, index = _index(parent_root), _index(root)
    files = []
    for name in changed:
        original = _verified_file(parent_root, name, old, base_index)
        final = _verified_file(root, name, new, index)
        if original == final:
            raise ValueError("index-only or hidden change has no reproducible patch")
        # Git selects 0666 or 0777 from owner execute. A umask can only remove bits.
        if final is not None and not final[1] & stat.S_IXUSR and final[1] & (stat.S_IXGRP | stat.S_IXOTH):
            raise ValueError("unrepresentable isolated permission mode")
        # A chmod within the same Git mode cannot be encoded in the patch.
        if original is not None and final is not None:
            changed_bits = original[1] ^ final[1]
            if changed_bits and not changed_bits & stat.S_IXUSR:
                raise ValueError("unrepresentable isolated permission change")
        entry = index.get(name)
        staged = None
        if entry:
            _, mode, oid = entry
            staged = _description((workspace._git(root, "cat-file", "blob", oid.decode()),
                                   int(mode, 8) & 0o777))
        files.append(dict(path=name, before=_description(original), index=staged, after=_description(final),
                          text=final[0].decode() if final else None))
    if (workspace.inspect_recorded(child, proof_only=True)["fingerprint"] != child["fingerprint"]
            or workspace.inspect_recorded(parent, proof_only=True)["fingerprint"] != parent["fingerprint"]):
        raise workspace.WorkspaceDrift("workspace drift during capture")
    return dict(fingerprint=child["fingerprint"], files=files)


def capture_patch(registry, task_id, owner, generation, *, request_id, start_id, host):
    """Check the exact net working files, retaining index evidence separately."""
    row = lifecycle.state(registry.db, task_id)
    lifecycle._check_owner(row, owner, generation)
    start = _load(registry, task_id, _START, request_id, start_id)
    if _binding(host) != start["binding"]:
        raise ValueError("child identity changed")
    status = host["status"]
    if (status.get("status") != "completed" or status.get("workState") != "result_available"
            or status.get("hasPendingChildRuns") is not False):
        raise ValueError("expected settled completed child")
    only = start["only"]
    delta = _delta(start)
    config = _config(registry, task_id, only, start["child"])
    if config["digest"] != start["config"]:
        raise ValueError("patch check configuration changed")
    if "changedFiles" in status and (not isinstance(status["changedFiles"], list)
            or not all(isinstance(path, str) for path in status["changedFiles"])
            or sorted(status["changedFiles"]) != [f["path"] for f in delta["files"]]):
        raise ValueError("invalid native patch attribution")
    if prior := _saved(registry, task_id, _PATCH, request_id):
        key, saved = prior
        if saved["start_id"] != start_id:
            raise ValueError("changed previously checked patch")
        if any(saved[k] != v for k, v in delta.items()):
            raise workspace.WorkspaceDrift("changed previously checked patch")
        return key
    result = checks.run_checks(Path(start["child"]["path"]), config, only=only)
    # A check can also invalidate a previously valid delta, e.g. by reverting it.
    try:
        checked = _delta(start)
    except (ValueError, OSError) as exc:
        raise workspace.WorkspaceDrift("patch drift during checks") from exc
    if (checked != delta
            or _config(registry, task_id, only, start["child"])["digest"] != start["config"]):
        raise workspace.WorkspaceDrift("patch drift during checks")
    steps = result.get("steps", [])
    if (result.get("status") != "pass" or result.get("failed") or result.get("not_run")
            or sorted(s["name"] for s in steps) != sorted(only)
            or any(s["status"] != "pass" or s["exit_code"] != 0 for s in steps)):
        raise PatchChecksFailed("individual patch checks failed")
    value = dict(start_id=start_id, **delta, checks=[dict(name=s["name"], status=s["status"],
                                                       duration_s=s["duration_s"]) for s in steps])
    return _save(registry, (task_id, owner, generation), _PATCH, request_id, value, start["parent"])


def _checked_pair(registry, task_id, *, request_id, start_id, artifact_id):
    start = _load(registry, task_id, _START, request_id, start_id)
    patch = _load(registry, task_id, _PATCH, request_id, artifact_id)
    checks = patch.get("checks", [])
    if (patch.get("start_id") != start_id or not checks
            or any(step.get("status") != "pass" for step in checks)
            or sorted(step["name"] for step in checks) != sorted(start["only"])):
        raise ValueError("incomplete or mismatched patch checks")
    return start, patch


def _check_live(registry, task_id, start, patch):
    if (_delta(start) != {k: patch[k] for k in ("fingerprint", "files")}
            or _config(registry, task_id, start["only"], start["child"])["digest"] != start["config"]):
        raise ValueError("incomplete, stale or mismatched patch")


def read_patch(registry, task_id, *, request_id, start_id, artifact_id):
    """Reconstruct the whole delta before application. Return exact text and modes."""
    start, patch = _checked_pair(registry, task_id, request_id=request_id, start_id=start_id, artifact_id=artifact_id)
    _check_live(registry, task_id, start, patch)
    return patch
