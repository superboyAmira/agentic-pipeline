"""Workspace selection, host-result verification and freshness in temporary Git roots."""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from pipeline.workspace import (_content, check_resources, choose_workspace, inspect_linked_child, inspect_workspace,
                                reconcile_workspace, verify_workspace)


class WorkspaceTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.root = self.home / "repo"
        self.root.mkdir()
        env = patch.dict(os.environ, HOME=str(self.home), XDG_CONFIG_HOME=str(self.home))
        env.start()
        self.addCleanup(env.stop)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        self.tracked = self.root / "tracked"
        self.tracked.write_bytes(b"base")
        self.git("add", "tracked")
        self.git("commit", "-q", "-m", "base")
        self.head = self.git("rev-parse", "HEAD")

    def git(self, *args, cwd=None):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        return subprocess.run(["git", *args], cwd=cwd or self.root, env=env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def linked_fixture(self, branch):
        # Simulate the host's returned checkout using Git's linked-worktree layout.
        # Only committed blobs are materialized, even if the source index is dirty.
        linked = self.home / "linked"
        linked.mkdir()
        admin = self.root / ".git/worktrees/linked"
        admin.mkdir(parents=True)
        (linked / ".git").write_text(f"gitdir: {admin}\n")
        (admin / "commondir").write_text("../..\n")
        (admin / "gitdir").write_text(f"{linked / '.git'}\n")
        self.git("branch", branch, self.head)
        (admin / "HEAD").write_text(f"ref: refs/heads/{branch}\n")
        self.git("read-tree", "--reset", "-u", "HEAD", cwd=linked)
        return linked

    def snapshot(self):
        return inspect_workspace(self.root)

    def test_linked_child_requires_canonical_bidirectional_registration(self):
        linked = self.linked_fixture("side")
        parent = self.snapshot()
        child = inspect_linked_child(parent, linked, "side")
        alias = self.home / "alias"
        alias.symlink_to(linked)
        for path, branch in ((alias, "side"), (self.root, "main"), (linked, "wrong"),
                             (linked / "missing", "side")):
            with self.subTest(path=path, branch=branch), self.assertRaises(ValueError):
                inspect_linked_child(parent, path, branch)
        (linked / "tracked").write_text("change")
        with self.assertRaisesRegex(ValueError, "dirty"):
            inspect_linked_child(parent, linked, "side")
        self.assertNotEqual(inspect_linked_child(parent, linked, "side", recorded=child)["fingerprint"],
                            child["fingerprint"])
        (self.root / ".git/worktrees/linked/gitdir").write_text(str(self.root / ".git"))
        with self.assertRaisesRegex(ValueError, "registration"):
            inspect_linked_child(parent, linked, "side", recorded=child)

    def test_git_inspection_timeout_is_bounded(self):
        with patch("pipeline.workspace.subprocess.run", side_effect=subprocess.TimeoutExpired("git", 1)) as run:
            with self.assertRaisesRegex(ValueError, "timed out"):
                self.snapshot()
        self.assertTrue(0 < run.call_args.kwargs["timeout"] <= 60)

    def test_inspection_batches_git_reads_and_preserves_fingerprint(self):
        staged = self.root / "? staged\tfile"
        staged.write_bytes(b"staged")
        self.git("add", staged.name)
        staged.unlink()
        untracked = self.root / "? untracked\nfile"
        untracked.write_bytes(b"extra")
        (self.root / ".git/info/exclude").write_text("ignored\n")
        (self.root / "ignored").write_bytes(b"ignored")

        # Existing snapshots frame the entire raw index as one field.
        index = self.git("ls-files", "--stage", "-v", "-z").encode()
        fields = [self.head.encode(), b"main", index]
        for name in sorted(os.fsencode(p.name) for p in (self.tracked, staged, untracked)):
            fields.extend((name, _content(self.root, name)))
        expected = hashlib.sha256(b"".join(len(f).to_bytes(8, "big") + f for f in fields))
        with patch("pipeline.workspace.subprocess.run", wraps=subprocess.run) as run:
            state = self.snapshot()
        self.assertEqual(state["fingerprint"], expected.hexdigest())
        self.assertLessEqual(run.call_count, 5)

    def test_single_pass_tree_matches_legacy_stage_and_content_framing(self):
        from pipeline import workspace
        self.git("update-index", "--assume-unchanged", "tracked")
        self.tracked.write_bytes(b"edit")
        extra = self.root / "? untracked"
        extra.write_bytes(b"other")
        extra.chmod(0o640)
        self.tracked.chmod(0o600)
        meta = self.git("ls-files", "--stage", "-v", "-z").encode().split(b"\t")[0]
        def expected(path, stage):
            content = b"file:%o:" % (path.stat().st_mode & 0o7777) + hashlib.sha256(path.read_bytes()).digest()
            return hashlib.sha256(stage + b"\0" + content).hexdigest()
        tree = []
        with patch.object(workspace, "_content", wraps=_content) as reads:
            proof = inspect_workspace(self.root, proof_only=True, tree=tree)
        self.assertEqual(reads.call_count, 2)
        self.assertEqual(dict(tree), {extra.name: expected(extra, b""), "tracked": expected(self.tracked, meta)})
        self.assertEqual(proof["fingerprint"], self.snapshot()["fingerprint"])
        self.assertNotIn("dirty", proof)
        self.assertNotIn("remote", proof)

    def test_newline_in_root_keeps_directory_identity_and_rejects_nested_paths(self):
        self.root = self.root.rename(self.home / "repo with\nnewline")
        state = self.snapshot()
        self.assertEqual(state["path"], str(self.root))
        self.assertEqual(state["common_dir"], str(self.root / ".git"))
        self.assertEqual(state["head"], self.head)
        nested = self.root / "nested"
        nested.mkdir()
        with self.assertRaisesRegex(ValueError, "workspace root"):
            inspect_workspace(nested)

    def test_skip_worktree_is_dirty_even_when_status_is_clean(self):
        self.git("update-index", "--skip-worktree", "tracked")
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertTrue(self.snapshot()["dirty"])

    def test_clean_reuse_inspection_is_read_only(self):
        index = self.root / ".git/index"
        before = index.stat().st_mtime_ns
        state = self.snapshot()
        self.assertEqual(state["path"], str(self.root))
        self.assertEqual(state["common_dir"], str(self.root / ".git"))
        self.assertEqual((state["head"], state["branch"], state["dirty"]), (self.head, "main", False))
        self.assertIsNone(state["remote"])
        proposal = choose_workspace(self.root, [self.home / "other"])
        self.assertEqual((proposal["mode"], proposal["base_sha"]), ("reuse", self.head))
        self.assertIsNone(proposal["handoff"])
        self.assertEqual(verify_workspace(self.root, proposal), state)
        self.assertEqual(before, index.stat().st_mtime_ns)
        self.assertFalse((self.root / ".llm").exists())
        with self.assertRaises(ValueError):
            verify_workspace(self.root, proposal, occupied=True)
        self.tracked.write_text("dirty")
        with self.assertRaises(ValueError):
            verify_workspace(self.root, proposal)

    def test_missing_unborn_and_nonroot_checkout_rejected(self):
        (self.root / "sub").mkdir()
        empty = self.home / "unborn"
        empty.mkdir()
        self.git("init", "-q", cwd=empty)
        for path in (self.home, self.root / "sub", self.root / "absent", self.tracked, empty):
            with self.subTest(path=path), self.assertRaises(ValueError):
                inspect_workspace(path)

    def test_ambient_git_variables_cannot_redirect_inspection(self):
        with patch.dict(os.environ, GIT_DIR=str(self.home), GIT_WORK_TREE=str(self.home),
                        GIT_INDEX_FILE=str(self.home / "wrong")):
            self.assertFalse(self.snapshot()["dirty"])

    def test_hidden_index_changes_cannot_be_reused(self):
        self.git("update-index", "--assume-unchanged", "tracked")
        self.tracked.write_text("invisible")
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(choose_workspace(self.root, False)["mode"], "worktree")

    def test_remote_is_sanitized(self):
        for url, expected in (
            ("https://user:password@example.org:8080/org/repo.git?token=secret#ref",
             "https://example.org:8080/org/repo.git"),
            ("ssh://user@example.org:2222/org/repo.git", "ssh://example.org:2222/org/repo.git"),
            ("git@example.org:org/repo.git", "example.org:org/repo.git"),
            ("file:///private/user/local.git", None),
        ):
            with self.subTest(remote=expected):
                self.git("config", "remote.origin.url", url)
                self.assertEqual(self.snapshot()["remote"], expected)

    def test_stage_and_working_tree_are_independent_inputs(self):
        baseline = self.snapshot()
        self.tracked.write_bytes(b"edit")
        unstaged = self.snapshot()
        self.git("add", "tracked")
        staged = self.snapshot()
        self.tracked.write_bytes(b"base")
        restored = self.snapshot()
        self.tracked.unlink()
        deleted = self.snapshot()
        states = [baseline, unstaged, staged, restored, deleted]
        self.assertEqual(len({s["fingerprint"] for s in states}), len(states))
        self.assertTrue(all(s["dirty"] for s in states[1:]))

    def test_untracked_content_paths_and_link_targets(self):
        path = self.root / "line\nbreak"
        path.write_bytes(b"one")
        fingerprints = [self.snapshot()["fingerprint"]]
        path.write_bytes(b"two")
        fingerprints.append(self.snapshot()["fingerprint"])
        path.rename(self.root / "renamed")
        fingerprints.append(self.snapshot()["fingerprint"])
        outside = self.home / "outside"
        outside.write_text("outside")
        path.symlink_to(outside)
        fingerprints.append(self.snapshot()["fingerprint"])
        outside.write_text("new")
        self.assertEqual(self.snapshot()["fingerprint"], fingerprints[-1])
        path.unlink()
        path.symlink_to("missing")
        fingerprints.append(self.snapshot()["fingerprint"])
        self.assertEqual(len(set(fingerprints)), len(fingerprints))

    def test_tracked_link_and_replaced_directory(self):
        directory = self.root / "dir"
        directory.mkdir()
        (directory / "file").write_text("tracked")
        link = self.root / "link"
        link.symlink_to("one")
        self.git("add", ".")
        initial = self.snapshot()["fingerprint"]
        link.unlink()
        link.symlink_to("two")
        self.assertNotEqual(initial, self.snapshot()["fingerprint"])
        directory.rename(self.home / "outside")
        directory.symlink_to(self.home / "outside")
        fingerprint = self.snapshot()["fingerprint"]
        (directory / "file").write_text("external change")
        self.assertEqual(self.snapshot()["fingerprint"], fingerprint)

    def test_branch_and_head_identify_the_same_content(self):
        initial = self.snapshot()
        self.git("switch", "-q", "-c", "new")
        other = self.snapshot()
        self.git("commit", "--allow-empty", "-q", "-m", "empty")
        latest = self.snapshot()
        self.assertEqual(len({x["fingerprint"] for x in (initial, other, latest)}), 3)
        self.git("switch", "--detach", "-q")
        self.assertIsNone(self.snapshot()["branch"])
        self.assertEqual(choose_workspace(self.root, False)["mode"], "worktree")

    def test_occupied_checkout_requests_host_handoff(self):
        alias = self.home / "alias"
        alias.symlink_to(self.root)
        for occupied in (True, [alias], {str(self.root)}):
            with self.subTest(occupied=occupied):
                proposal = choose_workspace(self.root, occupied)
                self.assertEqual(proposal["mode"], "worktree")
                self.assertIsNone(proposal["path"])
                self.assertEqual(proposal["handoff"], {
                    "tool": "t3_worktree_handoff",
                    "args": {"branch": proposal["branch"], "baseRef": self.head,
                             "runSetupScript": False, "startFromOrigin": False},
                })
                self.assertNotEqual(proposal["branch"], "main")
        self.assertFalse((self.root / ".git/worktrees").exists())

    def test_dirty_checkout_no_transfer_and_host_verification(self):
        self.tracked.write_text("staged")
        self.git("add", "tracked")
        self.tracked.write_text("working")
        (self.root / "private").write_text("untracked")
        original = self.snapshot()
        proposal = choose_workspace(self.root, False)
        self.assertEqual(proposal["mode"], "worktree")
        with self.assertRaises(ValueError):
            verify_workspace(self.root, proposal)
        linked = self.linked_fixture(proposal["branch"])
        actual = verify_workspace(linked, proposal)
        self.assertFalse(actual["dirty"])
        self.assertEqual(actual["common_dir"], original["common_dir"])
        self.assertEqual((linked / "tracked").read_bytes(), b"base")
        self.assertFalse((linked / "private").exists())
        self.assertEqual(self.snapshot(), original)
        for field in ("branch", "base_sha", "common_dir"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                verify_workspace(linked, {**proposal, field: "unexpected"})
        (linked / "tracked").write_bytes(b"edit")
        with self.assertRaises(ValueError):
            verify_workspace(linked, proposal)

    def test_resume_reconciles_only_recorded_checkout(self):
        self.tracked.write_bytes(b"edit")
        recorded = self.snapshot()
        self.assertEqual(reconcile_workspace(recorded), recorded)
        self.tracked.write_bytes(b"more")
        with self.assertRaises(ValueError):
            reconcile_workspace(recorded)
        with self.assertRaises(ValueError):
            reconcile_workspace({**recorded, "path": str(self.home / "gone")})

    def test_replaced_root_with_original_git_dir_is_not_the_same_checkout(self):
        proposal = choose_workspace(self.root, False)
        original = verify_workspace(self.root, proposal)
        old = self.root.rename(self.home / "old")
        self.root.mkdir()
        for path in old.iterdir():
            path.rename(self.root / path.name)
        self.assertEqual(self.snapshot()["git_dir_id"], original["git_dir_id"])
        with self.assertRaises(ValueError):
            verify_workspace(self.root, proposal)
        with self.assertRaisesRegex(ValueError, "identity"):
            reconcile_workspace(original)

    def test_replaced_linked_administrative_directory_fails_even_with_same_common_dir(self):
        linked = self.linked_fixture("topic")
        recorded = inspect_workspace(linked)
        admin = self.root / ".git/worktrees/linked"
        old = admin.rename(self.home / "old-admin")
        shutil.copytree(old, admin)
        current = inspect_workspace(linked)
        for key in ("root_id", "common_dir_id", "head", "fingerprint"):
            self.assertEqual(current[key], recorded[key])
        with self.assertRaisesRegex(ValueError, "identity"):
            reconcile_workspace(recorded)

    def test_independent_isolation_uses_default_not_local_topic(self):
        self.git("switch", "-q", "-c", "topic")
        self.git("commit", "--allow-empty", "-q", "-m", "topic")
        self.assertEqual(choose_workspace(self.root, True)["base_sha"], self.head)
        self.git("remote", "add", "origin", "https://example.org/repo.git")
        with self.assertRaises(ValueError):
            choose_workspace(self.root, True)
        self.git("update-ref", "refs/remotes/origin/stable", self.head)
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/stable")
        proposal = choose_workspace(self.root, True)
        self.assertEqual(proposal["base_sha"], self.head)
        self.assertEqual(proposal["handoff"]["args"]["baseRef"], "origin/stable")
        self.assertTrue(proposal["handoff"]["args"]["startFromOrigin"])

    def test_dependent_work_requires_base_and_integration(self):
        for base, integration in ((None, "stack"), ("main", None), ("main", " "),
                                  ("--help", "stack"), ("unknown", "stack")):
            with self.subTest(base=base, integration=integration), self.assertRaises(ValueError):
                choose_workspace(self.root, True, base, True, integration=integration)
        self.git("commit", "--allow-empty", "-q", "-m", "later")
        proposal = choose_workspace(self.root, False, self.head, True, integration="stack")
        self.assertEqual(proposal["base_sha"], self.head)
        self.assertEqual(proposal["integration"], "stack")
        self.assertEqual(proposal["mode"], "worktree")
        self.assertFalse(proposal["handoff"]["args"]["startFromOrigin"])

    def test_resources_require_explicit_allow_list_and_availability(self):
        self.assertEqual(check_resources(["db", "port"], ["port", "db"], ["other"]), ["db", "port"])
        for allowed, busy in (([], []), (["*"], []), (["db"], ["db"])):
            with self.subTest(allowed=allowed, busy=busy), self.assertRaises(ValueError):
                choose_workspace(self.root, False, resources=["db"], allowed_resources=allowed,
                                 occupied_resources=busy)
