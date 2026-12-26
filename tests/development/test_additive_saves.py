"""Add-only saves accept a stale revision; edits to existing records still require the current one."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from core import Core
import fixtures
from store import Conflict


class AdditiveSaveTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.core = Core(fixtures.synthetic_workspace(Path(temp.name) / "ws", "Additive"), writable=True)

    def save(self, op, revision):
        return self.core.capture_input(operation_id=op, title="Fictional", input_type="observation",
                                       content=f"Fictional note {op}.", coverage="full", author="Test",
                                       captured="2026-12-07", tags=["fiction"], expected_revision=revision)

    def test_captures_apply_to_the_current_state_with_a_stale_revision(self):
        stale = self.core.discover()["revision"]
        first = self.save("op-add-1", stale)
        second = self.save("op-add-2", stale)  # another save landed in between
        self.assertNotEqual(first["revision"], second["revision"])
        note = self.core.capture_observation("op-add-obs", "fiction", "Note", "A fictional observation.",
                                             [first["result"]["source_id"]], stale)
        self.assertEqual(note["result"]["kind"], "observation")

    def test_edits_to_existing_records_stay_strict(self):
        stale = self.core.discover()["revision"]
        source = self.save("op-add-3", stale)["result"]["source_id"]
        self.core.capture_observation("op-add-obs2", "fiction", "Note", "Before.", [source], self.core.discover()["revision"])
        with self.assertRaises(Conflict):
            self.core.correct_record("op-add-fix", "op-add-obs2", "Wording", stale, text="After.")

    def test_a_stale_edit_says_how_to_retry_and_the_retry_applies(self):
        stale = self.core.discover()["revision"]
        source = self.save("op-add-5", stale)["result"]["source_id"]
        noted = self.core.capture_observation("op-add-obs3", "fiction", "Note", "Before.", [source], stale)
        # The capture moved the workspace; a correction still naming the revision read before it is refused.
        with self.assertRaises(Conflict) as caught:
            self.core.correct_record("op-add-fix2", "op-add-obs3", "Wording", stale, text="After.")
        message = str(caught.exception)
        self.assertTrue(message.startswith("Workspace revision changed"))
        for part in ("Nothing was changed", "revision your latest save returned", "discover", "same operation_id"):
            self.assertIn(part, message)
        fixed = self.core.correct_record("op-add-fix2", "op-add-obs3", "Wording", noted["revision"], text="After.")
        self.assertEqual(fixed["result"]["text"], "After.")

    def test_retry_with_the_same_operation_id_still_applies_once(self):
        stale = self.core.discover()["revision"]
        first = self.save("op-add-4", stale)
        again = self.save("op-add-4", stale)
        self.assertEqual(first["result"]["source_id"], again["result"]["source_id"])
        self.assertEqual(first["revision"], again["revision"])


if __name__ == "__main__":
    unittest.main()
