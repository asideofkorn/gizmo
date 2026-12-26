"""capture_observation citing an input checks its sources without listing the tree or reading inventory tables."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from core import Core
import fixtures
import request_metrics

GIT_BUDGET = 8  # Every Git subprocess one observation capture starts, from loading state to publishing.
BLOB_BUDGET = 1  # Only the state document.


class CaptureObservationWorkTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = fixtures.synthetic_workspace(Path(temp.name) / "ws", "Observation work")
        self.core = Core(root, writable=True)
        revision = self.core.discover()["revision"]
        receipt = self.core.capture_input(operation_id="op-input", title="Shelf note", input_type="observation",
                                          content="The blue cup moved to shelf B.", coverage="full",
                                          author="Synthetic User", captured=None, tags=["kitchen"],
                                          expected_revision=revision)
        self.source = receipt["result"]["source_id"]

    def capture(self, operation_id, sources):
        revision = self.core.discover()["revision"]
        attempt = request_metrics.Attempt("capture_observation")
        token = request_metrics.CURRENT.set(attempt)
        try:
            receipt = self.core.capture_observation(operation_id=operation_id, domain="personal",
                                                    subject="blue cup", text="Moved to shelf B.",
                                                    sources=sources, expected_revision=revision)
        finally:
            request_metrics.CURRENT.reset(token)
        return receipt, attempt.counts

    def test_capture_citing_an_input_does_not_list_the_tree(self):
        for operation_id in ("op-observation-one", "op-observation-two"):
            receipt, counts = self.capture(operation_id, [self.source])
            self.assertEqual(receipt["result"]["source_id"], operation_id)
            self.assertEqual(counts["tree_listings"], 0, operation_id)
            self.assertLessEqual(counts["git_calls"], GIT_BUDGET, operation_id)
            self.assertLessEqual(counts["blob_reads"], BLOB_BUDGET, operation_id)

    def test_inventory_and_unknown_sources_still_resolve(self):
        receipt, _ = self.capture("op-observation-item", ["cup"])
        self.assertEqual(receipt["result"]["sources"], ["cup"])
        with self.assertRaisesRegex(ValueError, "Unresolved source reference"):
            self.capture("op-observation-unknown", ["no-such-source"])


if __name__ == "__main__":
    unittest.main()
