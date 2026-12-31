"""Immutable, checksummed UTF-8 task artifacts.

write_artifact returns a metadata dict. read_artifact takes its id and returns
verified text (JSON for structured input). A failed transaction may leave private
unreferenced bytes; no path is reused and no automatic cleanup is performed.
snapshot_changes captures local source only with explicit opt-in, never restores it.
"""

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
from uuid import uuid4

from .privacy import redact, safe_json, sensitive_name


def _validate(task_id, name):
    if not isinstance(task_id, str) or not re.fullmatch(r"AL-[0-9]{3,}", task_id):
        raise ValueError("invalid task id")
    if (not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", name)
            or ".." in name or sensitive_name(name)):
        raise ValueError("invalid or sensitive artifact name")


@contextmanager
def _directory(root, parts, *, create=False, private=False):
    """Walk components with directory descriptors; never follow symlinks."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(root, flags)
    try:
        for part in parts:
            if part in ("", ".", "..") or "/" in part:
                raise ValueError("invalid path")
            if create:
                try:
                    os.mkdir(part, mode=0o700, dir_fd=fd)
                    os.fsync(fd)
                except FileExistsError:
                    pass
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
            if private:
                info = os.fstat(fd)
                if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
                    raise ValueError("unsafe artifact directory")
        yield fd
    finally:
        os.close(fd)


def _read(directory, name, *, private=False):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("unsafe file")
        if private and (info.st_uid != os.getuid() or info.st_mode & 0o077):
            raise ValueError("unsafe artifact permissions")
        return stream.read()


def write_artifact(registry, task_id, name, content, *, kind="text", db=None, fence=None) -> dict:
    """Write text or JSON-compatible content. A (task_id, name) is single-use."""
    _validate(task_id, name)
    if not isinstance(kind, str) or sensitive_name(kind):
        raise ValueError("invalid artifact kind")
    if isinstance(content, str):
        if "\0" in content:
            raise ValueError("binary artifact")
        text = redact(content)
    else:
        try:
            text = safe_json(content)
        except TypeError as exc:
            raise ValueError("expected text or JSON content") from exc
    data = text.encode()
    artifact_id = uuid4().hex
    parts = ("artifacts", task_id)
    metadata = dict(id=artifact_id, task_id=task_id, name=name, kind=kind,
                    path="/".join((*parts, artifact_id)), size=len(data),
                    sha256=hashlib.sha256(data).hexdigest())
    with registry.writer(db, fence, task_id=task_id) as connection:
        registry.check_storage()
        if not connection.execute("SELECT 1 FROM tasks WHERE id=?", (task_id,)).fetchone():
            raise ValueError("unknown task")
        if connection.execute("SELECT 1 FROM artifacts WHERE task_id=? AND name=?",
                              (task_id, name)).fetchone():
            raise ValueError("artifact already exists")
        try:
            with _directory(registry.root, parts, create=True, private=True) as directory:
                fd = os.open(artifact_id, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                             0o600, dir_fd=directory)
                with os.fdopen(fd, "wb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.fsync(directory)
        except OSError as exc:
            raise ValueError("artifact write failed") from exc
        connection.execute(
            "INSERT INTO artifacts(id,task_id,name,kind,path,size,sha256) "
            "VALUES(:id,:task_id,:name,:kind,:path,:size,:sha256)", metadata)
    return metadata


def plan_id(registry, row):
    if not row["plan_path"]:
        raise ValueError("missing plan")
    path = Path(row["plan_path"]).relative_to(registry.root)
    plan = registry.db.execute("SELECT id,path FROM artifacts WHERE task_id=? AND path=? AND kind='plan'",
                               (row["task_id"], str(path))).fetchone()
    if not plan or str(registry.root / plan["path"]) != row["plan_path"]:
        raise ValueError("mismatched plan reference")
    return plan["id"]


def read_artifact(registry, artifact_id: str) -> str:
    registry.check_storage()
    row = registry.db.execute("SELECT * FROM artifacts WHERE id=?", (artifact_id,)).fetchone()
    if row is None:
        raise ValueError("unknown artifact")
    _validate(row["task_id"], row["name"])
    parts = ("artifacts", row["task_id"])
    if not re.fullmatch("[0-9a-f]{32}", artifact_id) or row["path"] != "/".join((*parts, artifact_id)):
        raise ValueError("invalid artifact path")
    try:
        with _directory(registry.root, parts, private=True) as directory:
            data = _read(directory, artifact_id, private=True)
    except OSError as exc:
        raise ValueError("artifact unavailable") from exc
    if len(data) != row["size"] or hashlib.sha256(data).hexdigest() != row["sha256"]:
        raise ValueError("corrupt artifact")
    return data.decode()


def read_task_artifact(registry, task_id, artifact_id, *, kind, name=None, label="task"):
    """Require an exact purpose and task before opening private artifact bytes."""
    registry.check_storage()
    row = registry.db.execute(
        "SELECT name FROM artifacts WHERE task_id=? AND id=? AND kind=?",
        (task_id, artifact_id, kind)).fetchone()
    if row is None or (name is not None and row["name"] != name):
        raise ValueError(f"missing or mismatched {label} artifact")
    return read_artifact(registry, artifact_id)


def _git(workspace, *args):
    env = {key: val for key, val in os.environ.items() if not key.startswith("GIT_")}
    env.update(LC_ALL="C", GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1")
    try:
        return subprocess.run(
            ["git", "-c", "core.fsmonitor=false", *args], cwd=workspace, check=True,
            capture_output=True, timeout=30, env=env,
        ).stdout.decode()
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        raise ValueError("cannot safely inspect source") from exc


def _source_path(name):
    parts = name.split("/")
    if any(part in ("", ".", "..") or sensitive_name(part) for part in parts):
        raise ValueError("sensitive or invalid source path")
    return parts


def _source_text(text):
    if re.search(r"[\x00-\x08\x0b\x0e-\x1f\x7f]", text) or redact(text) != text:
        raise ValueError("binary or sensitive source")
    return text


def snapshot_changes(registry, task_id, workspace: Path, *, opt_in=False, name=None, fence=None):
    """Store staged and unstaged Git patches and UTF-8 untracked files.

    Refuse the entire snapshot on sensitive paths, detected secrets, submodules,
    symlinks or binary data. This is independent from the SQLite backup.
    """
    if opt_in is not True:
        raise ValueError("source snapshot requires explicit opt-in")
    if workspace.is_symlink() or not workspace.is_dir():
        raise ValueError("invalid workspace")
    if Path(_git(workspace, "rev-parse", "--show-toplevel").rstrip("\n")) != workspace.resolve():
        raise ValueError("expected workspace root")
    if registry.root.resolve().is_relative_to(workspace.resolve()):
        raise ValueError("registry inside workspace")
    snapshot = {}
    for key, options in (("staged", ["--cached"]), ("unstaged", [])):
        args = ["diff", "--no-ext-diff", "--no-textconv", "--no-renames",
                "--no-color", "--ignore-submodules=none", *options]
        for filename in _git(workspace, *args, "--name-only", "-z", "--").split("\0"):
            if filename:
                _source_path(filename)
        patch = _git(workspace, *args, "--full-index", "--")
        if re.search(r"(?m)^(?:Binary files |GIT binary patch|\* Unmerged path |"
                     r"(?:.*mode |index [0-9a-f.]+ )(?:120000|160000)$)", patch):
            raise ValueError("unsafe Git change")
        snapshot[key] = _source_text(patch)
    untracked = {}
    for filename in _git(workspace, "ls-files", "--others", "--exclude-standard", "-z").split("\0"):
        if not filename:
            continue
        parts = _source_path(filename)
        try:
            with _directory(workspace, parts[:-1]) as directory:
                untracked[filename] = _source_text(_read(directory, parts[-1]).decode())
        except OSError as exc:
            raise ValueError("unsafe untracked file") from exc
    snapshot["untracked"] = untracked
    # Never silently alter source or omit a path through structured redaction.
    if json.loads(safe_json(snapshot)) != snapshot:
        raise ValueError("unsafe snapshot content")
    return write_artifact(registry, task_id, name or f"snapshot-{uuid4().hex}.json",
                          snapshot, kind="snapshot", fence=fence)
