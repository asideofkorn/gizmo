"""A refused passage range says which bound was broken and what to request instead."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from core import Core
import fixtures


class PassageRangeTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.core = Core(fixtures.synthetic_workspace(Path(temp.name) / "ws", "Passage range"), writable=True)
        saved = self.core.capture_input(operation_id="op-passage", title="Fictional log", input_type="observation",
                                        content="\n".join(f"Fictional row {i}." for i in range(1, 451)),
                                        coverage="full", author="Test", captured="2026-12-07", tags=["fiction"],
                                        expected_revision=self.core.discover()["revision"])
        self.source, self.revision = saved["result"]["source_id"], saved["revision"]

    def refusal(self, start, end):
        with self.assertRaises(ValueError) as caught:
            self.core.get_input_passage(self.source, self.revision, start, end)
        return str(caught.exception)

    def test_a_span_past_line_200_is_allowed_when_it_is_200_lines_or_fewer(self):
        passage = self.core.get_input_passage(self.source, self.revision, 251, 450)
        self.assertIn("Fictional row 450.", passage["content"])

    def test_a_span_over_200_lines_returns_the_first_200_and_where_to_resume(self):
        # Like the character budget, the line budget serves what fits instead of refusing the call.
        passage = self.core.get_input_passage(self.source, self.revision, 31, 450)
        self.assertTrue(passage["content"].startswith("Fictional row 31."))
        self.assertTrue(passage["content"].endswith("Fictional row 230."))
        self.assertEqual(passage["locator"], "lines 31-230")
        self.assertTrue(passage["more_after"])
        self.assertEqual(passage["truncated"], {"requested_end_line": 450, "next_start_line": 231,
                                                "reason": "line_budget", "max_lines": 200})
        rest = self.core.get_input_passage(self.source, self.revision, 231, 450)
        self.assertEqual(rest["locator"], "lines 231-430")
        last = self.core.get_input_passage(self.source, self.revision, 431, 450)
        self.assertNotIn("truncated", last)
        self.assertTrue(last["content"].endswith("Fictional row 450."))

    def test_a_long_span_past_the_end_of_the_body_is_still_refused(self):
        self.assertIn("outside the retained body", self.refusal(1, 451))

    def test_line_numbers_are_one_based(self):
        self.assertIn("1-based", self.refusal(0, 10))

    def test_reversed_range_names_both_bounds(self):
        self.assertIn("end_line must be at or after start_line", self.refusal(20, 10))

    def test_refusals_do_not_echo_arguments(self):
        for start, end in ((0, 17), (23, 17), (31, 451)):
            message = self.refusal(start, end)
            self.assertNotIn(str(start), message)
            self.assertNotIn(str(end), message)

    def test_non_integer_lines_are_named(self):
        self.assertIn("integers", self.refusal("1", 10))

    def capture_wide(self, content):
        saved = self.core.capture_input(operation_id="op-wide", title="Fictional wide log", input_type="observation",
                                        content=content, coverage="full", author="Test", captured="2026-12-08",
                                        tags=["fiction"], expected_revision=self.core.discover()["revision"])
        return saved["result"]["source_id"], saved["revision"]

    def test_a_range_over_the_character_budget_returns_the_whole_lines_that_fit(self):
        # Callers see line counts but not line lengths, so a range within 200 lines is served up to the budget.
        source, revision = self.capture_wide("\n".join(f"{i:03d} " + "w" * 995 for i in range(1, 61)))
        passage = self.core.get_input_passage(source, revision, 11, 60)
        self.assertLessEqual(len(passage["content"]), 20000)
        self.assertTrue(passage["content"].startswith("011 "))
        self.assertTrue(passage["content"].endswith("w"))
        self.assertEqual(passage["locator"], "lines 11-30")
        self.assertTrue(passage["more_after"])
        self.assertEqual(passage["truncated"], {"requested_end_line": 60, "next_start_line": 31,
                                                "reason": "character_budget", "max_characters": 20000})
        rest = self.core.get_input_passage(source, revision, passage["truncated"]["next_start_line"], 60)
        self.assertTrue(rest["content"].startswith("031 "))

    def test_a_range_within_budget_is_not_marked_truncated(self):
        self.assertNotIn("truncated", self.core.get_input_passage(self.source, self.revision, 1, 10))

    def test_a_single_line_over_the_budget_is_refused_without_echoing_it(self):
        source, revision = self.capture_wide("short\n" + "z" * 20001 + "\nshort")
        with self.assertRaises(ValueError) as caught:
            self.core.get_input_passage(source, revision, 2, 3)
        message = str(caught.exception)
        self.assertIn("start_line alone exceeds 20,000 characters", message)
        self.assertNotIn("zzz", message)

    def test_workspace_revision_refusal_names_the_source_revision_to_pass(self):
        self.core.capture_input(operation_id="op-later", title="Fictional note", input_type="observation",
                                content="A later fictional note.", coverage="full", author="Test",
                                captured="2026-12-08", tags=["fiction"], expected_revision=self.revision)
        workspace = self.core.discover()["revision"]
        self.assertNotEqual(workspace, self.revision)
        with self.assertRaises(ValueError) as caught:
            self.core.get_input_passage(self.source, workspace, 1, 10)
        message = str(caught.exception)
        self.assertIn("not the workspace revision", message)
        self.assertIn("expansion.revision", message)
        self.assertNotIn(workspace, message)
        found = self.core.get_context(query="Fictional log", domain="inputs")
        expansion = next(m["expansion"] for m in found["matches"] if m["source_id"] == self.source)
        passage = self.core.get_input_passage(self.source, expansion["revision"], 1, 10)
        self.assertIn("Fictional row 10.", passage["content"])


if __name__ == "__main__":
    unittest.main()
