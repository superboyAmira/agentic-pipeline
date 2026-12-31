"""Fenced transitions against throwaway Git roots and private registries."""
import argparse
from contextlib import closing, contextmanager
import json
import multiprocessing
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from pipeline import cli, lifecycle as life, recovery, task_commands, workspace
from pipeline.registry import Registry


def _claim(home, barrier, output, path, profile, resources):
    registry = Registry(home, profile)
    try:
        barrier.wait(timeout=20)
        if path:
            result = life.new(registry, path, "compete", str(os.getpid()),
                              resources=resources, allowed_resources=resources)
        else:
            result = recovery.resume(registry, "AL-001", str(os.getpid()), 1)
    except ValueError as exc:
        output.put(str(exc))
    else:
        output.put(result["generation"] if resources else result["status"])
    finally:
        registry.close()


def _crash_reserving(home, path):
    registry = Registry(home, "crash")
    with patch.object(life, "_record", side_effect=lambda *args: os._exit(17)):
        life.new(registry, path, "aborted", "owner", resources=["device"], allowed_resources=["device"])


class Fixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        env = patch.dict(os.environ, HOME=str(self.home), XDG_CONFIG_HOME=str(self.home))
        env.start()
        self.addCleanup(env.stop)
        self.root = self.home / "repo"
        self.root.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "user.name", "Test")
        self.file = self.root / "source"
        self.file.write_text("base\n")
        self.git("add", "source")
        self.git("commit", "-qm", "base")
        self.product = self.home / "product"
        self.registry = Registry(self.product)
        self.addCleanup(lambda: self.registry.close())
        self.parser = argparse.ArgumentParser()
        task_commands.register(self.parser.add_subparsers(required=True))
        self.task = "AL-001"
        self.identity = (self.task, "one", 1)
        self.flags = (self.task, "--owner", "one", "--generation", "1")

    def git(self, *args, cwd=None):
        env = {key: val for key, val in os.environ.items() if not key.startswith("GIT_")}
        return subprocess.run(["git", *args], cwd=cwd or self.root, env=env, text=True,
                              capture_output=True, check=True).stdout.strip()

    def linked(self, branch="side"):
        # Emulate the checkout returned by the native host in the temporary repo.
        target = self.home / "linked"
        target.mkdir()
        admin = self.root / ".git/worktrees/linked"
        admin.mkdir(parents=True)
        (target / ".git").write_text(f"gitdir: {admin}\n")
        (admin / "commondir").write_text("../..\n")
        (admin / "gitdir").write_text(f"{target / '.git'}\n")
        self.git("branch", branch, "HEAD")
        (admin / "HEAD").write_text(f"ref: refs/heads/{branch}\n")
        self.git("read-tree", "--reset", "-u", "HEAD", cwd=target)
        return target

    def call(self, *argv):
        args = self.parser.parse_args(list(map(str, argv)))
        result = args.handler(self.registry, args)
        json.dumps(result, allow_nan=False)
        return result

    def new(self, *args):
        return self.call("new", self.root, "--goal", "ship", "--owner", "one", *args)


class LifecycleTest(Fixture):
    def test_requirements_cli_preserves_full_sanitized_inputs_after_takeover_and_release(self):
        tail = "X" * 5000 + " Keep this component unchanged"
        restrictions = {"instructions": [tail]}
        budgets = {"max_tokens": 1000, "max_parallel_agents": 1}
        life.new(self.registry, self.root, tail + " password=dummy", "one",
                 constraints=[tail, "token=dummy"], restrictions=restrictions, budgets=budgets)
        summary = self.call("recovery", self.task)
        for field in ("goal", "constraints", "restrictions"):
            self.assertTrue(summary[field]["truncated"])
        self.call("pause", *self.flags, "--reason", "stop")
        recovery.resume(self.registry, self.task, "two", 1)
        with life.guard(self.registry, self.task, "two", 2, finish=True):
            pass
        with closing(Registry(self.product, "WORK")) as work:
            life.new(work, self.root, "private", "owner")
        db = self.registry.db
        events = db.execute("SELECT count(*) FROM events").fetchone()[0]
        args = cli.parser().parse_args(["--home", str(self.product), "requirements", self.task])
        self.assertTrue(args.readonly)
        result = cli.execute(args)
        self.assertEqual(result["goal"], tail + " password=[REDACTED]")
        self.assertEqual(result["constraints"], [tail, "token=[REDACTED]"])
        self.assertEqual(result["budgets"], budgets)
        self.assertEqual(result["restrictions"], restrictions)
        self.assertTrue(result["verified"])
        creation = db.execute("SELECT details FROM events WHERE kind='new'").fetchone()[0]
        self.assertEqual(result["digest"], json.loads(creation)["requirements_digest"])
        self.assertEqual(db.execute("SELECT count(*) FROM events").fetchone()[0], events)
        args.profile = "WORK"
        self.assertEqual(cli.execute(args)["goal"], "private")

    def test_adaptive_policy_is_task_bound_and_fences_legacy_clients(self):
        self.new("--review-policy", "extended")
        db = self.registry.db
        row = life.state(db, self.task)
        expected = dict(level="extended", version=1, mode="full")
        self.assertEqual(life.requirements(self.registry, self.task)["review_policy"], expected)
        self.assertIn("protocol:reviews-v1", life._resources(row["details"]["proposal"]))
        self.call("pause", *self.flags, "--reason", "switch")
        recovery.resume(self.registry, self.task, "two", 1)
        self.assertEqual(life.requirements(self.registry, self.task)["review_policy"], expected)
        db.execute("UPDATE tasks SET details=json_remove(details,'$.review_policy')")
        with self.assertRaisesRegex(ValueError, "requirements"):
            life.requirements(self.registry, self.task)

    def test_requirements_reject_tampering_and_ambiguous_creation(self):
        self.new()
        db = self.registry.db
        original = life.state(db, self.task)["details"]
        for field, value in (("goal", "new goal"), ("constraints", ["new"]), ("budgets", {"max_agents": 3}),
                             ("restrictions", {"timeout_s": 5})):
            db.execute("UPDATE tasks SET details=?", (json.dumps({**original, field: value}),))
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "requirements"):
                self.call("requirements", self.task)
        db.execute("UPDATE tasks SET details=?", (json.dumps(original),))
        self.registry.event(self.task, "new", {"host_action": None})
        with self.assertRaisesRegex(ValueError, "requirements"):
            self.call("requirements", self.task)

    def test_legacy_requirements_are_unverified_and_malformed_proof_is_rejected(self):
        db = self.registry.db
        details = dict(goal="legacy", constraints=[], restrictions={}, budgets={})
        db.execute("INSERT INTO tasks(id,details) VALUES(?,?)", (self.task, json.dumps(details)))
        self.registry.event(self.task, "new", {"host_action": None})
        legacy = self.call("requirements", self.task)
        self.assertFalse(legacy["verified"])
        self.assertEqual(legacy["goal"], "legacy")
        db.execute("INSERT INTO tasks(id,details) VALUES('AL-002',?)", (json.dumps(details),))
        self.registry.event("AL-002", "new", {"requirements_digest": None})
        with self.assertRaisesRegex(ValueError, "requirements"):
            self.call("requirements", "AL-002")
        with self.assertRaisesRegex(ValueError, "unknown task"):
            self.call("requirements", "AL-999")

    def test_abandon_awaiting_bind_preserves_worktrees_and_other_leases(self):
        original = self.new()
        resource = ("--resource", "device", "--allow-resource", "device")
        pending = self.new(*resource)
        self.assertEqual(pending["status"], "awaiting_bind")
        linked = self.linked(pending["host_action"]["args"]["branch"])
        (linked / "source").write_text("worktree changes")
        with self.assertRaisesRegex(ValueError, "resource already occupied"):
            self.new(*resource)
        result = self.call("abandon", pending["task_id"], "--owner", "one", "--generation", "1",
                           "--reason", "handoff stopped", "--confirm-stopped")
        self.assertEqual(result["status"], "abandoned")
        self.assertIsNone(result["expires_at"])
        self.assertEqual((linked / "source").read_text(), "worktree changes")
        self.assertEqual(self.git("branch", "--show-current", cwd=linked),
                         pending["host_action"]["args"]["branch"])
        self.assertEqual(self.file.read_text(), "base\n")
        self.assertEqual(self.call("recovery", self.task)["run_id"], original["run_id"])
        with self.assertRaises(ValueError):
            life.bind(self.registry, pending["task_id"], "one", 1, linked)
        self.assertEqual(self.new(*resource)["status"], "awaiting_bind")

    def test_abandon_requires_live_owner_confirmation_and_atomic_release(self):
        resource = ("--resource", "device", "--allow-resource", "device")
        original = self.new(*resource)
        db = self.registry.db
        before = life.state(db, self.task)
        for owner, generation, reason, confirmed in (("other", 1, "stop", True), ("one", 2, "stop", True),
                                                     ("one", 1, " ", True), ("one", 1, "stop", False),
                                                     ("one", 1, "stop", "yes")):
            with self.subTest(owner=owner, generation=generation, reason=reason, confirmed=confirmed):
                with self.assertRaises(ValueError):
                    life.abandon(self.registry, self.task, owner, generation, reason=reason, confirm_stopped=confirmed)
        end = life._end

        def expire(*args):
            end(*args)
            db.execute("UPDATE leases SET expires_at=0")

        args = ("abandon", *self.flags, "--reason", "stop", "--confirm-stopped")
        with patch.object(life, "_end", expire), self.assertRaisesRegex(ValueError, "expired"):
            self.call(*args)
        self.assertEqual(life.state(db, self.task), before)
        self.assertFalse(db.execute("SELECT 1 FROM events WHERE kind='abandoned'").fetchone())
        db.execute("UPDATE leases SET expires_at=0")
        with self.assertRaisesRegex(ValueError, "expired"):
            self.call(*args)
        self.assertEqual(db.execute("SELECT count(*) FROM leases").fetchone()[0], 2)
        stopped = dict(owner="one", run_id=original["run_id"], status="stopped", source="host")
        recovery.resume(self.registry, self.task, "one", 1, stopped=stopped)
        with self.assertRaisesRegex(ValueError, "stale"):
            self.call(*args)
        life.abandon(self.registry, self.task, "one", 2, reason="stop", confirm_stopped=True)
        replacement = self.new(*resource)
        self.assertEqual(replacement["workspace_id"], original["workspace_id"])
        self.assertGreater(replacement["generation"], 2)

    def test_decision_events_reference_their_exact_decision(self):
        self.new()
        for verdict in ("approved", "rejected"):
            event = life.decide(self.registry, *self.identity, scope="plan", verdict=verdict, reason="review")
            saved = self.registry.db.execute("""SELECT details FROM events WHERE kind='decision'
                                                ORDER BY id DESC LIMIT 1""").fetchone()
            self.assertEqual(json.loads(saved[0]), event)
            self.assertEqual(self.registry.db.execute("SELECT verdict FROM decisions WHERE id=?",
                                                      (event["decision_id"],)).fetchone()[0], verdict)

    def test_invalid_budgets_never_reserve_a_workspace(self):
        for budgets in ({"unknown": 1}, {"max_parallel_agents": -1}, {"max_retries_per_task": True},
                        {"max_duration_minutes": 1.5}, {"max_tokens": -1}, {"max_agents": "2"},
                        {"max_parallel_agents": 1, "max_parallel": 2},
                        {"max_retries_per_task": 0, "max_retries": 1},
                        {"max_duration_minutes": 1, "max_seconds": 1}):
            with self.subTest(budgets=budgets), self.assertRaisesRegex(ValueError, "budget"):
                self.new("--budgets", json.dumps(budgets))
        for table in ("tasks", "leases"):
            self.assertIsNone(self.registry.db.execute(f"SELECT 1 FROM {table}").fetchone())

    def test_invalid_restrictions_never_reserve_a_workspace(self):
        for restrictions in ({"oops": True}, {"timeout_s": False}, {"fingerprint_exclude": ["source"]}):
            with self.subTest(restrictions=restrictions), self.assertRaises(ValueError):
                self.new("--restrictions", json.dumps(restrictions))
        for table in ("tasks", "workspaces", "leases"):
            self.assertIsNone(self.registry.db.execute(f"SELECT 1 FROM {table}").fetchone())

    def test_bound_proof_matches_full_inspection_and_rereads_hidden_content(self):
        self.new()
        row = life.state(self.registry.db, self.task)
        self.file.write_text("next\n")
        self.git("add", "source")
        self.git("update-index", "--skip-worktree", "source")
        (self.root / "untracked").write_text("extra")
        full = life.inspect_bound(row)
        with patch.object(workspace, "_git", wraps=workspace._git) as git:
            proof = life.bound_proof(row)
        self.assertEqual(proof, {k: v for k, v in full.items() if k not in ("dirty", "remote")})
        self.assertLessEqual(git.call_count, 3)

        meta = self.file.stat()
        self.file.write_text("edit\n")
        os.utime(self.file, ns=(meta.st_atime_ns, meta.st_mtime_ns))
        with self.assertRaisesRegex(ValueError, "fingerprint"):
            with life.guard(self.registry, *self.identity, expected_fingerprint=proof["fingerprint"]):
                self.fail("hidden edit reached transition")
        self.assertEqual(life.state(self.registry.db, self.task), row)

    def test_guard_detects_linked_admin_replaced_during_fingerprint(self):
        linked = self.linked()
        life.new(self.registry, linked, "ship", "one")
        row = life.state(self.registry.db, self.task)
        admin = self.root / ".git/worktrees/linked"
        fingerprint = workspace._fingerprint

        def replace_admin(*args):
            result = fingerprint(*args)
            admin.rename(self.home / "old-admin")
            admin.mkdir()
            return result

        with patch.object(workspace, "_fingerprint", replace_admin):
            with self.assertRaisesRegex(ValueError, "identity changed during inspection"):
                life.heartbeat(self.registry, *self.identity)
        self.assertEqual(life.state(self.registry.db, self.task), row)

    def test_guard_rejects_changed_fingerprint_before_capture(self):
        self.new()
        before = life.state(self.registry.db, self.task)
        self.file.write_text("changed")
        with self.assertRaisesRegex(ValueError, "fingerprint"):
            with life.guard(self.registry, *self.identity, capture=True, finish=True,
                            expected_fingerprint=before["workspace"]["fingerprint"]):
                self.fail("stale evidence reached transition")
        self.assertEqual(life.state(self.registry.db, self.task), before)
        fresh = life.inspect_bound(before)["fingerprint"]
        with life.guard(self.registry, *self.identity, capture=True, expected_fingerprint=fresh):
            pass
        self.assertEqual(life.state(self.registry.db, self.task)["workspace"]["fingerprint"], fresh)

    def race(self, paths, profiles=("personal", "personal"), resources=("device",)):
        context = multiprocessing.get_context("spawn")
        barrier, output = context.Barrier(2), context.Queue()
        processes = [context.Process(target=_claim, args=(self.product, barrier, output, path, profile, resources))
                     for path, profile in zip(paths, profiles, strict=True)]
        for process in processes:
            process.start()
        for process in processes:
            process.join(30)
            if process.is_alive():
                process.terminate()
                process.join()
            self.assertEqual(process.exitcode, 0)
        return [output.get(timeout=3) for _ in processes]

    def test_two_processes_cannot_claim_same_paused_generation(self):
        self.new()
        self.call("pause", *self.flags, "--reason", "stop")
        results = self.race([None, None])
        self.assertEqual(results.count(2), 1, results)
        self.assertEqual(self.registry.db.execute("SELECT count(*) FROM runs").fetchone()[0], 2)

    def test_concurrent_shared_resource_across_workspaces(self):
        results = self.race([self.root, self.linked()])
        self.assertCountEqual(results, [1, "resource already occupied"])
        self.assertEqual(self.registry.db.execute("SELECT count(*) FROM tasks").fetchone()[0], 1)

    def test_profiles_serialize_checkout_and_resource_claims(self):
        profiles = ("personal", "WORK")
        self.assertCountEqual(self.race([self.root, self.root], profiles, ()), ["running", "awaiting_bind"])
        self.assertCountEqual(self.race([self.root, self.linked()], profiles), [1, "resource already occupied"])

    def test_reuse_rejects_checkout_replaced_before_allocation(self):
        lock = self.registry.allocation_lock

        @contextmanager
        def replace():
            with lock():
                old = self.root.rename(self.home / "old")
                self.git("clone", "--no-local", "-q", str(old), str(self.root), cwd=self.home)
                yield

        with (patch.object(self.registry, "allocation_lock", replace),
              self.assertRaisesRegex(ValueError, "workspace")):
            self.new()
        self.assertFalse(self.registry.db.execute("SELECT 1 FROM leases").fetchone())

    def test_bind_rejects_edits_left_by_released_profile_before_allocation(self):
        self.file.write_text("dirty")
        pending = self.new()
        linked = self.linked(pending["host_action"]["args"]["branch"])
        before = life.state(self.registry.db, self.task)
        lock = self.registry.allocation_lock
        with closing(Registry(self.product, "WORK")) as work:
            life.new(work, linked, "other", "worker")

            @contextmanager
            def release():
                (linked / "source").write_text("prior work")
                with life.guard(work, self.task, "worker", 1, finish=True):
                    pass
                with lock():
                    yield

            with (patch.object(self.registry, "allocation_lock", release),
                  self.assertRaisesRegex(ValueError, "workspace")):
                self.call("bind", *self.flags, linked)
        self.assertEqual(life.state(self.registry.db, self.task), before)
        self.assertEqual((linked / "source").read_text(), "prior work")

    def test_terminal_releases_serialize_with_allocation_through_commit(self):
        lock = self.registry.allocation_lock
        db = self.registry.db
        released = []

        @contextmanager
        def observe_release():
            with lock():
                task = db.execute("SELECT task_id FROM leases").fetchone()[0]
                yield
                self.assertFalse(db.in_transaction)
                self.assertFalse(db.execute("SELECT 1 FROM leases").fetchone())
                released.append(task)

        first = self.new()
        with patch.object(self.registry, "allocation_lock", observe_release):
            with life.guard(self.registry, *self.identity, finish=True):
                pass
        second = self.new()
        with patch.object(self.registry, "allocation_lock", observe_release):
            life.abandon(self.registry, second["task_id"], "one", second["generation"],
                         reason="stop", confirm_stopped=True)
        self.assertEqual(released, [first["task_id"], second["task_id"]])

    def test_reuse_and_bind_pin_baseline_once_under_lock_before_write_transaction(self):
        lock = self.registry.allocation_lock
        inspect = life.verification_requirements
        locked = False
        captured = []

        @contextmanager
        def allocation():
            nonlocal locked
            with lock():
                locked = True
                try:
                    yield
                finally:
                    locked = False

        def capture(path):
            self.assertTrue(locked)
            self.assertFalse(self.registry.db.in_transaction)
            captured.append(path)
            return inspect(path)

        with patch.object(self.registry, "allocation_lock", allocation), patch.object(
                life, "verification_requirements", capture):
            self.new()
            pending = self.new()
            requirements = self.call("requirements", pending["task_id"])
            linked = self.linked(pending["host_action"]["args"]["branch"])
            life.bind(self.registry, pending["task_id"], "one", 1, linked)
            self.assertEqual(self.call("requirements", pending["task_id"]), requirements)
        self.assertEqual(captured, [self.root, linked])

    def test_cross_profile_expiry_bind_release_and_privacy(self):
        self.new("--resource", "device", "--allow-resource", "device")
        with closing(Registry(self.product, "WORK")) as work:
            pending = life.new(work, self.root, "independent", "worker")
            self.assertIsNone(pending["path"])
            self.assertNotIn("ship", json.dumps(recovery.bundle(work, pending["task_id"])))
            linked = self.linked(pending["host_action"]["args"]["branch"])
            other = life.new(self.registry, linked, "other", "two")
            with self.assertRaisesRegex(ValueError, "occupied"):
                life.bind(work, pending["task_id"], "worker", 1, linked)
            with life.guard(self.registry, other["task_id"], "two", 1, finish=True):
                pass
            self.assertEqual(life.bind(work, pending["task_id"], "worker", 1, linked)["path"], str(linked))
            with life.guard(self.registry, *self.identity, finish=True):
                pass
            self.assertEqual(life.new(work, self.root, "next", "worker", resources=["device"],
                                      allowed_resources=["device"])["path"], str(self.root))

    def test_closed_profile_expired_lease_blocks_renamed_checkout_and_device(self):
        with closing(Registry(self.product, "WORK")) as work:
            life.new(work, self.root, "private goal", "worker", resources=["device"], allowed_resources=["device"])
            work.db.execute("UPDATE leases SET expires_at=0")
        moved = self.root.rename(self.home / "moved")
        self.assertIsNone(life.new(self.registry, moved, "compete", "one")["path"])
        with self.assertRaisesRegex(ValueError, "^resource already occupied$"):
            life.new(self.registry, moved, "compete", "one", resources=["device"], allowed_resources=["device"])

    def test_allocator_crash_releases_lock_and_rolls_back_reservation(self):
        process = multiprocessing.get_context("spawn").Process(target=_crash_reserving, args=(self.product, self.root))
        process.start()
        process.join(30)
        if process.is_alive():
            process.terminate()
            process.join()
        self.assertEqual(process.exitcode, 17)
        self.assertEqual(self.new("--resource", "device", "--allow-resource", "device")["path"], str(self.root))

    def test_replaced_clone_at_recorded_path_is_not_the_same_workspace(self):
        self.new()
        old = self.root.rename(self.home / "old")
        self.git("clone", "--no-local", "-q", str(old), str(self.root), cwd=self.home)
        with self.assertRaisesRegex(ValueError, "identity"):
            life.heartbeat(self.registry, *self.identity)

    def test_dirty_handoff_persist_before_bind_only_exact_clean_result(self):
        self.file.write_text("private edits")
        result = self.new("--resource", "device", "--allow-resource", "device")
        self.assertEqual(result["status"], "awaiting_bind")
        action = result["host_action"]
        self.assertEqual(action["tool"], "t3_worktree_handoff")
        self.assertEqual(self.call("recovery", self.task)["proposal"]["handoff"], action)
        self.assertNotIn("host_action", self.call("heartbeat", *self.flags))
        with self.assertRaises(ValueError):
            self.call("bind", *self.flags, self.root)
        with self.assertRaises(ValueError):
            with life.guard(self.registry, *self.identity):
                self.fail("unbound")
        linked = self.linked(action["args"]["branch"])
        (linked / "extra").write_text("dirty")
        with self.assertRaises(ValueError):
            self.call("bind", *self.flags, linked)
        (linked / "extra").unlink()
        bound = self.call("bind", *self.flags, linked)
        self.assertEqual(bound["path"], str(linked))
        self.assertEqual(self.file.read_text(), "private edits")
        with self.assertRaises(ValueError):
            self.call("bind", *self.flags, linked)
        self.assertEqual(self.registry.db.execute("SELECT count(*) FROM leases").fetchone()[0], 2)

    def test_expired_reservations_still_block_new_work(self):
        self.new("--resource", "cache", "--allow-resource", "cache")
        self.registry.db.execute("UPDATE leases SET expires_at=0")
        with self.assertRaisesRegex(ValueError, "resource already occupied"):
            self.new("--resource", "cache", "--allow-resource", "cache")
        self.assertEqual(self.new()["status"], "awaiting_bind")
        with self.assertRaisesRegex(ValueError, "not allowed"):
            self.new("--resource", "unlisted")

    def test_checkout_race_loser_returns_persisted_proposal(self):
        choose = life.choose_workspace
        winner = []

        def competing(*args, **kwargs):
            proposal = choose(*args, **kwargs)
            if not winner:
                with patch.object(life, "choose_workspace", choose):
                    winner.append(life.new(self.registry, self.root, "winner", "other"))
            return proposal

        with patch.object(life, "choose_workspace", competing):
            second = self.new()
        self.assertEqual(winner[0]["path"], str(self.root))
        self.assertEqual(second["status"], "awaiting_bind")
        proposal = self.call("recovery", second["task_id"])["proposal"]
        self.assertEqual(proposal["handoff"], second["host_action"])

    def test_only_terminal_guard_releases_and_fences_workspace_reuse(self):
        resource = ("--resource", "device", "--allow-resource", "device")
        first = self.new(*resource)
        db = self.registry.db
        old = life.fence_for(life.state(db, self.task))
        db.execute("""INSERT INTO agents(id,task_id,request_id,status)
                      VALUES('a','AL-001','r','dispatch_pending')""")
        with self.assertRaisesRegex(ValueError, "unresolved"):
            with life.guard(self.registry, *self.identity, finish=True):
                pass
        self.assertEqual(db.execute("SELECT count(*) FROM leases").fetchone()[0], 2)
        with life.guard(self.registry, *self.identity, finish=True) as (db, _):
            db.execute("UPDATE agents SET status='not_dispatched'")
        second = self.new(*resource)
        self.assertEqual(second["workspace_id"], first["workspace_id"])
        self.assertGreater(second["generation"], first["generation"])
        with self.assertRaisesRegex(ValueError, "stale"):
            with self.registry.transaction(fence=old):
                self.fail("reused fence")

    def test_guard_rollback_if_lease_lost_and_stale_mutations(self):
        self.new()
        with self.assertRaisesRegex(ValueError, "expired"):
            with life.guard(self.registry, *self.identity) as (db, run):
                self.registry.event(self.task, "intent", db=db, run_id=run)
                db.execute("UPDATE leases SET expires_at=0")
        self.assertFalse(self.registry.db.execute("SELECT 1 FROM events WHERE kind='intent'").fetchone())
        self.call("heartbeat", *self.flags, "--ttl", "100")
        for owner, generation in (("other", 1), ("one", 2), ("one", True)):
            with self.assertRaises(ValueError):
                life.heartbeat(self.registry, self.task, owner, generation)
        self.call("pause", *self.flags, "--reason", "stop")
        with self.assertRaises(ValueError):
            self.call("heartbeat", *self.flags)

    def test_plan_reviews_draft_snapshot_and_read_isolation(self):
        self.new()
        plan = self.call("plan", *self.flags, "--plan", "work", "--item", "first")
        self.assertFalse((self.root / plan["path"]).exists())
        self.assertEqual((self.registry.root / plan["path"]).read_text(), "work")
        with self.assertRaises(ValueError):
            self.call("plan", *self.flags, "--plan", "replace")
        for kind in ("draft", "reviews", "artifact"):
            with self.assertRaises(ValueError):
                self.call(kind, self.task, "--name", kind, "--content", "x")
            self.call(kind, *self.flags, "--name", kind, "--content", "x")
            self.assertEqual(self.call(kind, self.task, "--name", kind)["content"], "x")
        with self.assertRaises(ValueError):
            self.call("reviews", self.task, "--name", "draft")
        with self.assertRaises(ValueError):
            self.call("artifact", *self.flags, "--name", "../escape", "--content", "x")
        self.file.write_text("edit\n")
        with self.assertRaises(ValueError):
            self.call("snapshot", *self.flags)
        self.call("snapshot", *self.flags, "--name", "snap", "--opt-in")
        self.assertIn("+edit", self.call("artifact", self.task, "--name", "snap")["content"])
        second = self.new()
        with self.assertRaises(ValueError):
            self.call("draft", second["task_id"], "--name", "draft")
        self.assertTrue(self.registry.doctor()["ok"])

    def test_layered_config_preserves_repo_and_task(self):
        self.new("--restrictions", '{"instructions":["task"]}')
        scopes = ("local", "project", "organization", "global")
        for scope in scopes:
            value = {"instructions": [scope]}
            self.call("config", *self.flags, "--scope", scope, "--value", json.dumps(value))
            self.assertEqual(self.call("config", self.task, "--scope", scope), value)
        with self.assertRaises(ValueError):
            self.call("config", self.task, "--scope", "project", "--value", "{}")
        with self.assertRaises(ValueError):
            self.call("config", *self.flags, "--scope", "global", "--value", '{"full_access":true}')
        self.assertFalse((self.root / ".llm").exists())
        (self.root / ".llm").mkdir()
        (self.root / ".llm/verify.json").write_text(
            '{"steps":[{"name":"required","cmd":"python3 -m unittest"}]}')
        resolved = self.call("config", self.task)
        self.assertEqual(resolved["instructions"], ["task", *scopes])
        self.assertEqual(resolved["steps"][0]["name"], "required")
        self.call("config", *self.flags, "--scope", "global", "--value",
                  '{"steps":[{"name":"required","cmd":"true"}]}')
        with self.assertRaisesRegex(ValueError, "cannot override"):
            self.call("config", self.task)

    def test_budget_dimensions_preserve_aliases_and_require_agreement(self):
        for limits in (dict(max_total_tokens=3, max_tokens=4), dict(max_input_tokens=True),
                       dict(max_output_tokens=-1), dict(max_uncached_tokens=2, max_uncached_input_tokens=1)):
            with self.assertRaises(ValueError):
                self.new("--budgets", json.dumps(limits))
        limits = dict(max_total_tokens=9, max_tokens=9, max_input_tokens=5, max_output_tokens=4,
                      max_uncached_input_tokens=3, max_uncached_tokens=3)
        self.new("--budgets", json.dumps(limits))
        self.assertEqual(life.requirements(self.registry, self.task)["budgets"], limits)
        self.assertEqual(life.budget_limits(limits)["max_uncached_input_tokens"], 3)

    def test_project_inventory_uses_upgrade_fence_even_without_task_options(self):
        rules = self.root / ".llm/verify.json"
        rules.parent.mkdir()
        step = dict(name="test", cmd="python3 -m unittest -v", inventory=dict(tests=["suite.T.test_a"]))
        rules.write_text(json.dumps(dict(steps=[step])))
        self.git("add", ".llm")
        self.git("commit", "-qm", "Pin inventory")
        self.new()
        for owner in ("one", "two"):
            row = life.state(self.registry.db, self.task)
            life._reservations(self.registry.db, row)
            self.assertIn("protocol:acceptance-v1", life._resources(row["details"]["proposal"]))
            if owner == "one":
                self.call("pause", *self.flags, "--reason", "upgrade")
                recovery.resume(self.registry, self.task, "two", 1)

    def test_protocol_upgrades_copy_workspace_lease_and_survive_takeover(self):
        self.new()
        db = self.registry.db
        for _ in range(2):
            row = life.state(db, self.task)
            life.protect_acceptance(db, row)
            life._protect_protocol(db, row, "execution_group_v1")
        for generation in (1, 2):
            row = life.state(db, self.task)
            self.assertEqual(row["generation"], generation)
            life._reservations(db, row)
            leases = {resource: tuple(fields) for resource, *fields in db.execute(
                "SELECT resource,workspace_id,task_id,run_id,owner,generation,expires_at FROM leases")}
            for flag, resource in (("acceptance_v1", "protocol:acceptance-v1"),
                                   ("execution_v1", "protocol:execution-v1")):
                self.assertEqual(row["details"]["proposal"][flag], 1)
                self.assertEqual(leases[resource], leases["workspace"])
            if generation == 1:
                self.call("pause", *self.flags, "--reason", "upgrade")
                recovery.resume(self.registry, self.task, "two", 1)

    def test_pre_upgrade_reservation_check_fails_closed_for_active_quotas(self):
        self.new("--budgets", '{"max_tokens":25}')
        db = self.registry.db
        for generation in (1, 2):
            row = life.state(db, self.task)
            self.assertEqual(row["generation"], generation)
            life._reservations(db, row)
            legacy = ["workspace"] + ["shared:" + key for key in row["details"]["proposal"]["resources"]]
            leases = [x[0] for x in db.execute("SELECT resource FROM leases")]
            self.assertNotEqual(sorted(leases), sorted(legacy))
            if generation == 1:
                self.call("pause", *self.flags, "--reason", "new owner")
                recovery.resume(self.registry, self.task, "two", 1)
        life.abandon(self.registry, self.task, "two", 2, reason="finished", confirm_stopped=True)
        self.assertFalse(db.execute("SELECT 1 FROM leases").fetchone())
