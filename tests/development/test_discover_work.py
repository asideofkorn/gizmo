"""discover checks the few files its domains need, never the whole workspace tree."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from core import Core
import fixtures
import read_session
import request_metrics
from store import Store

GIT_BUDGET = 10  # Every Git subprocess discover starts, including the request's ref fence.
BLOB_BUDGET = 2  # The Core state, then one batch for AGENTS.md, the inventory file and the recipe tables.


class DiscoverWorkTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = fixtures.synthetic_workspace(Path(temp.name) / "ws", "Discover work")
        self.core = Core(root, writable=True, can_execute=True)

    def measure(self, **arguments):
        listings = []
        original = Store._git

        def git(store, *args, **kwargs):
            if args[:2] == ("ls-tree", "-r"):
                listings.append(args)
            return original(store, *args, **kwargs)

        Store._git = git
        self.addCleanup(setattr, Store, "_git", original)
        attempt = request_metrics.Attempt("discover")
        token = request_metrics.CURRENT.set(attempt)
        try:
            with read_session.scope():
                found = self.core.discover(**arguments)
        finally:
            request_metrics.CURRENT.reset(token)
            Store._git = original
        return found, listings, attempt.counts

    def test_discover_does_not_list_the_tree(self):
        # A full listing grows with every captured file, so discover would slow as the workspace fills.
        for arguments in ({}, {"task": "move the blue cup to shelf b"}, {"domain": "recipes"}):
            found, listings, counts = self.measure(**arguments)
            self.assertIn("inventory", found["domains"], arguments)
            self.assertIn("recipes", found["domains"], arguments)
            self.assertEqual(listings, [], arguments)
            self.assertLessEqual(counts["blob_reads"], BLOB_BUDGET, arguments)
            self.assertLessEqual(counts["git_calls"], GIT_BUDGET, arguments)

    def test_incomplete_recipe_tables_are_still_reported(self):
        revision = self.core.discover()["revision"]
        self.core.store.transact("drop-table", {"drop": "feedback"}, revision,
                                 lambda state, _: state.remove("personal/recipes/feedback.json"))
        found, listings, _ = self.measure()
        self.assertIn("missing feedback", found["domain_errors"]["recipes"])
        self.assertNotIn("recipes", found["domains"])
        self.assertEqual(listings, [])

    def test_prefetched_absence_is_seen(self):
        _, state = self.core.store.read()
        state.prefetch(["personal/inventory/items.json", "personal/inventory/none.json"])
        self.assertTrue(state.exists("personal/inventory/items.json"))
        self.assertFalse(state.exists("personal/inventory/none.json"))
        state.write_bytes("personal/inventory/none.json", b"{}\n")
        self.assertTrue(state.exists("personal/inventory/none.json"))
        state.remove("personal/inventory/items.json")
        self.assertFalse(state.exists("personal/inventory/items.json"))

    def test_listing_still_sees_pending_changes(self):
        _, state = self.core.store.read()
        before = state.paths("personal/inventory")
        state.write_bytes("personal/inventory/extra.json", b"{}\n")
        self.assertIn("personal/inventory/extra.json", state.paths("personal/inventory"))
        state.remove(before[0])
        self.assertNotIn(before[0], state.paths("personal/inventory"))


if __name__ == "__main__":
    unittest.main()
