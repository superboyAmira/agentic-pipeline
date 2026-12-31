import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from pipeline import guidance
from pipeline.artifacts import read_artifact, snapshot_changes, write_artifact
from pipeline.privacy import REDACTED, redact
from pipeline.registry import AttemptState, Fence, Registry, SCHEMA_VERSION, active_slots, attempt_state, change_blockers


class RegistryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.home = self.base / "product"
        self.reg = self.open_registry()
        self.db = self.reg.db
        self.db.execute("INSERT INTO tasks(id) VALUES('AL-001')")

    def open_registry(self, **kwargs):
        registry = Registry(self.home, **kwargs)
        self.addCleanup(registry.close)
        return registry

    def test_migrate_reopen_isolation_and_permissions(self):
        self.assertEqual(self.reg.root, self.home / "personal" / "registry")
        self.assertEqual(self.db.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
        self.assertEqual(self.db.execute("PRAGMA foreign_keys").fetchone()[0], 1)
        self.assertEqual(self.db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assertGreater(self.db.execute("PRAGMA busy_timeout").fetchone()[0], 0)
        for path in (self.home, self.reg.root.parent, self.reg.root):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700)
        for path in self.reg.root.glob("registry.sqlite3*"):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        other = self.open_registry()
        self.assertEqual(other.db.execute("SELECT * FROM tasks").fetchone()["id"], "AL-001")
        work = self.open_registry(profile="WORK")
        self.assertIsNone(work.db.execute("SELECT * FROM tasks").fetchone())
        work.db.execute("PRAGMA user_version=999")
        with self.assertRaisesRegex(ValueError, "unsupported"):
            self.open_registry(profile="WORK")
        self.assertEqual(work.db.execute("PRAGMA user_version").fetchone()[0], 999)

    def test_relational_constraints(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("INSERT INTO tasks(id) VALUES('AL-12x')")
        with self.assertRaises(sqlite3.IntegrityError):
            self.reg.event("AL-099", "missing")
        self.db.execute("INSERT INTO agents(id,task_id,request_id) VALUES('a','AL-001','stable')")
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("INSERT INTO agents(id,task_id,request_id) VALUES('b','AL-001','stable')")
        self.db.executemany("INSERT INTO config(scope,scope_id,key,value) VALUES(?,?,'model','1')",
                            [("repo", "p1"), ("repo", "p2"), ("global", "")])

    def test_independent_attempt_evidence_and_blockers(self):
        cases = [
            ("running", "implementer", {}, (True, False, False)),
            (None, "research", {}, (True, False, False)),
            ("completed", "implementer", {}, (False, True, False)),
            ("completed", "implementer", {"needs_change_resolution": True}, (False, True, True)),
            ("not_dispatched", "implementer", {}, (False, False, False)),
            ("failed", "implementer", {}, (False, False, True)),
            ("failed", "implementer", {"disposition": {"reason": "restored"}}, (False, False, False)),
            ("cancelled", "quality", {}, (False, False, False)),
            ("failed", "quality", {"problems": ["changed inputs"]}, (False, False, True)),
            ("stopped", "fixer", {}, (False, False, True)),
        ]
        for index, (status, role, details, expected) in enumerate(cases):
            self.db.execute("""INSERT INTO agents(id,task_id,request_id,role,status,details)
                               VALUES(?,'AL-001',?,?,?,?)""", (str(index), str(index), role, status, json.dumps(details)))
            row = self.db.execute("SELECT * FROM agents WHERE id=?", (str(index),)).fetchone()
            self.assertEqual(attempt_state(row), AttemptState(*expected))
        self.assertEqual([j["id"] for j in active_slots(self.db, "AL-001")], ["0", "1"])
        self.assertEqual([j["id"] for j in change_blockers(self.db, "AL-001")], ["3", "5", "8", "9"])
        self.assertFalse(change_blockers(self.db, "AL-002"))

    def test_contention_and_rollback(self):
        other = self.open_registry()
        self.assertEqual(other.db.execute("PRAGMA busy_timeout").fetchone()[0], 5000)
        other.db.execute("PRAGMA busy_timeout=1")
        with self.assertRaisesRegex(RuntimeError, "abort"):
            with self.reg.transaction() as db:
                self.reg.event("AL-001", "attempt", db=db)
                self.assertIsNone(other.db.execute("SELECT * FROM events").fetchone())
                with self.assertRaises(sqlite3.OperationalError):
                    other.event("AL-001", "contended")
                raise RuntimeError("abort")
        self.assertFalse(self.db.in_transaction)
        self.assertIsNone(self.db.execute("SELECT * FROM events").fetchone())
        other.event("AL-001", "success")
        self.assertEqual(self.db.execute("SELECT kind FROM events").fetchone()[0], "success")

    def test_peer_reservation_checks_are_read_only_and_fail_closed(self):
        peer = self.open_registry(profile="WORK")
        peer.db.execute("PRAGMA user_version=999")
        peer.close()
        with self.reg.allocation_lock(), self.reg.transaction():
            with self.assertRaisesRegex(ValueError, "invalid registry"):
                self.reg.occupied(None, ["device"])
        with sqlite3.connect(peer.path) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 999)
        db.close()
        peer.path.chmod(0o644)
        with self.reg.allocation_lock(), self.reg.transaction():
            with self.assertRaisesRegex(ValueError, "unsafe registry file"):
                self.reg.occupied(None, ["device"])
        self.assertEqual(stat.S_IMODE(peer.path.stat().st_mode), 0o644)
        peer.path.chmod(0o600)
        target = self.base / "outside"
        Path(str(peer.path) + "-wal").symlink_to(target)
        with self.reg.allocation_lock(), self.reg.transaction():
            with self.assertRaisesRegex(ValueError, "unsafe registry file"):
                self.reg.occupied(None, ["device"])
        self.assertFalse(target.exists())
        with self.reg.transaction(), self.assertRaisesRegex(ValueError, "independent transaction"):
            with self.reg.allocation_lock():
                self.fail("nested lock")

    def test_peer_checkpoint_during_wal_read_preserves_resource_conflict(self):
        peer = self.open_registry(profile="WORK")
        peer.db.execute("INSERT INTO projects(id) VALUES('p')")
        peer.db.execute("INSERT INTO workspaces(id,project_id,path) VALUES('w','p','root')")
        peer.db.execute("INSERT INTO leases(workspace_id,resource,owner,generation,expires_at) "
                        "VALUES('w','shared:device','owner',1,?)", (time.time() + 300,))
        read_wal = guidance._read_wal

        def checkpoint(path, files, private):
            peer.close()
            return read_wal(path, files, private)

        with (self.reg.allocation_lock(), self.reg.transaction(),
              patch.object(guidance, "_read_wal", side_effect=checkpoint) as read):
            with self.assertRaisesRegex(ValueError, "resource already occupied"):
                self.reg.occupied(None, ["device"])
            read.assert_called_once()
        self.assertEqual(list(peer.root.iterdir()), [peer.path])

    def test_peer_snapshot_repeated_changes_fail_closed(self):
        peer = self.open_registry(profile="WORK")
        peer.close()
        files = guidance._files(peer.path)
        changed = dict(files)
        device, inode, modified, created, size = files[""]
        changed[""] = (device, inode, modified + 1, created, size)
        with (self.reg.allocation_lock(), self.reg.transaction(),
              patch.object(guidance, "_files", side_effect=[files, changed, files, changed]) as inspect):
            with self.assertRaisesRegex(ValueError, "registry changed"):
                self.reg.occupied(None, ["device"])
            self.assertEqual(inspect.call_count, 4)

    def test_finding_links_and_severity_are_immutable_after_reopen(self):
        self.db.execute("INSERT INTO findings(id,task_id,severity,details) VALUES('issue','AL-001','major',?)",
                        (json.dumps(dict(duplicate_of="root")),))
        db = self.open_registry().db
        db.execute("UPDATE findings SET status='confirmed'")
        for sql in ("UPDATE findings SET severity='info'", "UPDATE findings SET details='{}'",
                    "INSERT OR REPLACE INTO findings(id,task_id) VALUES('issue','AL-001')"):
            with self.assertRaisesRegex(sqlite3.IntegrityError, "immutable finding"):
                db.execute(sql)
        self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 1)

    def test_append_only_events(self):
        event_id = self.reg.event("AL-001", "start", {"secret": "hidden", "transcript": "raw"})
        row = self.db.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone()
        self.assertEqual(json.loads(row["details"]), {"secret": REDACTED})
        for sql in ("UPDATE events SET kind='other'", "DELETE FROM events",
                    "INSERT OR REPLACE INTO events(id,kind) VALUES(1,'other')"):
            with self.subTest(sql=sql), self.assertRaises(sqlite3.IntegrityError):
                self.db.execute(sql)

    def test_fenced_atomic_transition(self):
        self.db.execute("INSERT INTO projects(id) VALUES('p')")
        self.db.execute("INSERT INTO workspaces(id,project_id,path) VALUES('w','p','synthetic')")
        self.db.execute("INSERT INTO leases(workspace_id,resource,owner,generation,expires_at) "
                        "VALUES('w','workspace','owner',2,?)", (time.time() + 300,))
        fence = Fence("w", "workspace", "owner", 2)
        for stale in (Fence("w", "workspace", "owner", 1), Fence("w", "workspace", "other", 2)):
            with self.assertRaises(ValueError):
                write_artifact(self.reg, "AL-001", "data", "no", fence=stale)
        self.assertFalse((self.reg.root / "artifacts").exists())
        with self.assertRaises(RuntimeError):
            with self.reg.transaction(fence=fence) as db:
                item = write_artifact(self.reg, "AL-001", "data", "first", db=db)
                self.reg.event("AL-001", "saved", item, db=db, fence=fence)
                raise RuntimeError
        self.assertIsNone(self.db.execute("SELECT * FROM artifacts").fetchone())
        self.assertIsNone(self.db.execute("SELECT * FROM events").fetchone())
        with self.reg.transaction(fence=fence) as db:
            item = write_artifact(self.reg, "AL-001", "data", "second", db=db)
            self.reg.event("AL-001", "saved", item, db=db, fence=fence)
        self.assertEqual(read_artifact(self.reg, item["id"]), "second")
        self.assertEqual(self.db.execute("SELECT generation FROM events").fetchone()[0], 2)
        self.db.execute("UPDATE leases SET expires_at=0")
        with self.assertRaises(ValueError):
            self.reg.event("AL-001", "late", fence=fence)
        with self.assertRaises(ValueError):
            self.reg.event("AL-001", "outside", db=self.db)

    def test_task_and_run_bindings_checked_before_fenced_writes(self):
        self.db.execute("INSERT INTO projects(id) VALUES('p')")
        self.db.execute("INSERT INTO workspaces(id,project_id,path) VALUES('w','p','root'),('x','p','other')")
        self.db.execute("UPDATE tasks SET workspace_id='w'")
        self.db.execute("INSERT INTO tasks(id,workspace_id) VALUES('AL-002','w'),('AL-003','x')")
        self.db.execute("INSERT INTO runs(id,task_id,workspace_id,owner,generation) VALUES "
                        "('r1','AL-001','w','owner',2),('r2','AL-001','w','owner',2),"
                        "('r3','AL-002','w','owner',2)")
        self.db.execute("INSERT INTO leases(workspace_id,resource,task_id,owner,generation,expires_at) "
                        "VALUES('w','workspace','AL-001','owner',2,?)", (time.time() + 300,))
        fence = Fence("w", "workspace", "owner", 2)

        def rejected(task_id, **kwargs):
            with self.assertRaises(ValueError):
                self.reg.event(task_id, "wrong", **kwargs)
            with self.assertRaises(ValueError):
                write_artifact(self.reg, task_id, "bad", "private", **kwargs)
            self.assertFalse((self.reg.root / "artifacts").exists())
            self.assertIsNone(self.db.execute("SELECT 1 FROM events").fetchone())
            self.assertIsNone(self.db.execute("SELECT 1 FROM artifacts").fetchone())

        rejected("AL-002", fence=fence)
        with self.reg.transaction() as db:
            rejected("AL-002", db=db, fence=fence)
        with self.reg.transaction(fence=fence) as db:
            rejected("AL-002", db=db)
        with self.assertRaises(ValueError):
            self.reg.event("AL-001", "wrong", run_id="r3", fence=fence)
        self.db.execute("UPDATE leases SET task_id=NULL")
        rejected("AL-003", fence=fence)
        self.db.execute("UPDATE leases SET run_id='r1'")
        rejected("AL-002", fence=fence)
        with self.assertRaises(ValueError):
            self.reg.event("AL-001", "wrong", run_id="r2", fence=fence)
        for field, value in (("workspace_id", "x"), ("owner", "other"), ("generation", 1)):
            with self.subTest(field=field), self.reg.transaction() as db:
                db.execute(f"UPDATE runs SET {field}=? WHERE id='r1'", (value,))
                rejected("AL-001", db=db, fence=fence)
                db.execute("UPDATE runs SET workspace_id='w',owner='owner',generation=2 WHERE id='r1'")
        with self.reg.transaction(fence=fence) as db:
            item = write_artifact(self.reg, "AL-001", "ok", "valid", db=db, fence=fence)
            self.reg.event("AL-001", "saved", item, run_id="r1", db=db)
        self.assertEqual(read_artifact(self.reg, item["id"]), "valid")
        self.assertEqual(self.db.execute("SELECT generation FROM events").fetchone()[0], 2)

    def test_backup_restore_is_database_only(self):
        self.reg.event("AL-001", "saved")
        backup = self.reg.backup()
        self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)
        self.reg.event("AL-001", "later")
        restored = Registry(self.base / "restored")
        self.addCleanup(restored.close)
        source = sqlite3.connect(backup)
        try:
            source.backup(restored.db)
        finally:
            source.close()
        self.assertEqual([r[0] for r in restored.db.execute("SELECT kind FROM events")], ["saved"])
        self.assertTrue(restored.doctor()["ok"])

    def test_registry_path_attacks(self):
        for profile in ("", ".", "..", "../other", "/tmp", "x/y", "x\\y", "a\0"):
            with self.subTest(profile=profile), self.assertRaises(ValueError):
                self.open_registry(profile=profile)
        outsider = self.base / "outside"
        outsider.mkdir()
        (self.home / "link").symlink_to(outsider)
        with self.assertRaises(ValueError):
            self.open_registry(profile="link")
        with self.assertRaises(ValueError):
            Registry(self.home / "link" / "nested")
        self.assertEqual(list(outsider.iterdir()), [])
        other = self.open_registry(profile="other")
        other.close()
        Path(str(other.path) + "-wal").symlink_to(outsider / "target")
        with self.assertRaises(ValueError):
            self.open_registry(profile="other")
        self.assertFalse((outsider / "target").exists())

    def test_write_failures_and_traversal(self):
        for name in ("", "../secret", "/", "a/b", ".", "..", "a\\b", ".env", "transcript.json"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                write_artifact(self.reg, "AL-001", name, "no")
        with self.assertRaises(ValueError):
            write_artifact(self.reg, "../AL-001", "safe", "no")
        with patch("pipeline.artifacts.os.fsync", side_effect=OSError):
            with self.assertRaises(ValueError):
                write_artifact(self.reg, "AL-001", "missing", "no")
        self.assertIsNone(self.db.execute("SELECT * FROM artifacts").fetchone())
        (self.reg.root / "artifacts" / "AL-001").symlink_to(self.base)
        with self.assertRaises(ValueError):
            write_artifact(self.reg, "AL-001", "symlink", "no")

    def test_replaced_profile_directory(self):
        item = write_artifact(self.reg, "AL-001", "report", "private")
        profile = self.reg.root.parent
        moved = self.home / "moved"
        profile.rename(moved)
        profile.symlink_to(moved)
        try:
            with self.assertRaises(ValueError):
                read_artifact(self.reg, item["id"])
            with self.assertRaises(ValueError):
                write_artifact(self.reg, "AL-001", "other", "private")
            with self.assertRaises(ValueError):
                self.reg.backup()
        finally:
            profile.unlink()
            moved.rename(profile)

    def test_immutable_artifact_corruption_and_escape(self):
        item = write_artifact(self.reg, "AL-001", "report", {"token": "fake", "ok": True})
        path = self.reg.root / item["path"]
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(json.loads(read_artifact(self.reg, item["id"])), {"token": REDACTED, "ok": True})
        with self.assertRaises(ValueError):
            write_artifact(self.reg, "AL-001", "report", "replacement")
        original = path.read_bytes()
        path.write_bytes(b"x" * len(original))
        with self.assertRaisesRegex(ValueError, "corrupt"):
            read_artifact(self.reg, item["id"])
        self.assertFalse(self.reg.doctor()["ok"])
        outside = self.base / "elsewhere"
        path.rename(outside)
        outside.write_bytes(original)
        path.symlink_to(outside)
        with self.assertRaises(ValueError):
            read_artifact(self.reg, item["id"])
        self.db.execute("UPDATE artifacts SET path='../elsewhere'")
        with self.assertRaisesRegex(ValueError, "path"):
            read_artifact(self.reg, item["id"])

    def test_redaction(self):
        raw = {"nested": [{"apiKey": "fake1", "messages": ["raw"]}],
               "text": "password='fake2 phrase'\nAuthorization: Bearer fake3\n"
                       "https://demo:fake4@example.test?token=fake5\n"
                       "-----BEGIN PRIVATE KEY-----\nfake6\n-----END PRIVATE KEY-----\n"
                       "ghp_fake7example"}
        clean = redact(raw)
        self.assertNotIn("fake", json.dumps(clean))
        self.assertNotIn("messages", clean["nested"][0])
        self.assertIn("fake1", json.dumps(raw))

    def test_transcript_and_metrics(self):
        content = json.dumps({"messages": ["private"], "input_tokens": 47,
                              "output_tokens": None, "token": "fake"})
        item = write_artifact(self.reg, "AL-001", "details.json", content)
        self.assertEqual(json.loads(read_artifact(self.reg, item["id"])),
                         {"input_tokens": 47, "output_tokens": None, "token": REDACTED})
        self.assertEqual(redact("User: private\nAssistant: reply"), REDACTED)
        self.assertEqual(redact([{"role": "user", "content": "private"}]), [REDACTED])

    def test_token_metric_allowlist_and_url_userinfo(self):
        metrics = dict(max_tokens=100, inputTokens=0, outputTokens=7, cachedInputTokens=None)
        self.reg.event("AL-001", "usage", metrics)
        self.assertEqual(json.loads(self.db.execute("SELECT details FROM events").fetchone()[0]), metrics)
        for key in metrics:
            for value in (0, 42, None):
                self.assertEqual(redact({key: value}), {key: value})
            for value in (-1, True, 1.5, "42", "private", {"value": 7}):
                self.assertEqual(redact({key: value}), {key: REDACTED})
        for key in ("token", "accessToken", "other_tokens", "max_tokens_extra"):
            self.assertEqual(redact({key: 42}), {key: REDACTED})
        for userinfo in ("private", "private:pass", "private%40example"):
            self.assertEqual(redact(f"see https://{userinfo}@host/path"),
                             f"see https://{REDACTED}@host/path")

    def source(self):
        path = self.base / "source"
        path.mkdir()
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        subprocess.run(["git", "init", "--quiet"], cwd=path, check=True, env=env)
        (path / "tracked").write_text("stage\n")
        subprocess.run(["git", "add", "tracked"], cwd=path, check=True, env=env)
        (path / "tracked").write_text("working\n")
        return path

    def test_opt_in_snapshot(self):
        path = self.source()
        (path / "new file").write_text("local\n")
        with self.assertRaises(ValueError):
            snapshot_changes(self.reg, "AL-001", path)
        item = snapshot_changes(self.reg, "AL-001", path, opt_in=True)
        data = json.loads(read_artifact(self.reg, item["id"]))
        self.assertIn("+stage", data["staged"])
        self.assertIn("+working", data["unstaged"])
        self.assertEqual(data["untracked"], {"new file": "local\n"})

    def test_refuse_unsafe_snapshots(self):
        path = self.source()
        for filename, data in (("new", b"\0"), ("new", b"api_key=synthetic"),
                               (".env", b"private"), ("tracked", b"\0"),
                               ("tracked", b"token=synthetic")):
            with self.subTest(filename=filename, data=data):
                file = path / filename
                file.write_bytes(data)
                with self.assertRaises(ValueError):
                    snapshot_changes(self.reg, "AL-001", path, opt_in=True)
                file.unlink()
        for file in (path / "new", path / "tracked"):
            file.symlink_to(self.base / "outside")
            with self.assertRaises(ValueError):
                snapshot_changes(self.reg, "AL-001", path, opt_in=True)
            file.unlink()
        self.assertIsNone(self.db.execute("SELECT * FROM artifacts").fetchone())

    def test_projection_permission_scoped_persistent_and_audited(self):
        self.assertFalse(self.reg.projection_enabled())
        with self.assertRaises(ValueError):
            self.reg.projection_consent(1)
        self.reg.projection_consent(True)
        self.assertTrue(self.open_registry().projection_enabled())
        self.assertFalse(self.open_registry(profile="WORK").projection_enabled())
        self.reg.projection_consent(False)
        self.assertFalse(self.reg.projection_enabled())
        self.assertEqual([json.loads(row[0]) for row in self.db.execute(
            "SELECT details FROM events WHERE kind='projection_consent' ORDER BY id")],
            [{"enabled": True}, {"enabled": False}])
        self.assertEqual(SCHEMA_VERSION, 1)
