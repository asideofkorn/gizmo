"""requested_capture accepts capture_input's coverage words, so a lookup isn't refused before Core runs.

capture_input saves full text as coverage="full", while find_input_captures and get_capture_receipt
report it as capture_kind "retained_text". All data here is fictional."""
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import fixtures
import gateway

URL = "https://fixture.example.invalid/lesson"


class CaptureLookupTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = fixtures.synthetic_workspace(Path(temp.name).resolve() / "ws", "Lookup")
        self.server = gateway.build_server(self.root, True, False, client_label="test")
        revision = self.call("discover", {})["revision"]
        self.call("capture_input", {
            "operation_id": "op-lookup-1", "expected_revision": revision, "title": "Fictional lesson",
            "input_type": "external-article", "content": "Opening. Main lesson. Conclusion.", "coverage": "full",
            "author": "Fixture author", "captured": "2026-01-01", "tags": ["fixture"], "source_url": URL})

    def call(self, name, arguments):
        return asyncio.run(self.server.call_tool(name, arguments))[1]

    def test_coverage_words_are_accepted_as_requested_capture(self):
        for requested in ("full", "retained_text", "Retained text", "retained-text"):
            with self.subTest(requested=requested):
                found = self.call("find_input_captures", {"source_url": URL, "requested_capture": requested})
                match, = found["matches"]
                self.assertEqual(match["requested_capture"], "retained_text")
                self.assertTrue(match["satisfies_requested_capture"])
                receipt = self.call("get_capture_receipt", {"operation_id": "op-lookup-1",
                                                            "requested_capture": requested})["receipt"]
                self.assertTrue(receipt["result"]["satisfies_requested_capture"])

    def test_unknown_capture_kind_is_still_refused(self):
        with self.assertRaisesRegex(Exception, "retained_text"):
            self.call("find_input_captures", {"source_url": URL, "requested_capture": "everything"})


if __name__ == "__main__":
    unittest.main()
