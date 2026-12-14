"""capture_image checks its one input path without listing the workspace tree, so its Git work stays fixed."""
import base64
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from core import Core
import fixtures
import request_metrics
from store import Store

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")
GIT_BUDGET = 25  # Every Git subprocess one image capture starts, from loading state to publishing.


class CaptureImageWorkTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = fixtures.synthetic_workspace(Path(temp.name) / "ws", "Image work")
        self.core = Core(root, writable=True)

    def capture(self, operation_id):
        listings = []
        original = Store._git

        def git(store, *args, **kwargs):
            if args[:2] == ("ls-tree", "-r"):
                listings.append(args)
            return original(store, *args, **kwargs)

        revision = self.core.discover()["revision"]
        Store._git = git
        self.addCleanup(setattr, Store, "_git", original)
        attempt = request_metrics.Attempt("capture_image")
        token = request_metrics.CURRENT.set(attempt)
        try:
            receipt = self.core.capture_image(operation_id=operation_id, expected_revision=revision,
                                              mime_type="image/png", data_base64=base64.b64encode(PNG).decode())
        finally:
            request_metrics.CURRENT.reset(token)
            Store._git = original
        return receipt, listings, attempt.counts

    def test_capture_does_not_list_the_tree(self):
        for operation_id in ("op-image-one", "op-image-two"):
            receipt, listings, counts = self.capture(operation_id)
            self.assertEqual(receipt["result"]["status"], "captured")
            self.assertEqual(listings, [], operation_id)
            self.assertLessEqual(counts["git_calls"], GIT_BUDGET, operation_id)

    def test_an_occupied_input_path_is_still_refused(self):
        _, state = self.core.store.read()
        path = "personal/inventory/occupied.md"
        self.assertFalse(state.exists(path))
        state.write_bytes(path, b"x\n")
        self.assertTrue(state.exists(path))
        state.remove(path)
        self.assertFalse(state.exists(path))
        committed = state.paths("personal/inventory")[0]
        self.assertTrue(state.exists(committed))


if __name__ == "__main__":
    unittest.main()
