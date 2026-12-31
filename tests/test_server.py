"""Exercise the dashboard without registering a real login item."""
from contextlib import closing
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import plistlib
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

import installer
from pipeline import server
from pipeline.registry import Registry
from tests.test_dispatch import PipelineFixture


class DashboardTests(PipelineFixture):
    def setUp(self):
        super().setUp()
        self.config = self.home / "dashboard.json"
        self.config.touch(mode=0o600)

    def test_local_http_reads_live_wal_without_disclosing_receipts(self):
        httpd = server.create(self.product, "personal", 0)
        self.addCleanup(httpd.server_close)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(httpd.shutdown)
        self.assertEqual(httpd.server_address[0], "127.0.0.1")

        def request(path, code=200, method="GET", **headers):
            with closing(HTTPConnection(*httpd.server_address, timeout=5)) as client:
                client.request(method, path, headers=headers)
                response = client.getresponse()
                self.assertEqual(response.status, code)
                if code == 200:
                    self.assertEqual(response.headers["Cache-Control"], "no-store")
                    self.assertIn("frame-ancestors 'none'", response.headers["Content-Security-Policy"])
                return response.read().decode()

        header = {"X-Pipeline": "dashboard"}
        self.assertIn("Agentic Pipeline", request("/"))
        self.assertIn("setTimeout", request("/app.js"))
        self.assertIn("body", request("/app.css"))
        self.assertEqual(request("/health"), f"agentic-pipeline {os.getpid()}")
        request("/api", 403)
        request("/api", 403, Origin="https://example.org", **header)
        request("/api", 403, Host="example.org", **header)
        request("/api", 403, **header, **{"Sec-Fetch-Site": "cross-site"})
        request("/api", 501, method="POST")
        request("/../registry.sqlite3", 404)
        self.assertFalse(json.loads(request("/api", **header))["tasks"])
        self.run_task()
        self.begin("4")
        job = self.reserve()
        self.report(job, summary="PRIVATE_RESULT", metrics=dict(inputTokens=10, outputTokens=2))
        before = list(self.db.execute("SELECT id FROM events"))
        raw = request("/api", **header)
        self.assertNotIn("PRIVATE_RESULT", raw)
        self.assertNotIn(job["request_id"], raw)
        self.assertNotIn(str(self.home), raw)
        task, = json.loads(raw)["tasks"]
        self.assertEqual(task["runs"][-1]["input"], 10)
        self.assertEqual(task["steps"][-1][0], "4")
        self.assertEqual(before, list(self.db.execute("SELECT id FROM events")))

    def test_repeated_ids_missing_homes_and_duplicates(self):
        self.run_task()
        other = self.home / "extra"
        with closing(Registry(other)) as registry:
            registry.db.execute("INSERT INTO tasks(id,status) VALUES('AL-001','completed')")
        absent = self.home / "missing"
        self.config.write_text(json.dumps(dict(homes=dict(archive=str(other), repeat=str(other),
                                                        offline=str(absent)))))
        with patch("pipeline.usage.observations", side_effect=AssertionError("host database read")):
            data = server.snapshot(self.product, "personal", self.config)
        self.assertEqual(data["unavailable"], ["offline"])
        self.assertCountEqual([(t["source"], t["id"]) for t in data["tasks"]],
                              [("archive", "AL-001"), ("default", "AL-001")])
        self.assertFalse(absent.exists())
        self.config.chmod(0o644)
        with self.assertRaises(ValueError):
            server.snapshot(self.product, "personal", self.config)

    def test_prices_require_evidence_and_do_not_overwrite_costs(self):
        row = dict(usage_models=["m"], input_tokens=1000000, output_tokens=500000,
                   cached_tokens=500000, cost=None, duration_s=None)
        rates = {"m": dict(input=2, cached=1, output=4)}
        self.assertEqual(server.measurement(row, rates)["estimate"], 3.5)
        for change in (dict(cost=0), dict(cached_tokens=None), dict(output_tokens=None),
                       dict(executed_model="other"), dict(usage_models=["m","x"]),
                       dict(usage_models=[], requested_model="m")):
            self.assertIsNone(server.measurement(dict(row, **change), rates)["estimate"])
        self.config.write_text('{"rates":{"bad":{"input":-1,"output":1}}}')
        with self.assertRaises(ValueError):
            server.settings(self.config)


class LaunchAgentTests(unittest.TestCase):
    def test_install_restart_check_uninstall_and_collision(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            cli = home / ".local/bin/agentic-pipeline"
            cli.parent.mkdir(parents=True)
            with zipfile.ZipFile(cli.with_name("pipeline.zip"), "w") as bundle:
                bundle.writestr("pipeline/server.py", "")
            path = home / "Library/LaunchAgents" / (installer.LABEL + ".plist")
            loaded = set()

            def run(action, name, *args, **kwargs):
                if action == "bootstrap":
                    loaded.add(name + "/" + installer.LABEL)
                if action == "bootout":
                    loaded.remove(name)
                return SimpleNamespace(returncode=int(name not in loaded and name.count("/") > 1),
                                       stdout=f"\tpath = {path}\n")

            with patch.object(installer.sys, "platform", "darwin"), patch.object(
                    installer.pwd, "getpwuid", return_value=SimpleNamespace(pw_dir=tmp)), patch.object(
                    installer, "launchctl", side_effect=run):
                target = installer.dashboard_agent(home, "install")
                self.assertIn(target, loaded)
                agent = plistlib.loads(path.read_bytes())
                self.assertTrue(agent["RunAtLoad"] and agent["KeepAlive"])
                self.assertEqual(agent["ProgramArguments"], [str(cli), "serve"])
                for action in ("update", "check"):
                    self.assertEqual(installer.dashboard_agent(home, action), target)
                installer.dashboard_agent(home, "uninstall")
                self.assertFalse(loaded or path.exists())
                path.write_text("foreign")
                with self.assertRaises(ValueError):
                    installer.dashboard_agent(home, "install")
                self.assertEqual(path.read_text(), "foreign")
