"""SQLite registry. Events and usage have integer IDs. Other IDs are text.

Use `with registry.transaction(fence=...) as db:` for each transition. Pass that
connection as db= to event() and write_artifact() to commit references together.
Times (including lease expiry) are UTC Unix seconds. details is JSON text.
Callers own state transitions, resource naming, and lease generation allocation.
"""

import fcntl
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from uuid import uuid4

from .privacy import redact, safe_json

SCHEMA_VERSION = 1
_TIMEOUT_MS = 5000
_PROFILE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}")
_SCHEMA = """
CREATE TABLE metadata (profile TEXT PRIMARY KEY);
CREATE TABLE projects (
    id TEXT PRIMARY KEY NOT NULL, name TEXT, path TEXT, root TEXT, remote TEXT,
    created_at REAL DEFAULT (unixepoch()), details TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE workspaces (
    id TEXT PRIMARY KEY NOT NULL, project_id TEXT NOT NULL REFERENCES projects,
    path TEXT NOT NULL UNIQUE, branch TEXT, base_branch TEXT, base_sha TEXT,
    fingerprint TEXT, status TEXT, details TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE tasks (
    id TEXT PRIMARY KEY NOT NULL CHECK(id GLOB 'AL-[0-9][0-9][0-9]*'
        AND substr(id,4) NOT GLOB '*[^0-9]*'),
    project_id TEXT REFERENCES projects, workspace_id TEXT REFERENCES workspaces,
    title TEXT, status TEXT NOT NULL DEFAULT 'new', mode TEXT, plan_path TEXT,
    created_at REAL DEFAULT (unixepoch()), updated_at REAL DEFAULT (unixepoch()),
    details TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE runs (
    id TEXT PRIMARY KEY NOT NULL, task_id TEXT NOT NULL REFERENCES tasks,
    workspace_id TEXT REFERENCES workspaces, status TEXT, mode TEXT, owner TEXT,
    generation INTEGER, started_at REAL DEFAULT (unixepoch()), finished_at REAL,
    details TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE steps (
    id TEXT PRIMARY KEY NOT NULL, run_id TEXT REFERENCES runs, task_id TEXT REFERENCES tasks,
    name TEXT, status TEXT, attempt INTEGER DEFAULT 1, position INTEGER,
    started_at REAL, finished_at REAL, details TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE work_items (
    id TEXT PRIMARY KEY NOT NULL, task_id TEXT NOT NULL REFERENCES tasks,
    step_id TEXT REFERENCES steps, title TEXT, position INTEGER, status TEXT,
    attempt INTEGER DEFAULT 0, accepted_at REAL, details TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE sessions (
    id TEXT PRIMARY KEY NOT NULL, task_id TEXT NOT NULL REFERENCES tasks,
    run_id TEXT REFERENCES runs, thread_id TEXT, environment_id TEXT, owner TEXT,
    generation INTEGER, status TEXT, created_at REAL DEFAULT (unixepoch()),
    details TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE artifacts (
    id TEXT PRIMARY KEY NOT NULL, task_id TEXT NOT NULL REFERENCES tasks,
    name TEXT NOT NULL, kind TEXT NOT NULL, path TEXT NOT NULL UNIQUE,
    sha256 TEXT NOT NULL, size INTEGER NOT NULL CHECK(size >= 0),
    created_at REAL DEFAULT (unixepoch()), details TEXT NOT NULL DEFAULT '{}',
    UNIQUE(task_id, name)
);
CREATE TABLE checkpoints (
    id TEXT PRIMARY KEY NOT NULL, task_id TEXT NOT NULL REFERENCES tasks,
    run_id TEXT REFERENCES runs, step_id TEXT REFERENCES steps, generation INTEGER,
    status TEXT, fingerprint TEXT, artifact_id TEXT REFERENCES artifacts,
    created_at REAL DEFAULT (unixepoch()), details TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE agents (
    id TEXT PRIMARY KEY NOT NULL, task_id TEXT NOT NULL REFERENCES tasks,
    run_id TEXT REFERENCES runs, step_id TEXT REFERENCES steps, work_item_id TEXT REFERENCES work_items,
    request_id TEXT NOT NULL UNIQUE, role TEXT, provider TEXT, model TEXT, status TEXT,
    t3_task_id TEXT, thread_id TEXT, environment_id TEXT, t3_run_id TEXT,
    attempt INTEGER DEFAULT 1, generation INTEGER, created_at REAL DEFAULT (unixepoch()),
    updated_at REAL DEFAULT (unixepoch()), details TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT REFERENCES tasks,
    run_id TEXT REFERENCES runs, kind TEXT NOT NULL, generation INTEGER,
    created_at REAL NOT NULL DEFAULT (unixepoch()), details TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX task_events ON events(task_id, id);
CREATE TRIGGER events_no_update BEFORE UPDATE ON events
BEGIN SELECT RAISE(ABORT, 'immutable event'); END;
CREATE TRIGGER events_no_delete BEFORE DELETE ON events
BEGIN SELECT RAISE(ABORT, 'immutable event'); END;
CREATE TRIGGER events_no_replace BEFORE INSERT ON events
WHEN EXISTS (SELECT 1 FROM events WHERE id=NEW.id)
BEGIN SELECT RAISE(ABORT, 'immutable event'); END;
CREATE TABLE usage (
    id INTEGER PRIMARY KEY, task_id TEXT REFERENCES tasks, run_id TEXT REFERENCES runs,
    agent_id TEXT REFERENCES agents, input_tokens INTEGER, output_tokens INTEGER,
    cost REAL, duration_s REAL, source TEXT, details TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE verifications (
    id TEXT PRIMARY KEY NOT NULL, task_id TEXT NOT NULL REFERENCES tasks,
    run_id TEXT REFERENCES runs, name TEXT, status TEXT, fingerprint TEXT,
    head TEXT, exit_code INTEGER, artifact_id TEXT REFERENCES artifacts,
    created_at REAL DEFAULT (unixepoch()), details TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE findings (
    id TEXT PRIMARY KEY NOT NULL, task_id TEXT NOT NULL REFERENCES tasks,
    agent_id TEXT REFERENCES agents, severity TEXT, status TEXT, summary TEXT,
    path TEXT, line INTEGER, details TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE decisions (
    id TEXT PRIMARY KEY NOT NULL, task_id TEXT NOT NULL REFERENCES tasks,
    finding_id TEXT REFERENCES findings, verdict TEXT, reason TEXT,
    created_at REAL DEFAULT (unixepoch()), details TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE leases (
    workspace_id TEXT NOT NULL REFERENCES workspaces, resource TEXT NOT NULL,
    task_id TEXT REFERENCES tasks, run_id TEXT REFERENCES runs, owner TEXT NOT NULL,
    generation INTEGER NOT NULL CHECK(generation > 0), expires_at REAL NOT NULL,
    PRIMARY KEY(workspace_id, resource)
);
CREATE TABLE config (
    scope TEXT NOT NULL, scope_id TEXT NOT NULL DEFAULT '', key TEXT NOT NULL,
    value TEXT NOT NULL, updated_at REAL DEFAULT (unixepoch()),
    PRIMARY KEY(scope, scope_id, key)
);
CREATE TABLE imports (
    id TEXT PRIMARY KEY NOT NULL, source TEXT NOT NULL, sha256 TEXT,
    task_id TEXT REFERENCES tasks, status TEXT, created_at REAL DEFAULT (unixepoch()),
    details TEXT NOT NULL DEFAULT '{}', UNIQUE(source, sha256)
);
CREATE TABLE evals (
    id TEXT PRIMARY KEY NOT NULL, task_id TEXT REFERENCES tasks, run_id TEXT REFERENCES runs,
    name TEXT, status TEXT, score REAL, created_at REAL DEFAULT (unixepoch()),
    details TEXT NOT NULL DEFAULT '{}'
);
"""


@dataclass(frozen=True)
class Fence:
    workspace_id: str
    resource: str
    owner: str
    generation: int


@dataclass(frozen=True)
class AttemptState:
    slot_active: bool
    creditable: bool
    needs_change_resolution: bool


def attempt_state(job):
    """Project host liveness, result evidence and outstanding changes separately.

    Unknown statuses keep their slot. Legacy failed writers require disposition
    even without a recorded delta. Read-only failures can require disposition
    without owning any edits. Credit never substitutes for parent acceptance.
    """
    from .recovery import TERMINAL_JOBS

    status = job["status"]
    details = json.loads(job["details"])
    active = status not in TERMINAL_JOBS
    disposed = details.get("disposition") is not None
    problems = details.get("problems", [])
    credit = (status == "completed" and not disposed and not problems
              and not details.get("route_mismatch") and details.get("result", status) == "completed")
    changes = (details.get("scope") or details.get("changed_files") or "changed inputs" in problems
               or job["role"] in ("implementer", "fixer", "docs"))
    unresolved = (not active and not disposed and status != "not_dispatched"
                  and (details.get("needs_change_resolution") is True or not credit and bool(changes)))
    return AttemptState(active, credit, unresolved)


def active_slots(db, task_id):
    from .recovery import unresolved

    return [dict(job) for job in unresolved(db, task_id)]


def change_blockers(db, task_id):
    rows = db.execute("SELECT * FROM agents WHERE task_id=? ORDER BY rowid", (task_id,))
    return [dict(job) for job in rows if attempt_state(job).needs_change_resolution]


def private_dir(path: Path) -> Path:
    """Create a private leaf directory. Never follow or chmod a symlink."""
    try:
        path.mkdir(mode=0o700, exist_ok=True)
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise ValueError("unsafe registry directory")
        if stat.S_IMODE(info.st_mode) != 0o700:
            path.chmod(0o700)
    except OSError as exc:
        raise ValueError("cannot secure registry directory") from exc
    return path


def private_file(path: Path, *, create=False) -> None:
    """Check an existing SQLite file or reserve a fresh private file."""
    try:
        if create:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
            raise ValueError("unsafe registry file")
        if stat.S_IMODE(info.st_mode) != 0o600:
            path.chmod(0o600)
    except OSError as exc:
        raise ValueError("cannot secure registry file") from exc


def default_home():
    return Path.home() / "Library" / "Application Support" / "agentic-pipeline"


def validate_profile(profile):
    if not isinstance(profile, str) or not _PROFILE.fullmatch(profile):
        raise ValueError("invalid profile")


def profiles(home, selected):
    """Inventory private profile names only. Never open a peer database."""
    validate_profile(selected)
    home = home.expanduser().absolute()
    if ".." in home.parts or any(p.is_symlink() and p not in (Path("/tmp"), Path("/var"))
                                  for p in (home, *home.parents)):
        raise ValueError("unsafe profile root")

    def private(path, kind):
        try:
            info = path.lstat()
        except FileNotFoundError:
            return False
        return (kind(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077
                and (kind is stat.S_ISDIR or info.st_nlink == 1))

    names = []
    if private(home, stat.S_ISDIR):
        for profile in home.iterdir():
            if (_PROFILE.fullmatch(profile.name) and private(profile, stat.S_ISDIR)
                    and private(profile / "registry", stat.S_ISDIR)
                    and private(profile / "registry/registry.sqlite3", stat.S_ISREG)):
                names.append(profile.name)
    return dict(selected=selected, profiles=sorted(names))


def product_root(home):
    path = Path(home) if home is not None else default_home()
    path = path.expanduser().absolute()
    if ".." in path.parts or path in (Path(path.anchor), Path.home(), Path.cwd()):
        raise ValueError("expected a dedicated product root")
    for parent in path.parents:
        if parent.is_symlink() and parent not in (Path("/var"), Path("/tmp")):
            raise ValueError("symlink in registry path")
    path.parent.mkdir(parents=True, exist_ok=True)
    return private_dir(path)


class Registry:
    """One connection per worker. home is the dedicated product root."""

    def __init__(self, home=None, profile="personal"):
        validate_profile(profile)
        self.profile = profile
        self._transaction_fence = None
        self.home = product_root(home)
        self.root = private_dir(private_dir(self.home / profile) / "registry")
        self._storage = {path: path.lstat() for path in (self.home, self.root.parent, self.root)}
        self.path = self.root / "registry.sqlite3"
        # Never expose a partially initialized registry to another allocator.
        with self.allocation_lock():
            self._open()

    def _open(self):
        for suffix in ("", "-wal", "-shm", "-journal"):
            path = Path(str(self.path) + suffix)
            if os.path.lexists(path):
                private_file(path)
        self.db = sqlite3.connect(self.path, isolation_level=None, timeout=_TIMEOUT_MS / 1000)
        try:
            self.db.row_factory = sqlite3.Row
            private_file(self.path)
            self.db.execute("PRAGMA foreign_keys=ON")
            self.db.execute("PRAGMA recursive_triggers=ON")
            self.db.execute("PRAGMA journal_mode=WAL")
            self._migrate()
            # Connection-local guards also cover existing v1 registries. The original
            # finding event remains the durable record across upgrades and restores.
            self.db.execute("""CREATE TEMP TRIGGER immutable_finding BEFORE UPDATE ON main.findings
                WHEN OLD.id IS NOT NEW.id OR OLD.task_id IS NOT NEW.task_id OR OLD.severity IS NOT NEW.severity
                OR json_extract(OLD.details,'$.duplicate_of') IS NOT json_extract(NEW.details,'$.duplicate_of')
                OR coalesce(json_extract(OLD.details,'$.suggestion'),0)
                   IS NOT coalesce(json_extract(NEW.details,'$.suggestion'),0)
                BEGIN SELECT RAISE(ABORT, 'immutable finding'); END""")
            self.db.execute("""CREATE TEMP TRIGGER keep_finding BEFORE DELETE ON main.findings
                BEGIN SELECT RAISE(ABORT, 'immutable finding'); END""")
        except BaseException:
            self.close()
            raise

    @contextmanager
    def allocation_lock(self):
        """Lock the product root before BEGIN and through commit, never in reverse order."""
        if hasattr(self, "db") and self.db.in_transaction:
            raise ValueError("allocation requires an independent transaction")
        fd = os.open(self.home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            self.check_storage()
            if not os.path.samestat(os.fstat(fd), self._storage[self.home]):
                raise ValueError("registry home changed")
            yield
        finally:
            os.close(fd)

    def _other_registries(self):
        """Check peers without creating, migrating or changing permissions in them."""
        for profile in self.home.iterdir():
            if not _PROFILE.fullmatch(profile.name):
                continue
            info = profile.lstat()
            if stat.S_ISLNK(info.st_mode):
                raise ValueError("unsafe registry directory")
            if not stat.S_ISDIR(info.st_mode) or os.path.samestat(info, self._storage[self.root.parent]):
                continue
            root = profile / "registry"
            path = root / self.path.name
            try:
                directory = root.lstat()
                if not stat.S_ISDIR(directory.st_mode):
                    raise ValueError("unsafe registry directory")
                database = path.lstat()
            except FileNotFoundError:
                continue
            if any(d.st_uid != os.getuid() or d.st_mode & 0o077 for d in (info, directory)):
                raise ValueError("unsafe registry directory")
            for suffix in ("", "-wal", "-shm", "-journal"):
                try:
                    entry = Path(str(path) + suffix).lstat() if suffix else database
                except FileNotFoundError:
                    continue
                if (not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1
                        or entry.st_uid != os.getuid() or entry.st_mode & 0o077):
                    raise ValueError("unsafe registry file")
            yield profile.name, path

    def occupied(self, current, resources=()):
        """Check committed leases under allocation_lock, without returning other profiles' data."""
        if current is None and not resources:
            return False

        def conflict(db):
            if resources and db.execute("""
                    SELECT 1 FROM leases WHERE resource IN
                    (SELECT 'shared:' || value FROM json_each(?)) LIMIT 1
                    """, (safe_json(resources),)).fetchone():
                raise ValueError("resource already occupied")
            return current is not None and db.execute("""
                SELECT 1 FROM workspaces w JOIN leases l ON w.id=l.workspace_id
                WHERE w.path=:path OR json_extract(w.details,'$.root_id')=:root_id
                   OR json_extract(w.details,'$.git_dir_id')=:git_dir_id LIMIT 1
            """, current).fetchone() is not None

        return conflict(self.db) or self.peer_conflict(conflict)

    def peer_conflict(self, conflict):
        """Check only an existence predicate. Never merge peer data into this profile."""
        from .guidance import _snapshot, _SnapshotChanged

        def check(profile, path):
            with _snapshot(path, private=True) as db:
                if (db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION
                        or db.execute("SELECT profile FROM metadata").fetchall() != [(profile,)]):
                    raise ValueError("invalid registry for reservation check")
                return conflict(db)

        try:
            for profile, path in self._other_registries():
                try:
                    occupied = check(profile, path)
                except _SnapshotChanged:
                    # The last peer connection can checkpoint after releasing allocation_lock.
                    occupied = check(profile, path)
                if occupied:
                    return True
        except (OSError, sqlite3.Error) as exc:
            raise ValueError("cannot verify reservations") from exc
        return False

    def _migrate(self):
        with self.transaction() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                # executescript commits an active transaction in legacy sqlite3.
                statement = ""
                for line in _SCHEMA.splitlines(True):
                    statement += line
                    if sqlite3.complete_statement(statement):
                        db.execute(statement)
                        statement = ""
                if statement.strip():
                    raise ValueError("incomplete migration")
                db.execute("INSERT INTO metadata VALUES (?)", (self.profile,))
                db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            elif version != SCHEMA_VERSION:
                raise ValueError("unsupported registry schema")
            rows = db.execute("SELECT profile FROM metadata").fetchall()
            if len(rows) != 1 or rows[0][0] != self.profile:
                raise ValueError("profile mismatch")

    def close(self):
        self.db.close()

    def check_storage(self):
        """Refuse redirected roots or directories that became publicly accessible."""
        try:
            for path, original in self._storage.items():
                current = path.lstat()
                if not os.path.samestat(original, current) or current.st_mode & 0o077:
                    raise ValueError("unsafe registry directory")
        except OSError as exc:
            raise ValueError("missing registry directory") from exc

    def check_fence(self, fence: Fence):
        """Check ownership inside a write transaction before changing any state."""
        if not self.db.in_transaction:
            raise ValueError("fence requires an active transaction")
        row = self.db.execute(
            "SELECT task_id,run_id FROM leases WHERE workspace_id=? AND resource=? AND owner=? "
            "AND generation=? AND expires_at>?",
            (fence.workspace_id, fence.resource, fence.owner, fence.generation, time.time()),
        ).fetchone()
        if row is None:
            raise ValueError("stale or expired lease")
        return row

    def _check_target(self, fence, task_id, run_id):
        """Check every specified binding before publishing an event or artifact."""
        lease = self.check_fence(fence)
        if lease["task_id"] is not None and lease["task_id"] != task_id:
            raise ValueError("lease task mismatch")
        if lease["run_id"] is not None:
            if run_id is not None and run_id != lease["run_id"]:
                raise ValueError("lease run mismatch")
            run_id = lease["run_id"]
        if task_id is not None:
            task = self.db.execute("SELECT workspace_id FROM tasks WHERE id=?", (task_id,)).fetchone()
            if task is None or task["workspace_id"] not in (None, fence.workspace_id):
                raise ValueError("task workspace mismatch")
        if run_id is not None:
            run = self.db.execute(
                "SELECT task_id, workspace_id, owner, generation FROM runs WHERE id=?", (run_id,)
            ).fetchone()
            if (run is None or run["task_id"] != task_id
                    or run["workspace_id"] not in (None, fence.workspace_id)
                    or run["owner"] not in (None, fence.owner)
                    or run["generation"] not in (None, fence.generation)):
                raise ValueError("run does not match task and fence")

    @contextmanager
    def transaction(self, *, fence: Fence | None = None):
        """Take the write lock before checking generation. Never span host calls."""
        if self.db.in_transaction:
            raise ValueError("pass db= to share the active transaction")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            if fence is not None:
                self.check_fence(fence)
            self._transaction_fence = fence
            yield self.db
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise
        finally:
            self._transaction_fence = None

    @contextmanager
    def writer(self, db=None, fence=None, *, task_id=None, run_id=None):
        """Start a transition or participate in the caller's active transaction."""
        with self.transaction() if db is None else nullcontext(db) as connection:
            if connection is not self.db or not connection.in_transaction:
                raise ValueError("expected active registry transaction")
            if self._transaction_fence is not None:
                self._check_target(self._transaction_fence, task_id, run_id)
            if fence is not None and fence != self._transaction_fence:
                self._check_target(fence, task_id, run_id)
            yield connection

    def event(self, task_id, kind, details=None, *, run_id=None, db=None, fence=None):
        """Append a sanitized event. task_id may be None for profile events."""
        with self.writer(db, fence, task_id=task_id, run_id=run_id) as connection:
            fence = fence or self._transaction_fence
            return connection.execute(
                "INSERT INTO events(task_id,run_id,kind,generation,details) VALUES(?,?,?,?,?)",
                (task_id, run_id, redact(kind), fence.generation if fence else None,
                 safe_json({} if details is None else details)),
            ).lastrowid

    def backup(self) -> Path:
        """Create a separate SQLite-only backup. No source or artifact bytes."""
        if self.db.in_transaction:
            raise ValueError("backup requires committed state")
        self.check_storage()
        path = private_dir(self.root / "backups") / f"{uuid4().hex}.sqlite3"
        private_file(path, create=True)
        target = sqlite3.connect(path)
        try:
            self.db.backup(target)
        finally:
            target.close()
        return path

    def doctor(self) -> dict:
        """Check SQLite integrity, references and all registered artifact bytes."""
        from .artifacts import read_artifact

        errors = []
        try:
            self.check_storage()
        except ValueError as exc:
            errors.append(str(exc))
        if [row[0] for row in self.db.execute("PRAGMA integrity_check")] != ["ok"]:
            errors.append("database integrity")
        if self.db.execute("PRAGMA foreign_key_check").fetchone():
            errors.append("foreign key integrity")
        for row in self.db.execute("SELECT id FROM artifacts"):
            try:
                read_artifact(self, row["id"])
            except ValueError:
                errors.append(f"invalid artifact {row['id']}")
        return {"ok": not errors, "errors": errors, "schema": SCHEMA_VERSION}

    def projection_enabled(self):
        row = self.db.execute("""SELECT value FROM config WHERE scope='profile'
                               AND scope_id=? AND key='t3.projection'""", (self.profile,)).fetchone()
        return row is not None and row[0] == "true"

    def projection_consent(self, enabled):
        """Consent is local to this registry. Never store a caller-selected path."""
        if type(enabled) is not bool:
            raise ValueError("expected explicit projection consent")
        with self.transaction() as db:
            db.execute("""INSERT INTO config(scope,scope_id,key,value)
                          VALUES('profile',?,'t3.projection',?)
                          ON CONFLICT(scope,scope_id,key) DO UPDATE SET
                          value=excluded.value,updated_at=unixepoch()""", (self.profile, safe_json(enabled)))
            self.event(None, "projection_consent", {"enabled": enabled}, db=db)
        return {"profile": self.profile, "enabled": enabled}
