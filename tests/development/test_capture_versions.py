"""Linking a corrected or enriched capture to an earlier input with version_of_source_id. Synthetic fixtures."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from core import Core
import fixtures

URL = "https://fixture.example.invalid/notes"


def note(operation_id, revision, content, **extra):
    return dict(operation_id=operation_id, expected_revision=revision, title="Fictional meeting notes",
                input_type="observation", content=content, coverage="full", author="Fixture author",
                captured="2026-01-01", tags=["fixture"], **extra)


class CaptureVersionTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = fixtures.synthetic_workspace(Path(temp.name) / "ws", "Capture versions")
        self.core = Core(self.root, writable=True)

    def test_input_without_url_can_be_corrected_with_a_linked_version(self):
        first = self.core.capture_input(**note("op-first", self.core.discover()["revision"], "Draft notes."))
        fixed = self.core.capture_input(**note("op-fixed", first["revision"], "Corrected notes.",
                                               version_of_source_id=first["result"]["source_id"]))
        self.assertEqual(fixed["result"]["version_of_source_id"], first["result"]["source_id"])

    def test_refusals_say_which_link_rule_failed(self):
        first = self.core.capture_input(**note("op-first", self.core.discover()["revision"], "Draft notes.",
                                               source_url=URL))
        source_id, revision = first["result"]["source_id"], first["revision"]
        with self.assertRaisesRegex(ValueError, "no current input"):
            self.core.capture_input(**note("op-missing", revision, "Other notes.", source_url=URL,
                                           version_of_source_id="input-fictional"))
        with self.assertRaisesRegex(ValueError, "same source_url as the earlier input"):
            self.core.capture_input(**note("op-no-url", revision, "Corrected notes.", version_of_source_id=source_id))
        with self.assertRaisesRegex(ValueError, "same source_url as the earlier input"):
            self.core.capture_input(**note("op-other-url", revision, "Corrected notes.", version_of_source_id=source_id,
                                           source_url="https://fixture.example.invalid/other"))
        linked = self.core.capture_input(**note("op-linked", revision, "Corrected notes.", source_url=URL,
                                                version_of_source_id=source_id))
        self.assertEqual(linked["result"]["version_of_source_id"], source_id)


if __name__ == "__main__":
    unittest.main()
