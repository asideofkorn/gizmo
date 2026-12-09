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

    def test_too_long_a_span_says_the_limit_is_per_call_not_a_line_ceiling(self):
        message = self.refusal(1, 450)
        self.assertIn("at most 200 lines per call", message)
        self.assertIn("successive calls", message)

    def test_line_numbers_are_one_based(self):
        self.assertIn("1-based", self.refusal(0, 10))

    def test_reversed_range_names_both_bounds(self):
        self.assertIn("end_line must be at or after start_line", self.refusal(20, 10))

    def test_refusals_do_not_echo_arguments(self):
        for start, end in ((0, 17), (23, 17), (31, 450)):
            message = self.refusal(start, end)
            self.assertNotIn(str(start), message)
            self.assertNotIn(str(end), message)

    def test_non_integer_lines_are_named(self):
        self.assertIn("integers", self.refusal("1", 10))


if __name__ == "__main__":
    unittest.main()
