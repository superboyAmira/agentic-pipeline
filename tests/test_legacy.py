import json
import os
from pathlib import Path
import tempfile
import unittest

from pipeline import legacy
from pipeline.registry import Registry


class ImportTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        self.root = base / "project"
        self.registry = Registry(base / "external")
        self.addCleanup(self.registry.close)
        self.state = self.put(".llm/loop-state.json", json.dumps({
            "schema": 1, "run_id": "old", "session": "s", "status": "done",
            "steps": {"4": {"attempt": 2}},
            "decisions": [{"verdict": "accepted", "prompt": "private", "other": "private"}],
            "counters": {"task_retries": {"task-1": 2, "task-2": 0}},
            "plan": "docs/plans/a.md", "session_dir": "docs/agentic/s",
            "messages": ["private"], "t3": {"jobs": [{"taskId": "t3:1", "payload": "private"}]},
        }))

    def put(self, rel, body):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)
        return path

    def capture(self):
        return {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.root.rglob("*") if p.is_file()}

    def test_idempotent_quarantine_and_changed_version(self):
        self.put("docs/agentic/s/progress.md", "Decision: accepted\npassword=private")
        self.put("docs/plans/a.md", "Task 1")
        self.put(".llm/verify/checkpoint.json", '{"green":true,"output":"private"}')
        self.put(".llm/telemetry/t3/events.jsonl", '{"type":"mark","inputTokens":0,"prompt":"private"}\n')
        before = self.capture()
        result = legacy.import_legacy(self.registry, self.root)
        self.assertEqual(result["warnings"], [])
        self.assertEqual(result["added"], 5)
        self.assertEqual(legacy.import_legacy(self.registry, self.root)["added"], 0)
        self.assertEqual(before, self.capture())
        rows = self.registry.db.execute("SELECT * FROM imports ORDER BY rowid").fetchall()
        self.assertTrue(all(r["task_id"] is None and r["status"] == "quarantined" for r in rows))
        self.assertNotIn("private", str([r["details"] for r in rows]))
        evidence = json.loads(rows[0]["details"])["evidence"]
        self.assertEqual(evidence["run_id"], "old")
        self.assertEqual(evidence["steps"]["4"]["attempt"], 2)
        self.assertEqual(evidence["counters"]["task_retries"], {"task-1": 2, "task-2": 0})
        self.assertEqual(evidence["decisions"][0]["verdict"], "accepted")
        self.assertEqual(evidence["t3"]["jobs"][0]["taskId"], "t3:1")
        self.assertFalse(self.registry.db.execute("SELECT 1 FROM tasks").fetchone())
        self.state.write_text('{"run_id":"new"}')
        self.assertEqual(legacy.import_legacy(self.registry, self.root)["added"], 1)
        self.assertEqual(self.registry.db.execute("SELECT count(*) FROM imports").fetchone()[0], 6)

    def test_reject_links_traversal_transcripts_and_oversize(self):
        self.state.write_text('{"plan":"../../escape","session_dir":"/tmp"}')
        outside = self.put("../outside.md", "untrusted")
        self.put("docs/plans/big.md", "x" * (legacy._MAX_BYTES + 1))
        self.put("docs/plans/chat.md", "Assistant: private")
        os.link(outside, self.root / "docs/plans/hard.md")
        (self.root / "docs/plans/link.md").symlink_to(outside)
        (self.root / "docs/agentic").symlink_to(outside.parent)
        self.put(".llm/loop-state.old.json", '{"schema":22}')
        self.put(".llm/telemetry/events.jsonl", "bad")
        result = legacy.import_legacy(self.registry, self.root)
        self.assertEqual(result["added"], 1)
        self.assertGreaterEqual(len(result["warnings"]), 9)
        self.assertEqual(outside.read_text(), "untrusted")
        self.assertNotIn("untrusted", str(result))
        with self.assertRaises(ValueError):
            legacy.import_legacy(self.registry, self.root.parent)

    def test_current_evidence_precedes_bounded_discovery(self):
        expected = {".llm/loop-state.json"}
        for path, body in ((".llm/verify/checkpoint.json", '{"decisions":{"3":"go"}}'),
                           (".llm/verify/last.json", '{"green":true}'),
                           (".llm/telemetry/t3/events.jsonl", '{"type":"mark"}'),
                           ("docs/plans/a.md", "Plan"), ("docs/agentic/s/progress.md", "Progress")):
            self.put(path, body)
            expected.add(path)
        for i in range(712):
            self.put(f".llm/verify/{i}.log", "private")
        before = self.capture()
        result = legacy.import_legacy(self.registry, self.root)
        self.assertEqual(expected, {r["path"] for r in result["records"]})
        self.assertIn("directory scan limit reached", result["warnings"])
        self.assertTrue(any("logs omitted" in w for w in result["warnings"]))
        self.assertEqual(before, self.capture())
        for i in range(legacy._MAX_FILES):
            self.put(f".llm/loop-state.{i}.json", '{"status":"old"}')
        before = self.capture()
        result = legacy.import_legacy(self.registry, self.root)
        self.assertTrue(expected <= {r["path"] for r in result["records"]})
        self.assertLessEqual(len(result["records"]), legacy._MAX_FILES)
        self.assertIn("import budget reached", result["warnings"])
        self.assertFalse(any("missing" in w for w in result["warnings"]))
        self.assertEqual(legacy.import_legacy(self.registry, self.root)["added"], 0)
        self.assertEqual(before, self.capture())

    def test_priority_paths_cannot_escape_or_bypass_name_checks(self):
        self.state.write_text(json.dumps(dict(plan="docs/plans/secret.md",
                                              session_dir="docs/agentic/linked")))
        self.put("docs/plans/secret.md", "private")
        outside = self.put("../elsewhere/progress.md", "private")
        (self.root / "docs/agentic").mkdir()
        (self.root / "docs/agentic/linked").symlink_to(outside.parent)
        result = legacy.import_legacy(self.registry, self.root)
        self.assertEqual(result["added"], 1)
        for field in ("plan", "session_dir"):
            self.assertIn(f"missing or unsafe {field}: .llm/loop-state.json", result["warnings"])
