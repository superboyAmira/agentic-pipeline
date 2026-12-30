"""Keep development runtime files out of the pipeline source distribution."""
from pathlib import Path
import subprocess
import unittest


class RepositoryRules(unittest.TestCase):
    def test_git_excludes_runtime_and_allows_project_configuration(self):
        runtime = {
            ".llm/loop-state.json", ".llm/loop-state.previous.json", ".llm/t3.lock",
            ".llm/verify/checkpoint.json", ".llm/telemetry/events.jsonl",
            "docs/agentic/session/progress.md",
        }
        config = {".llm/verify.json", ".llm/manifest.json"}
        ignored = subprocess.check_output(
            ["git", "check-ignore", "--no-index", "--", *sorted(runtime | config)],
            cwd=Path(__file__).resolve().parents[1], text=True,
        )
        self.assertEqual(set(ignored.splitlines()), runtime)
