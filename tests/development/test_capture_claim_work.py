"""capture_claim re-checks every claim in its domain; each cited input costs one file read, not three."""
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from core import Core
from evolution import Evolution
import fixtures
from store import Store

INPUTS = 10
FIXED_READS = 3  # State documents read on every capture, however large the domain.


class CaptureClaimWorkTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = fixtures.synthetic_workspace(Path(temp.name) / "ws", "Claim work")
        self.core = Core(root, writable=True)
        self.sources = []
        for i in range(INPUTS):
            saved = self.core.capture_input(operation_id=f"op-input-{i}", title=f"Orchard note {i}",
                                            input_type="observation", content=f"Pear tree {i} bloomed.\nEnd.",
                                            coverage="full", author="Synthetic User", captured=None,
                                            tags=["orchard"], expected_revision=self.core.discover()["revision"])
            self.sources.append({"source_id": saved["result"]["source_id"], "revision": saved["revision"],
                                 "locator": "line 1"})
        self.evolution = Evolution(root, writable=True)

    def capture(self, i):
        calls = Counter()
        original = Store._git

        def git(store, *args, **kwargs):
            calls[args[0]] += 1
            return original(store, *args, **kwargs)

        revision = self.evolution.discover_evolution(include_details=False)["revision"]
        Store._git = git
        self.addCleanup(setattr, Store, "_git", original)
        try:
            receipt = self.evolution.capture_claim(f"op-claim-{i}", "orchard", f"tree-{i}", "bloomed", True,
                                                   [self.sources[i]], revision)
        finally:
            Store._git = original
        return receipt, calls

    def test_each_cited_input_is_read_once_per_capture(self):
        for i in range(INPUTS):
            receipt, calls = self.capture(i)
            self.assertEqual(receipt["result"]["version"], 1)
            reads = calls["show"] + calls["cat-file"]
            self.assertLessEqual(reads, (i + 1) + FIXED_READS, f"{reads} file reads for {i + 1} cited inputs")
        view = self.evolution.query_domain("orchard", limit=100)
        self.assertEqual(view["gaps"], [])
        self.assertEqual(len(view["provisional"]) + len(view["matches"]), INPUTS)


if __name__ == "__main__":
    unittest.main()
