"""Review credentials must be detected before line selection or patch compaction."""
import json
import unittest

from pipeline import dispatch, privacy, verification
from pipeline.artifacts import read_artifact
from tests.test_reviews import PacketFixture
from tests.test_t3 import capabilities


class LiteralAssignments(unittest.TestCase):
    def test_wrapped_literals_are_withheld_in_source_logs_and_patches(self):
        for text in (
            'PASSWORD = (\n    "NEVER_SEND"\n)',
            "client_key = (('NEVER_SEND'))",
            'apiKey = [\n    b"NEVER_SEND"\n]',
            'credentials = {"value": "NEVER_SEND"}',
            'secret = \\\n    "NEVER_SEND"',
            'PRIVATE_KEY = """\nNEVER_SEND\n"""',
            'api_key = `\nNEVER_SEND\n`',
            "access_key = (\r\n    # fixture\r\n    r'NEVER_SEND'\r\n)",
        ):
            with self.subTest(text=text):
                self.assertTrue(privacy.sensitive_source(text))
                self.assertNotIn("NEVER_SEND", privacy.redact_output(text))
                self.assertNotIn("NEVER_SEND", privacy.safe_json(dict(summary=text)))
                for marker in ("+", "-", " "):
                    patch = "diff --git a/file b/file\n" + "".join(
                        marker + line for line in text.splitlines(keepends=True))
                    self.assertEqual(privacy.redact(patch), privacy.REDACTED)

    def test_computed_values_and_placeholders_remain_reviewable(self):
        for text in (
            'password = (\n    os.getenv("PASSWORD")\n)',
            "token = (get_token())",
            "secretPatterns = []*regexp.Regexp{",
            r"idTokenPattern = regexp.MustCompile(`\b(?:finding-\d+)\b`)",
            "api_key = <KEY>",
            "password = None",
            'title = (\n    "ordinary"\n)',
        ):
            with self.subTest(text=text):
                self.assertFalse(privacy.sensitive_source(text))
                self.assertEqual(privacy.redact_output(text), text)
                self.assertEqual(privacy.redact(text), text)


class ReviewPrivacy(PacketFixture):
    def test_automatic_and_explicit_context_check_whole_tracked_file(self):
        (self.root / "cli.py").write_text('PASSWORD = (\n    "NEVER_SEND"\n)\n')
        (self.root / "main.py").write_text('password = (\n    os.getenv("PASSWORD")\n)\n')
        self.git("add", "cli.py", "main.py")
        self.git("commit", "-qm", "review sources")
        self.start(thread_id="parent")
        with self.assertRaisesRegex(ValueError, "sensitive"):
            self.expanded(dict(path="cli.py", first=2, last=2))
        job = self.invoke(dispatch.reserve, role="implementation", capabilities=capabilities(),
                          review_transport="direct")
        packet = job["launch"]["task"]
        self.assertEqual([e["path"] for e in json.loads(packet)["sections"]["excerpts"]], ["main.py"])
        self.assertNotIn("NEVER_SEND", packet)
        self.assertNotIn("NEVER_SEND", "\n".join(self.db.iterdump()))

    def test_patch_omits_literal_replacing_computed_value_under_unchanged_assignment(self):
        self.file.write_text('PASSWORD = (\n    os.getenv("PASSWORD")\n)\n')
        self.git("add", "source")
        self.git("commit", "-qm", "computed value")
        self.run_task("review-only")
        self.file.write_text('PASSWORD = (\n    "NEVER_SEND"\n)\n')
        self.invoke(verification.verify)
        self.begin("5")
        index = self.invoke(verification.review_index)
        self.assertNotIn("NEVER_SEND", read_artifact(self.registry, index["artifact_id"]))
        job = self.reserve("quality")
        self.assertEqual(job["review_packet_v1"]["redaction_gaps"], ["diff"])
        self.assertNotIn("NEVER_SEND", job["launch"]["task"])
