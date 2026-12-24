"""capture_input checks its one input path without listing the workspace tree, so its Git work stays fixed."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from core import Core
import fixtures
import request_metrics
from store import Store

GIT_BUDGET = 25  # Every Git subprocess one text capture starts, from loading state to publishing.


class CaptureInputWorkTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = fixtures.synthetic_workspace(Path(temp.name) / "ws", "Input work")
        self.core = Core(root, writable=True)

    def capture(self, operation_id, **extra):
        calls = []
        original = Store._git

        def git(store, *args, **kwargs):
            calls.append(args)
            return original(store, *args, **kwargs)

        revision = self.core.discover()["revision"]
        Store._git = git
        self.addCleanup(setattr, Store, "_git", original)
        attempt = request_metrics.Attempt("capture_input")
        token = request_metrics.CURRENT.set(attempt)
        try:
            receipt = self.core.capture_input(
                operation_id=operation_id, title="Garden notes", input_type="observation",
                content=f"Plant the tomatoes after the frost ({operation_id}).", coverage="full",
                author="Example Gardener", captured="2026-03-01", tags=["garden"],
                expected_revision=revision, **extra)
        finally:
            request_metrics.CURRENT.reset(token)
            Store._git = original
        return receipt, calls, attempt.counts

    def test_capture_does_not_list_the_tree(self):
        for operation_id in ("op-input-one", "op-input-two"):
            receipt, calls, counts = self.capture(operation_id, source_ref="example:garden-1")
            self.assertEqual(receipt["result"]["status"], "captured")
            self.assertEqual([c for c in calls if c[:2] == ("ls-tree", "-r")], [], operation_id)
            self.assertLessEqual(counts["git_calls"], GIT_BUDGET, operation_id)

    def test_new_capture_loads_the_workspace_once(self):
        # The answer describes the input from the state the write produced, not from a second full load.
        for operation_id in ("op-load-one", "op-load-two"):
            receipt, _, counts = self.capture(operation_id, trust="semi_trusted", author_kind="person")
            self.assertEqual(receipt["result"]["status"], "captured")
            self.assertEqual(receipt["result"]["trust"], "semi_trusted")
            self.assertEqual(receipt["result"]["provenance"]["author_kind"], "person")
            self.assertEqual(counts.get("state_loads"), 1, operation_id)


if __name__ == "__main__":
    unittest.main()
