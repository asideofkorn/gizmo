"""capture_entity citing an input checks its sources without listing the tree or reading inventory tables."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from core import Core
import fixtures
import request_metrics
from store import Store

GIT_BUDGET = 16  # Every Git subprocess one entity capture starts, from loading state to publishing.
BLOB_BUDGET = 1  # Only the state document.


class CaptureEntityWorkTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = fixtures.synthetic_workspace(Path(temp.name) / "ws", "Entity work")
        self.core = Core(root, writable=True)
        revision = self.core.discover()["revision"]
        receipt = self.core.capture_input(operation_id="op-input", title="Garden note", input_type="observation",
                                          content="Rowan Vale fixed the gate.", coverage="full",
                                          author="Synthetic User", captured=None, tags=["garden"],
                                          expected_revision=revision)
        self.source = receipt["result"]["source_id"]

    def capture(self, operation_id, label, sources):
        listings = []
        original = Store._git

        def git(store, *args, **kwargs):
            if args[:2] == ("ls-tree", "-r"):
                listings.append(args)
            return original(store, *args, **kwargs)

        revision = self.core.discover()["revision"]
        Store._git = git
        self.addCleanup(setattr, Store, "_git", original)
        attempt = request_metrics.Attempt("capture_entity")
        token = request_metrics.CURRENT.set(attempt)
        try:
            receipt = self.core.capture_entity(operation_id=operation_id, label=label, kind="person",
                                               sources=sources, expected_revision=revision)
        finally:
            request_metrics.CURRENT.reset(token)
            Store._git = original
        return receipt, listings, attempt.counts

    def test_capture_citing_an_input_does_not_list_the_tree(self):
        for operation_id, label in (("op-entity-one", "Rowan Vale"), ("op-entity-two", "Rowan")):
            receipt, listings, counts = self.capture(operation_id, label, [self.source])
            self.assertEqual(receipt["result"]["label"], label)
            self.assertEqual(listings, [], operation_id)
            self.assertLessEqual(counts["git_calls"], GIT_BUDGET, operation_id)
            self.assertLessEqual(counts["blob_reads"], BLOB_BUDGET, operation_id)
        self.assertEqual([c["label"] for c in receipt["result"]["possible_same_as"]], ["Rowan Vale"])

    def test_inventory_and_unknown_sources_still_resolve(self):
        receipt, _, _ = self.capture("op-entity-item", "Cup keeper", ["cup"])
        self.assertEqual(receipt["result"]["sources"], ["cup"])
        with self.assertRaisesRegex(ValueError, "Unresolved source reference"):
            self.capture("op-entity-unknown", "Nobody", ["no-such-source"])


if __name__ == "__main__":
    unittest.main()
