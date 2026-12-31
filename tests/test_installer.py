"""Run the distribution under disposable homes, never against an installed profile."""
import errno
import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
import zipfile

import installer


SOURCE = Path(__file__).resolve().parents[1]
NAME = "agentic-pipeline"


class InstallerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.scratch = Path(temp.name).resolve()
        self.home = self.scratch / "user home"
        self.home.mkdir()
        self.dist = self.scratch / "source tree"
        self.dist.mkdir()
        for name in ("install.sh", "installer.py", "LICENSE"):
            shutil.copy2(SOURCE / name, self.dist)
        for name in ("pipeline", "skill"):
            shutil.copytree(SOURCE / name, self.dist / name, ignore=shutil.ignore_patterns("__pycache__"))
        self.cwd = self.scratch / "outside"
        self.cwd.mkdir()
        self.env = dict(HOME=str(self.home), PATH=os.environ["PATH"], TMPDIR=str(self.scratch),
                        PYTHONPATH=str(self.cwd))
        self.root = self.home / ".local/lib" / NAME
        self.current = self.root / "current"
        self.cli = self.home / ".local/bin" / NAME
        self.skill = self.home / ".codex/skills" / NAME
        self.product = self.home / "Library/Application Support" / NAME

    def invoke(self, *argv, error=False):
        result = subprocess.run(argv, cwd=self.cwd, env=self.env, timeout=30, text=True,
                                stdin=subprocess.DEVNULL, capture_output=True)
        self.assertEqual(result.returncode, 2 if error else 0, (argv, result.stdout, result.stderr))
        return result.stderr if error else result.stdout

    def install(self, *args, error=False):
        return self.invoke(self.dist / "install.sh", *args, error=error)

    def test_isolated_install_check_and_execution_without_sources(self):
        (self.cwd / "pipeline.py").write_text("raise RuntimeError('unsafe import')\n")
        (self.dist / "pipeline/private_notes.py").write_text("unrelated = True\n")
        self.install()
        self.install("check")
        self.assertFalse(self.product.exists())
        self.assertFalse((self.home / ".codex/config.toml").exists())
        self.assertTrue(os.access(self.cli, os.X_OK))
        self.assertRegex(os.readlink(self.current), r"^v1-[a-f0-9]{64}$")
        self.assertEqual(self.skill.resolve(), self.current.resolve() / "skill")
        for doc in ("SKILL.md", "workflow.md", "roles.md", "recovery.md"):
            self.assertEqual((self.skill / doc).read_bytes(), (SOURCE / "skill" / doc).read_bytes())
        with zipfile.ZipFile(self.current / "pipeline.zip") as archive:
            self.assertEqual(set(archive.namelist()),
                             {"pipeline/" + p.name for p in (SOURCE / "pipeline").glob("*.py")})
        self.dist.rename(self.scratch / "unavailable")
        imported = self.invoke(installer.sys.executable, "-I", "-S", "-c",
                               "import importlib, json, sys\n"
                               "sys.path.insert(0, sys.argv[1])\n"
                               "print(json.dumps([importlib.import_module('pipeline.' + name).__file__ "
                               "for name in sys.argv[2:]]))", self.current / "pipeline.zip", *installer.MODULES)
        self.assertEqual(json.loads(imported), [
            str(self.current / "pipeline.zip" / "pipeline" / (name + ".py")) for name in installer.MODULES])
        self.assertEqual(self.invoke(installer.sys.executable, "-I", "-S", "-c",
                                    "import sys; sys.path.insert(0, sys.argv[1]); "
                                    "from pipeline.integration import integrate; print(integrate.__name__)",
                                    self.current / "pipeline.zip"), "integrate\n")
        self.assertEqual(self.invoke(installer.sys.executable, "-I", "-S", "-c",
                                    "import sys; sys.path.insert(0, sys.argv[1]); "
                                    "from pipeline.patches import capture_patch; print(capture_patch.__name__)",
                                    self.current / "pipeline.zip"), "capture_patch\n")
        self.assertEqual(self.invoke(installer.sys.executable, "-I", "-S", "-c",
                                    "import sys; sys.path.insert(0, sys.argv[1]); "
                                    "from pipeline import execution; print(execution.freeze()['strategy'])",
                                    self.current / "pipeline.zip"), "auto\n")
        self.assertTrue(json.loads(self.invoke(self.cli, "evals", "mutate"))["success"])
        self.assertFalse(self.product.exists())
        self.assertTrue(json.loads(self.invoke(self.cli, "--profile", "WORK", "doctor"))["ok"])
        self.assertTrue((self.product / "WORK/registry/registry.sqlite3").is_file())
        self.assertEqual(json.loads(self.invoke(self.cli, "resume", "--search", "example")), [])
        self.assertFalse((self.product / "personal").exists())
        self.assertEqual([p.name for p in self.cwd.iterdir()], ["pipeline.py"])

    def test_launcher_uses_install_interpreter_when_t3_path_changes(self):
        self.install()
        shadow = self.cwd / "python3"
        shadow.write_text("#!/bin/sh\nexit 42\n")
        shadow.chmod(0o700)
        self.env["PATH"] = str(self.cwd) + os.pathsep + self.env["PATH"]
        self.assertTrue(json.loads(self.invoke(self.cli, "doctor"))["ok"])

    def test_device_routes_preview_and_creation_outside_distribution(self):
        from tests.test_t3 import capabilities

        self.install()
        profile = self.cwd / "my routes.json"
        shutil.copyfile(SOURCE / "examples/routes.device.json", profile)
        catalog = capabilities()
        catalog["providers"].pop()  # No OpenCode required by this profile.
        catalog["providers"][0]["models"].append(dict(id="gpt-6-luna", options=[
            dict(id="reasoningEffort", values=["medium"]), dict(id="serviceTier", values=["default"])]))
        catalog["providers"].append(dict(
            providerInstanceId="antigravity", driverKind="antigravity", canRunChildTask=True,
            canRunCrossProviderChildTask=True, runtimeModes=["auto"], models=[
                dict(id="gemini-4-neon", options=[dict(id="thought_level", values=["high"])])]))
        report = json.loads(self.invoke(self.cli, "providers", "--routes-file", profile,
                                        "--capabilities", json.dumps(catalog)))
        self.assertFalse(self.product.exists())
        for preset in ("astra", "luna", "neon"):
            self.assertTrue(report["providers"][preset]["available"])
        repo = self.cwd / "project"
        self.invoke("git", "init", "-q", repo)
        self.invoke("git", "-C", repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                    "commit", "-qm", "initial", "--allow-empty")
        task = json.loads(self.invoke(self.cli, "new", repo, "--owner", "test", "--goal", "route test",
                                      "--routes-file", profile, "--route-source", "task-1"))
        profile.unlink()
        policy = json.loads(self.invoke(self.cli, "requirements", task["task_id"]))["routing_v1"]
        self.assertEqual(policy["roles"], report["defaults"])
        for role, spec in policy["roles"].items():
            preset = ("astra" if role in {"implementer", "fixer", "external-review"} else
                      "luna" if role in {"bootstrap", "research", "docs"} else "neon")
            self.assertEqual(spec["primary"], report["providers"][preset]["target"], role)
            self.assertEqual(spec["runtimeMode"], "auto")

    def test_upgrade_idempotence_and_manual_rollback(self):
        self.install()
        original = self.current.resolve()
        inode = self.current.lstat().st_ino
        self.install("install")
        self.assertEqual(self.current.lstat().st_ino, inode)
        self.install("rollback", error=True)
        with (self.dist / "skill/roles.md").open("a") as doc:
            doc.write("\nNew role guidance.\n")
        self.install("update")
        updated = self.current.resolve()
        self.assertNotEqual(updated, original)
        self.assertIn("New role guidance", (self.skill / "roles.md").read_text())
        self.assertEqual(self.cli.resolve().parent, updated)
        self.install()
        self.install("rollback")
        self.assertEqual(self.cli.resolve().parent, original)
        self.assertNotIn("New role guidance", (self.skill / "roles.md").read_text())
        self.install("check")

    def test_registry_home_requires_rollback_and_an_existing_absolute_path(self):
        for action in ((), ("install",), ("update",), ("check",), ("uninstall",)):
            with self.subTest(action=action):
                error = self.install(*action, "--registry-home", self.cwd, error=True)
                self.assertIn("--registry-home applies only to rollback", error)
        self.assertFalse(self.root.exists())
        self.install()
        old = self.current.resolve()
        with (self.dist / "skill/roles.md").open("a") as doc:
            doc.write("\nUpdated guidance.\n")
        self.install("update")
        active = self.current.resolve()
        self.assertNotEqual(active, old)
        missing = self.scratch / "missing"
        for path, reason in ((missing, "registry home unavailable"), (".", "absolute registry home required")):
            with self.subTest(path=path):
                self.assertIn(reason, self.install("rollback", "--registry-home", path, error=True))
                self.assertEqual(self.current.resolve(), active)
                self.assertEqual((self.root / "previous").resolve(), old)
        self.assertFalse(missing.exists())

    def test_installed_group_survives_new_owner_and_blocks_incompatible_rollback(self):
        self._check_group_rollback((), ())

    def test_custom_registry_group_blocks_rollback_until_closed(self):
        custom = self.scratch / "custom registry"
        empty = self.scratch / "empty registry"
        empty.mkdir()
        self._check_group_rollback(("--home", custom), ("--registry-home", empty, "--registry-home", custom))
        self.assertTrue((custom / "WORK/registry/registry.sqlite3").is_file())
        self.assertFalse(self.product.exists())

    def _check_group_rollback(self, cli_options, rollback_options):
        from tests.test_t3 import capabilities, task

        # Simulate a previous CLI missing the group reservation command.
        module = self.dist / "pipeline/workflow_commands.py"
        current = module.read_text()
        module.write_text(current.replace('"reserve-group"', '"incompatible-command"'))
        self.install()
        old = self.current.resolve()
        module.write_text(current)
        self.install("update")
        active = self.current.resolve()
        self.assertNotEqual(old, active)
        repo = self.cwd / "project"
        self.invoke("git", "init", "-q", repo)
        self.invoke("git", "-C", repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                    "commit", "-qm", "initial", "--allow-empty")

        def ap(*args):
            return json.loads(self.invoke(self.cli, *cli_options, "--profile", "WORK", *args))

        created = ap("new", repo, "--owner", "one", "--goal", "restart", "--mode", "from-plan",
                     "--strategy", "shared", "--collective-acceptance", "--thread-id", "first",
                     "--environment-id", "local", "--plan", task(1, "source") + task(2, "two"),
                     "--routes-file", SOURCE / "examples/routes.device.json", "--route-source", "test")
        key = created["task_id"]
        flags = (key, "--owner", "one", "--generation", "1")
        ap("config", *flags, "--scope", "project", "--value",
           json.dumps(dict(steps=[dict(name="test", cmd="git diff --check")])))
        ap("decision", *flags, "--scope", "plan", "--verdict", "approved", "--reason", "inspected")
        ap("start", *flags, "4")
        options = ("--host-workspace", repo, "--capabilities", json.dumps(capabilities()))
        preview = ap("preview-group", key, *options)
        group = ap("reserve-group", *flags, *options, "--preview", json.dumps(preview))
        for member in group["requests"]:
            launch = member["launch"]
            self.assertEqual(launch["runtimeMode"], "auto")
            self.assertEqual(launch["target"]["model"], "gpt-6.3-astra")
            self.assertEqual(launch["target"]["options"]["reasoningEffort"], "high")
        ap("pause", *flags, "--reason", "switch")
        self.assertIn("active execution group", self.install("rollback", *rollback_options, error=True))
        self.assertEqual(self.current.resolve(), active)
        self.assertEqual((self.root / "previous").resolve(), old)
        info = ap("recover", key)["execution"]["group"]
        self.assertEqual(info["group_id"], group["group_id"])
        self.assertEqual(set(info["submissions"].values()), {"unsent"})
        jobs = [dict(request_id=request, status="not_dispatched", source="confirmed never sent")
                for request in info["submissions"]]
        resumed = ap("resume", key, "--owner", "two", "--generation", "1", "--thread-id", "second",
                     "--environment-id", "local", "--jobs", json.dumps(jobs))
        self.assertEqual(resumed["generation"], 2)
        new = (key, "--owner", "two", "--generation", "2")
        for job in jobs:
            ap("discard", *new, "--request-id", job["request_id"], "--reason", "unsent")
        ap("abandon", *new, "--confirm-stopped", "--reason", "test complete")
        self.install("rollback", *rollback_options)
        self.assertEqual(self.current.resolve(), old)
        self.assertEqual({p.name for p in repo.iterdir()}, {".git"})

    def inject_activation_fault(self):
        # Let staging pass and force a readiness failure after the actual switch.
        with (self.dist / "pipeline/cli.py").open("a") as cli:
            cli.write("\nif 'agentic-pipeline' in Path(sys.path[0]).parts:\n"
                      "    raise RuntimeError('activated release fault')\n")

    def test_failed_first_activation_removes_release_and_links(self):
        self.inject_activation_fault()
        error = self.install(error=True)
        self.assertIn("non-zero exit status", error)
        self.assertIn(str(self.cli), error)
        for path in (self.cli, self.skill, self.current, self.root / ".owner", self.root):
            self.assertFalse(os.path.lexists(path), path)
        self.assertEqual(list(self.root.parent.iterdir()), [])

    def test_retry_after_first_install_wrote_only_owner(self):
        self.root.mkdir(parents=True)
        marker = self.root / ".owner"
        marker.write_bytes(installer.MARKER)
        original = marker.stat().st_ino
        self.install("check", error=True)
        self.install()
        self.install()
        self.install("check")
        self.assertEqual(marker.stat().st_ino, original)
        self.assertFalse(os.path.lexists(self.root / "previous"))

    def test_uninstall_after_marker_or_release_before_activation(self):
        self.root.mkdir(parents=True)
        marker = self.root / ".owner"
        marker.write_bytes(installer.MARKER)
        self.install("uninstall")
        self.assertFalse(self.root.exists())
        self.install()
        release = self.current.resolve()
        for link in (self.cli, self.skill, self.current):
            link.unlink()
        self.cli.write_text("unrelated")
        self.install("uninstall", error=True)
        self.assertEqual(self.cli.read_text(), "unrelated")
        self.assertEqual(marker.read_bytes(), installer.MARKER)
        self.cli.unlink()
        note = release / "skill/notes.md"
        note.write_text("keep")
        self.install("uninstall")
        self.assertFalse(marker.exists())
        self.assertEqual(note.read_text(), "keep")
        self.assertEqual(set(self.root.rglob("*")), {release, release / "skill", note})

    def test_incomplete_install_requires_private_marker_and_absent_pointer(self):
        self.root.mkdir(parents=True)
        marker = self.root / ".owner"
        foreign = self.cwd / "foreign"
        foreign.write_bytes(installer.MARKER)
        marker.symlink_to(foreign)
        self.install(error=True)
        self.assertTrue(marker.is_symlink())
        marker.unlink()
        marker.write_bytes(b"unrelated")
        self.install(error=True)
        self.assertEqual(marker.read_bytes(), b"unrelated")
        marker.write_bytes(installer.MARKER)
        self.current.symlink_to("v1-" + "0" * 64)
        self.install(error=True)
        self.assertEqual(os.readlink(self.current), "v1-" + "0" * 64)
        self.assertEqual(foreign.read_bytes(), installer.MARKER)
        self.assertFalse(os.path.lexists(self.cli))
        self.assertFalse(os.path.lexists(self.skill))

    def test_retry_after_release_rename_preserves_existing_state_on_failure(self):
        self.install()
        release = self.current.resolve()
        for link in (self.cli, self.skill, self.current):
            link.unlink()
        self.inject_activation_fault()
        self.assertIn("non-zero exit status", self.install(error=True))
        self.assertEqual(set(self.root.iterdir()), {self.root / ".owner", release})
        self.assertEqual((self.root / ".owner").read_bytes(), installer.MARKER)
        shutil.copy2(SOURCE / "pipeline/cli.py", self.dist / "pipeline/cli.py")
        self.install()
        self.assertEqual(self.current.resolve(), release)
        self.install("check")

    def test_missing_current_rejects_ambiguous_or_modified_installations(self):
        self.install()
        release = self.current.resolve()
        self.current.unlink()
        self.install(error=True)
        self.assertTrue(self.cli.is_symlink())
        self.assertTrue(self.skill.is_symlink())
        self.cli.unlink()
        self.skill.unlink()
        previous = self.root / "previous"
        previous.symlink_to(release.name)
        self.install(error=True)
        self.assertEqual(os.readlink(previous), release.name)
        previous.unlink()
        note = self.root / "personal"
        note.write_text("keep")
        self.install(error=True)
        self.assertEqual(note.read_text(), "keep")
        note.unlink()
        (release / "LICENSE").write_text("modified")
        self.install(error=True)
        self.assertEqual((release / "LICENSE").read_text(), "modified")
        self.assertFalse(os.path.lexists(self.current))

    def test_concurrent_install_refused_until_home_lock_released(self):
        fd = os.open(self.home, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            self.assertIn(f"[Errno {errno.EWOULDBLOCK}]", self.install(error=True))
            self.assertEqual(list(self.home.iterdir()), [])
        finally:
            os.close(fd)
        self.install()
        self.install("check")

    def test_failed_update_restores_previous_release_and_links(self):
        self.install()
        original = self.current.resolve()
        entries = set(self.root.iterdir())
        self.inject_activation_fault()
        self.assertIn("non-zero exit status", self.install("update", error=True))
        self.assertEqual(self.current.resolve(), original)
        self.assertEqual(set(self.root.iterdir()), entries)
        self.install("check")
        self.assertTrue(json.loads(self.invoke(self.cli, "doctor"))["ok"])

    def test_incomplete_distribution_and_missing_git_do_not_activate(self):
        (self.dist / "skill/workflow.md").unlink()
        self.install(error=True)
        self.assertFalse(os.path.lexists(self.cli))
        self.assertFalse(self.root.exists())
        shutil.copy2(SOURCE / "skill/workflow.md", self.dist / "skill")
        for tool in ("dirname", "python3"):
            (self.cwd / tool).symlink_to(shutil.which(tool))
        self.env["PATH"] = str(self.cwd)
        self.assertIn("git", self.install(error=True))
        self.assertFalse(os.path.lexists(self.skill))

    def test_refuses_collisions_and_redirected_parent_before_writing(self):
        self.cli.parent.mkdir(parents=True)
        self.cli.write_text("user tool")
        self.install(error=True)
        self.assertEqual(self.cli.read_text(), "user tool")
        self.assertFalse(self.root.exists())
        self.cli.unlink()
        self.skill.parent.mkdir(parents=True)
        self.skill.symlink_to(self.scratch / "absent")
        self.install(error=True)
        self.assertTrue(self.skill.is_symlink())
        self.skill.unlink()
        self.skill.mkdir()
        self.install(error=True)
        self.assertTrue(self.skill.is_dir())
        self.skill.rmdir()
        self.skill.parent.rmdir()
        self.skill.parent.symlink_to(self.cwd, target_is_directory=True)
        self.install(error=True)
        self.assertFalse(os.path.lexists(self.cwd / NAME))
        self.assertFalse(os.path.lexists(self.cli))
        self.skill.parent.unlink()
        self.root.mkdir(parents=True)
        self.install(error=True)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_refuses_redirected_release_and_user_replacements(self):
        self.install()
        original = self.current.resolve()
        self.current.unlink()
        self.current.symlink_to(self.cwd)
        for action in ("update", "uninstall"):
            self.install(action, error=True)
            self.assertEqual(self.current.resolve(), self.cwd)
        self.current.unlink()
        self.current.symlink_to(original.name)
        self.cli.unlink()
        self.cli.write_text("another tool")
        self.install("uninstall", error=True)
        self.assertEqual(self.cli.read_text(), "another tool")
        self.cli.unlink()
        (self.skill / "roles.md").write_text("personal notes")
        for action in ("update", "uninstall"):
            self.install(action, error=True)
            self.assertEqual((self.skill / "roles.md").read_text(), "personal notes")

    def test_uninstall_only_owned_files_preserves_settings_profiles_and_neighbors(self):
        settings = self.home / ".codex/config.toml"
        settings.parent.mkdir()
        settings.write_text("keep")
        self.install()
        for profile in ("personal", "WORK"):
            self.invoke(self.cli, "--profile", profile, "doctor")
        saved = {p: p.read_bytes() for p in self.product.rglob("*") if p.is_file()}
        for profile in ("personal", "WORK"):
            self.assertIn(self.product / profile / "registry/registry.sqlite3", saved)
        peers = [self.cli.parent / "other", self.skill.parent / "other", self.home / "worktree"]
        for path in peers:
            path.write_text("keep")
        with (self.dist / "skill/SKILL.md").open("a") as doc:
            doc.write("\nRelease two.\n")
        self.install("update")
        self.install("uninstall")
        self.install("uninstall")
        for path in (self.cli, self.skill, self.root):
            self.assertFalse(os.path.lexists(path))
        for path in [settings, *peers]:
            self.assertEqual(path.read_text(), "keep")
        for path, data in saved.items():
            self.assertEqual(path.read_bytes(), data)

    def test_uninstall_keeps_unrelated_files_inside_owned_directories(self):
        self.install()
        note = self.skill.resolve() / "personal.md"
        note.write_text("mine")
        self.install("uninstall")
        self.assertIn("unowned installation", self.install(error=True))
        self.assertEqual(note.read_text(), "mine")
        self.assertFalse(os.path.lexists(self.cli))
        self.assertFalse(os.path.lexists(self.skill))

    def test_legacy_profile_and_artifacts_survive_upgrade_and_pointer_rollback(self):
        from contextlib import closing
        from pipeline.artifacts import write_artifact
        from pipeline.registry import Registry
        self.install()
        original = self.current.resolve()
        with closing(Registry(self.product)) as registry:
            registry.db.execute("""INSERT INTO tasks(id,title,status,details)
                VALUES('AL-001','legacy','completed','{"budgets":{"max_tokens":7}}')""")
            registry.event("AL-001", "legacy", {"note": "untouched"})
            artifact = write_artifact(registry, "AL-001", "legacy-plan", "original")
            path = registry.root / artifact["path"]
        with (self.dist / "skill/roles.md").open("a") as file:
            file.write("\nRelease revision.\n")
        self.install("update")
        updated = self.current.resolve()
        self.assertNotEqual(original, updated)
        with zipfile.ZipFile(updated / "pipeline.zip") as archive:
            for name in ("budgets", "guidance", "receipts", "review_packet", "reviews", "operations", "routing"):
                self.assertIn("pipeline/" + name + ".py", archive.namelist())
        self.assertIn("--request-id", self.invoke(self.cli, "receipt", "--help"))
        self.assertIn("--routes", self.invoke(self.cli, "new", "--help"))
        self.assertIn("--repetitions", self.invoke(self.cli, "evals", "suite", "--help"))
        self.assertEqual(json.loads(self.invoke(self.cli, "profiles"))["profiles"], ["personal"])
        self.assertFalse(json.loads(self.invoke(self.cli, "providers", "--capabilities", "{}"))["parent"]["available"])
        self.assertFalse(json.loads(self.invoke(self.cli, "metering", "status"))["enabled"])
        self.assertEqual(json.loads(self.invoke(self.cli, "history", "AL-001"))[0]["details"], {"note": "untouched"})
        self.assertEqual(json.loads(self.invoke(self.cli, "stats", "AL-001"))["tasks"][0]
                         ["budget_balance"]["total"]["limit"], 7)
        self.install("rollback")
        self.assertEqual(self.current.resolve(), original)
        self.assertEqual(path.read_text(), "original")
        self.assertTrue(json.loads(self.invoke(self.cli, "doctor"))["ok"])
        self.install("update")
        self.assertEqual(self.current.resolve(), updated)
        self.assertTrue(json.loads(self.invoke(self.cli, "doctor"))["ok"])
