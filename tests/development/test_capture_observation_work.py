"""capture_observation citing an input or a recipe reference checks its sources without listing the tree or
reading inventory tables."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from core import Core
import fixtures
import request_metrics
from store import Store

GIT_BUDGET = 16  # Every Git subprocess one observation capture starts, from loading state to publishing.
BLOB_BUDGET = 1  # Only the state document.
RECIPE_BUDGET = 1  # One batch read of the recipe tables, to check a recipe_id@revision_id source.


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

    def capture(self, operation_id, sources, domain="personal", subject="blue cup"):
        listings = []
        original = Store._git

        def git(store, *args, **kwargs):
            if args[:2] == ("ls-tree", "-r"):
                listings.append(args)
            return original(store, *args, **kwargs)

        revision = self.core.discover()["revision"]
        Store._git = git
        self.addCleanup(setattr, Store, "_git", original)
        attempt = request_metrics.Attempt("capture_observation")
        token = request_metrics.CURRENT.set(attempt)
        try:
            receipt = self.core.capture_observation(operation_id=operation_id, domain=domain,
                                                    subject=subject, text="Moved to shelf B.",
                                                    sources=sources, expected_revision=revision)
        finally:
            request_metrics.CURRENT.reset(token)
            Store._git = original
        return receipt, listings, attempt.counts

    def test_capture_citing_an_input_does_not_list_the_tree(self):
        for operation_id in ("op-observation-one", "op-observation-two"):
            receipt, listings, counts = self.capture(operation_id, [self.source])
            self.assertEqual(receipt["result"]["source_id"], operation_id)
            self.assertEqual(listings, [], operation_id)
            self.assertLessEqual(counts["git_calls"], GIT_BUDGET, operation_id)
            self.assertLessEqual(counts["blob_reads"], BLOB_BUDGET, operation_id)

    def test_capture_citing_a_recipe_reference_does_not_read_inventory(self):
        for operation_id, domain, subject in (("op-cooked-recipes", "recipes", "soup"),
                                              ("op-cooked-personal", "personal", "dinner")):
            receipt, listings, counts = self.capture(operation_id, [self.source, "soup@r1"], domain, subject)
            self.assertEqual(receipt["result"]["sources"], [self.source, "soup@r1"])
            self.assertEqual(listings, [], operation_id)
            self.assertLessEqual(counts["git_calls"], GIT_BUDGET + RECIPE_BUDGET, operation_id)
            self.assertLessEqual(counts["blob_reads"], BLOB_BUDGET + RECIPE_BUDGET, operation_id)

    def test_unknown_recipe_reference_is_still_refused(self):
        with self.assertRaisesRegex(ValueError, "Unresolved source reference"):
            self.capture("op-cooked-unknown", [self.source, "soup@r9"])

    def test_inventory_and_unknown_sources_still_resolve(self):
        receipt, _, _ = self.capture("op-observation-item", ["cup"])
        self.assertEqual(receipt["result"]["sources"], ["cup"])
        with self.assertRaisesRegex(ValueError, "Unresolved source reference"):
            self.capture("op-observation-unknown", ["no-such-source"])


if __name__ == "__main__":
    unittest.main()
