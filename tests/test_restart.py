"""Exercise the installed-style entry point from unrelated working directories."""
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

from pipeline import checks, verification
from tests.test_dispatch import PipelineFixture
from tests.test_t3 import capabilities, settled


class RestartTests(PipelineFixture):
    def invoke_cli(self, *args, cwd=None, error=False):
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]), HOME=str(self.home))
        result = subprocess.run([sys.executable, "-B", "-m", "pipeline", "--home", str(self.product),
                                 "--profile", "personal", *map(str, args)], env=env,
                                cwd=cwd or self.home, capture_output=True, text=True, timeout=30,
                                stdin=subprocess.DEVNULL)
        self.assertEqual(result.returncode, 2 if error else 0, (args, result.stderr, result.stdout))
        return json.loads(result.stderr if error else result.stdout)

    def start_job(self):
        created = self.invoke_cli("new", self.root, "--goal", "restart", "--mode", "quick",
                                  "--owner", "one", cwd=self.root)
        self.invoke_cli("start", *self.flags, "4")
        item = self.invoke_cli("batch", self.task)[0]["item_id"]
        dispatch = ("--host-workspace", self.root, "--role", "implementer", "--item-id", item, "--file", "source",
                    "--capabilities", json.dumps(capabilities()))
        job = self.invoke_cli("dispatch", *self.flags, *dispatch, cwd=self.root)
        return created, job, dispatch

    def test_dispatch_crash_and_expired_owner_require_independent_evidence(self):
        created, job, dispatch = self.start_job()
        self.db.execute("UPDATE leases SET expires_at=0")
        self.assertTrue(self.invoke_cli("resume")[0]["stalled"])
        self.assertEqual(self.invoke_cli("recover", self.task)["jobs"]["entries"][0]["request_id"],
                         job["request_id"])
        claim = ("resume", self.task, "--owner", "two", "--generation", "1")
        stopped = ("--stopped", json.dumps(dict(owner="one", run_id=created["run_id"],
                                                status="stopped", source="operator")))
        self.invoke_cli(*claim, error=True)
        self.invoke_cli(*claim, *stopped, error=True)
        self.invoke_cli("dispatch", *self.flags, *dispatch, error=True)
        self.db.execute("UPDATE agents SET status='unknown',t3_task_id='native'")
        proof = dict(request_id=job["request_id"], status="not_dispatched", source="host")
        self.invoke_cli(*claim, *stopped, "--jobs", json.dumps([proof]), error=True)
        proof.update(status="completed", taskId="native")
        self.invoke_cli(*claim, *stopped, "--jobs", json.dumps([proof]), error=True)
        proof.update(settled(childRunId="native-run"))
        resumed = self.invoke_cli(*claim, *stopped, "--jobs", json.dumps([proof]))
        self.assertEqual(resumed["generation"], 2)
        view = self.invoke_cli("recover", self.task)
        self.assertEqual(view["next_action"], "adopt_or_discard")
        self.assertEqual(view["pending_results"]["entries"][0]["request_id"], job["request_id"])
        self.assertEqual(view["pending_results"]["entries"][0]["t3_run_id"], "native-run")
        self.invoke_cli("heartbeat", *self.flags, error=True)
        self.invoke_cli("dispatch", self.task, "--owner", "two", "--generation", "2", *dispatch, error=True)
        self.assertEqual(len(self.invoke_cli("agents")), 1)
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_verification_crash_requires_independent_stop_evidence_after_restart(self):
        created = self.run_task()
        with patch.object(checks, "run_checks", side_effect=SystemExit), self.assertRaises(SystemExit):
            self.invoke(verification.verify)
        view = self.invoke_cli("recover", self.task)
        self.assertEqual(view["next_action"], "reconcile_checks")
        key = view["running_checks"]["entries"][0]["verification_id"]
        self.db.execute("UPDATE leases SET expires_at=0")
        claim = ("resume", self.task, "--owner", "two", "--generation", "1",
                 "--stopped", json.dumps(dict(owner="one", run_id=created["run_id"],
                                              status="stopped", source="host")))
        self.invoke_cli(*claim, error=True)
        self.assertEqual(self.db.execute("SELECT status FROM verifications").fetchone()[0], "running")
        proof = dict(verification_id=key, status="stopped", source="operator checked process")
        self.assertEqual(self.invoke_cli(*claim, "--checks", json.dumps([proof]))["generation"], 2)
        self.assertEqual(self.db.execute("SELECT status FROM verifications").fetchone()[0], "interrupted")
        self.assertEqual(self.invoke_cli("verify", self.task, "--owner", "two", "--generation", "2")["status"], "pass")

    def test_accepted_work_persists_and_old_checks_cannot_finish(self):
        _, job, dispatch = self.start_job()
        self.invoke_cli("record", *self.flags, "--request-id", job["request_id"], "--status", "completed",
                        "--host", json.dumps(settled(taskId="done")), "--observed", json.dumps(job["launch"]["target"]),
                        "--summary", "implemented")
        self.invoke_cli("verify", *self.flags)
        self.invoke_cli("accept", *self.flags, "--item-id", job["item_id"], "--reason", "complete")
        self.invoke_cli("pause", *self.flags, "--reason", "change operator", cwd=self.root)
        occupied = self.invoke_cli("new", self.root, "--goal", "other", "--owner", "other")
        self.assertIsNone(occupied["path"])
        self.assertEqual(occupied["host_action"]["tool"], "t3_worktree_handoff")
        self.invoke_cli("resume", self.task, "--owner", "two", "--generation", "1")
        flags = (self.task, "--owner", "two", "--generation", "2")
        status = self.invoke_cli("status", self.task)
        self.assertEqual(status["accepted"], 1)
        self.assertTrue(status["checks"]["entries"][0]["stale"])
        self.assertEqual(self.invoke_cli("batch", self.task), [])
        self.invoke_cli("dispatch", *flags, *dispatch, error=True)
        self.invoke_cli("finish", *flags, "4", "--note", "old check", error=True)
        self.invoke_cli("verify", *flags)
        self.invoke_cli("finish", *flags, "4", "--note", "fresh")
        self.assertEqual(self.invoke_cli("stage-report", self.task)["next_step"], "4.5")
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), [".git", ".llm", "source"])
        self.assertEqual(list((self.root / ".llm").iterdir()), [self.rules])
