"""discover lists the workspace tree once per call, however many domains check for their files."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from core import Core
import fixtures
import read_session
import request_metrics
from store import Store

GIT_BUDGET = 15  # Every Git subprocess discover starts, including the request's ref fence.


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

    def test_discover_lists_the_tree_once(self):
        for arguments in ({}, {"task": "move the blue cup to shelf b"}, {"domain": "recipes"}):
            found, listings, counts = self.measure(**arguments)
            self.assertIn("inventory", found["domains"], arguments)
            self.assertIn("recipes", found["domains"], arguments)
            self.assertEqual(len(listings), 1, arguments)
            self.assertLessEqual(counts["git_calls"], GIT_BUDGET, arguments)

    def test_listing_still_sees_pending_changes(self):
        _, state = self.core.store.read()
        before = state.paths("personal/inventory")
        state.write_bytes("personal/inventory/extra.json", b"{}\n")
        self.assertIn("personal/inventory/extra.json", state.paths("personal/inventory"))
        state.remove(before[0])
        self.assertNotIn(before[0], state.paths("personal/inventory"))


if __name__ == "__main__":
    unittest.main()
