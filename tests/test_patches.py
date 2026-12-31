"""Individual evidence in disposable linked checkout fixtures, without T3."""
from contextlib import closing
from copy import deepcopy
import hashlib
import json
import os
import stat
from unittest.mock import patch

from pipeline import checks, patches, workspace
from pipeline.registry import Registry
from tests.git_fixtures import Sha256GitMixin
from tests.test_dispatch import PipelineFixture
from tests.test_t3 import settled


def digest(data):
    return hashlib.sha256(data).hexdigest()


class PatchFixture(PipelineFixture):
    def setUp(self):
        super().setUp()
        (self.root / "remove").write_text("old\n")
        self.git("add", "remove")
        self.git("commit", "-qm", "more")
        self.run_task()
        self.child = self.linked()
        self.source = self.child / "source"
        self.host = dict(
            parent_thread_id="parent",
            status=dict(taskId="host-task", childThreadId="child", childRunId="child-run", status="running"),
            thread=dict(threadId="child", latestRunId="child-run", parentThreadId="parent",
                        relationshipToParent="subagent", worktreePath=str(self.child), branch="side"),
            recent_runs=[dict(runId="child-run")],
        )
        self.baseline = patches.clean_base(workspace.inspect_workspace(self.root))
        self.request = "pipeline:request"

    def start(self, **options):
        args = dict(request_id=self.request, baseline=self.baseline, scope=["source"],
                    host=self.host, only=["test"])
        self.start_id = self.invoke(patches.start_patch, **{**args, **options})
        self.host["status"].update(settled())

    def capture(self, **options):
        args = dict(request_id=self.request, start_id=self.start_id, host=self.host)
        self.artifact = self.invoke(patches.capture_patch, **{**args, **options})

    def read(self, registry=None, **options):
        args = dict(request_id=self.request, start_id=self.start_id, artifact_id=self.artifact)
        return patches.read_patch(registry or self.registry, self.task, **{**args, **options})

    def round_trip(self):
        self.start(scope=["source", "new dir/other", "remove", "added"])
        self.source.write_text("staged\n")
        (self.child / "added").write_bytes(b"")
        self.git("add", "source", "added", cwd=self.child)
        self.source.write_bytes(b"final\n")
        self.source.chmod(0o755)
        (self.child / "new dir").mkdir()
        (self.child / "new dir/other").write_bytes("utf-8: café\r\n".encode())
        (self.child / "remove").unlink()
        self.capture()
        result = self.read()
        self.assertEqual(result["fingerprint"], workspace.inspect_workspace(self.child)["fingerprint"])
        self.assertEqual(result["checks"][0]["name"], "test")
        files = {f["path"]: f for f in result["files"]}
        self.assertEqual(sorted(files), ["added", "new dir/other", "remove", "source"])
        self.assertEqual(files["source"]["before"]["sha256"], digest(b"base\n"))
        self.assertEqual(files["source"]["index"]["sha256"], digest(b"staged\n"))
        self.assertEqual(files["source"]["after"], dict(mode=0o755, sha256=digest(b"final\n")))
        self.assertEqual(files["source"]["text"], "final\n")
        self.assertIsNone(files["new dir/other"]["before"])
        self.assertIsNone(files["new dir/other"]["index"])
        self.assertEqual(files["new dir/other"]["text"], "utf-8: café\r\n")
        self.assertIsNone(files["added"]["before"])
        self.assertEqual(files["added"]["text"], "")
        self.assertEqual(files["remove"]["before"]["sha256"], digest(b"old\n"))
        self.assertIsNone(files["remove"]["after"])
        self.assertIsNone(files["remove"]["text"])
        self.assertEqual(self.file.read_bytes(), b"base\n")
        self.assertFalse(workspace.inspect_workspace(self.root)["dirty"])


class PatchTests(PatchFixture):
    def test_interrupted_receipt_reuses_exact_artifacts_and_rejects_later_changes(self):
        self.start()
        start_id = self.start_id
        self.source.write_text("new\n")
        self.start()
        self.assertEqual(start_id, self.start_id)
        self.capture()
        artifact = self.artifact
        with patch.object(checks, "run_checks", side_effect=AssertionError):
            self.capture()
            self.assertEqual(artifact, self.artifact)
            self.source.write_text("later\n")
            with self.assertRaisesRegex(ValueError, "previously checked"):
                self.capture()

    def test_index_unstaged_add_delete_and_modes(self):
        self.assertEqual(len(self.baseline["head"]), 40)
        self.round_trip()

    def test_binding_requires_native_parent_thread_and_run(self):
        for key, field in (("thread", "threadId"), ("thread", "latestRunId"),
                           ("thread", "parentThreadId"), ("thread", "relationshipToParent"),
                           ("status", "childRunId"), ("status", "childThreadId")):
            host = deepcopy(self.host)
            host[key][field] = "other"
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "binding"):
                self.start(host=host)
        with self.assertRaisesRegex(ValueError, "binding"):
            self.start(host=dict(self.host, recent_runs=[]))
        self.host["thread"].pop("worktreePath")
        self.host["status"]["summary"] = str(self.child)
        with self.assertRaisesRegex(ValueError, "binding"):
            self.start()

    def test_wrong_baseline_or_dirty_start(self):
        for key in ("fingerprint", "head"):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "baseline"):
                self.start(baseline={**self.baseline, key: "stale"})
        self.source.chmod(0o600 if stat.S_IMODE(self.source.stat().st_mode) != 0o600 else 0o644)
        with self.assertRaisesRegex(ValueError, "exact parent"):
            self.start()
        self.file.write_text("dirty\n")
        with self.assertRaisesRegex(ValueError, "dirty parent"):
            patches.clean_base(workspace.inspect_workspace(self.root))
        with self.assertRaisesRegex(ValueError, "dirty parent"):
            self.start()

    def test_clean_base_rejects_mode_change_even_if_git_status_hides_it(self):
        self.git("config", "core.filemode", "false")
        self.file.chmod(0o755)
        with self.assertRaisesRegex(ValueError, "executable"):
            patches.clean_base(workspace.inspect_workspace(self.root))

    def test_pinned_child_and_settlement_required(self):
        self.start()
        self.source.write_text("change")
        for changes in (dict(taskId="different"), dict(status="failed"), dict(hasPendingChildRuns=True)):
            host = dict(self.host, status={**self.host["status"], **changes})
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.capture(host=host)
        with self.assertRaises(ValueError):
            self.capture(request_id="different")
        self.child.rename(self.home / "lost")
        with self.assertRaises(ValueError):
            self.capture()

    def test_changed_child_head_and_parent_drift(self):
        self.start()
        self.source.write_text("change")
        self.file.write_text("parent drift")
        with self.assertRaisesRegex(ValueError, "parent drift"):
            self.capture()
        self.file.write_text("base\n")
        self.git("commit", "--allow-empty", "-qm", "drift", cwd=self.child)
        with self.assertRaisesRegex(ValueError, "HEAD"):
            self.capture()

    def test_rejects_unsafe_scope_and_untrusted_checks(self):
        for scope in (["../source"], ["/source"], ["a//b"], ["a", "a/b"], ["a", "A"],
                      ["café", "CAFE\u0301/sub"], ["Straße", "STRASSE"], ["a/b", "A"],
                      ["α\u0345\u0300", "α\u0300\u0345"],
                      [".git/config"], [".env"], ["credentials/file"], ["bad\\path"]):
            with self.subTest(scope=scope), self.assertRaises(ValueError):
                self.start(scope=scope)
        for only in ([], ["not-approved"], ["test", "test"]):
            with self.subTest(only=only), self.assertRaisesRegex(ValueError, "unauthorized"):
                self.start(only=only)
        with patch.object(patches.policy, "preflight", return_value=[dict(reason="blocked")]), self.assertRaises(ValueError):
            self.start()

    def test_changed_child_check_definition_cannot_authorize_itself(self):
        self.start(scope=[".llm/verify.json"])
        (self.child / ".llm/verify.json").write_text(json.dumps({"steps": [{"name": "test", "cmd": "true"}]}))
        with patch.object(checks, "run_checks") as runner, self.assertRaises(ValueError):
            self.capture()
        runner.assert_not_called()

    def test_no_patch_out_of_scope_and_hidden_index(self):
        self.start()
        with self.assertRaisesRegex(ValueError, "empty"):
            self.capture()
        self.source.write_text("new")
        (self.child / "outside").write_text("outside")
        self.host["status"]["changedFiles"] = ["source"]
        with self.assertRaisesRegex(ValueError, "outside scope"):
            self.capture()
        (self.child / "outside").unlink()
        self.git("update-index", "--assume-unchanged", "source", cwd=self.child)
        with self.assertRaisesRegex(ValueError, "unsupported index"):
            self.capture()

    def test_unsafe_data_including_intermediate_staged_version(self):
        self.start()
        for data in (b"a\0b", b"\xff", b"password=fixture", b"user: chat"):
            self.source.write_bytes(data)
            with self.subTest(data=data), self.assertRaises(ValueError):
                self.capture()
        self.git("add", "source", cwd=self.child)
        self.source.write_text("safe\n")
        with self.assertRaisesRegex(ValueError, "sensitive"):
            self.capture()
        self.assertFalse(self.db.execute("SELECT 1 FROM artifacts WHERE kind='individual_patch_v1'").fetchone())

    def test_ignored_change_cannot_escape_the_verified_file_set(self):
        (self.root / ".git/info/exclude").write_text("omitted\n")
        self.start()
        self.source.write_text("new\n")
        (self.child / "omitted").write_text("unreported\n")
        with self.assertRaisesRegex(ValueError, "ignored files"):
            self.capture()

    def test_staged_deletion_and_mode_only_change(self):
        self.start(scope=["source", "remove"])
        self.git("rm", "-q", "remove", cwd=self.child)
        self.source.chmod(0o755)
        self.capture()
        deleted, mode = self.read()["files"]
        self.assertIsNone(deleted["index"])
        self.assertIsNone(deleted["after"])
        self.assertEqual(mode["after"]["sha256"], mode["before"]["sha256"])
        self.assertEqual(mode["after"]["mode"], 0o755)

    def test_index_only_change_has_no_reproducible_patch(self):
        self.start()
        self.source.write_text("only staged\n")
        self.git("add", "source", cwd=self.child)
        self.source.write_bytes(self.file.read_bytes())
        self.assertEqual(self.git("show", ":source", cwd=self.child), "only staged")
        with patch.object(checks, "run_checks") as runner, self.assertRaisesRegex(ValueError, "index-only"):
            self.capture()
        runner.assert_not_called()
        self.assertFalse(self.db.execute("SELECT 1 FROM artifacts WHERE kind='individual_patch_v1'").fetchone())

    def test_executable_change_with_additional_write_bits_can_be_captured(self):
        self.start()
        self.source.chmod(0o777)
        self.capture()
        self.assertEqual(self.read()["files"][0]["after"]["mode"], 0o777)

    def test_non_executable_permission_delta_rejected_before_checks(self):
        self.start()
        mode = stat.S_IMODE(self.source.stat().st_mode)
        self.source.chmod(0o600 if mode != 0o600 else 0o644)
        with patch.object(checks, "run_checks") as runner:
            for data in (self.file.read_bytes(), b"also changed\n"):
                self.source.write_bytes(data)
                with self.subTest(data=data), self.assertRaisesRegex(ValueError, "permission"):
                    self.capture()
        runner.assert_not_called()
        self.assertFalse(self.db.execute("SELECT 1 FROM artifacts WHERE kind='individual_patch_v1'").fetchone())

    def test_links_and_submodules_rejected(self):
        self.start()
        self.source.unlink()
        self.source.symlink_to(self.file)
        with self.assertRaises(ValueError):
            self.capture()
        self.source.unlink()
        another = self.home / "regular"
        another.write_text("change\n")
        os.link(another, self.source)
        with self.assertRaisesRegex(ValueError, "unsafe file"):
            self.capture()
        self.source.unlink()
        self.git("update-index", "--add", "--cacheinfo", "160000," + self.baseline["head"] + ",source",
                 cwd=self.child)
        with self.assertRaisesRegex(ValueError, "unsupported index"):
            self.capture()

    def test_checks_see_exact_child_reject_failure_and_mutation(self):
        self.start()
        self.source.write_text("trailing  \n")
        with self.assertRaisesRegex(ValueError, "checks failed"):
            self.capture()
        self.source.write_text("new\n")
        run = checks.run_checks
        def change(root, config, **kwargs):
            self.assertEqual(root, self.child)
            self.assertEqual(kwargs["only"], ["test"])
            self.assertFalse(self.db.in_transaction)
            result = run(root, config, **kwargs)
            self.git("add", "source", cwd=self.child)
            return result
        with patch.object(checks, "run_checks", change), self.assertRaisesRegex(ValueError, "drift"):
            self.capture()

    def test_private_exact_artifact_and_immutable_digest(self):
        self.start()
        self.source.write_text("new\n")
        self.capture()
        with closing(Registry(self.product, "other")) as other, self.assertRaises(ValueError):
            self.read(registry=other)
        with self.assertRaises(ValueError):
            self.read(artifact_id=self.start_id)
        path = self.registry.root / self.db.execute("SELECT path FROM artifacts WHERE id=?", (self.artifact,)).fetchone()[0]
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        payload = json.loads(path.read_text())
        payload["files"] = []
        path.write_text(json.dumps(payload))
        with self.assertRaisesRegex(ValueError, "corrupt"):
            self.read()
        self.db.execute("UPDATE artifacts SET size=?, sha256=? WHERE id=?",
                        (path.stat().st_size, digest(path.read_bytes()), self.artifact))
        with self.assertRaisesRegex(ValueError, "tampered"):
            self.read()

    def test_reconstructs_all_changes_before_application(self):
        self.start(scope=["source", "later"])
        self.source.write_text("edit\n")
        self.capture()
        (self.child / "later").write_text("extra")
        with self.assertRaisesRegex(ValueError, "incomplete"):
            self.read()
        self.child.rename(self.home / "gone")
        with self.assertRaises(ValueError):
            self.read()

    def test_expired_owner_cannot_launch_checks(self):
        self.start()
        self.source.write_text("edit\n")
        self.db.execute("UPDATE leases SET expires_at=0")
        with patch.object(checks, "run_checks") as runner, self.assertRaisesRegex(ValueError, "expired"):
            self.capture()
        runner.assert_not_called()


class AlternateGitFormat(Sha256GitMixin, PatchFixture):
    def test_sha256(self):
        self.assertEqual(len(self.baseline["head"]), 64)
        self.round_trip()
