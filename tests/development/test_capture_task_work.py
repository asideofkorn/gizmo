"""capture_task citing an input checks for an existing task without listing the tree or reading inventory."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from core import Core
import fixtures
import request_metrics
from store import Store

GIT_BUDGET = 18  # Every Git subprocess one task capture starts, including the input receipt that pins its revision.
BLOB_BUDGET = 3  # The cited input and two state documents: loaded and at the input's receipt.


class CaptureTaskWorkTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = fixtures.synthetic_workspace(Path(temp.name) / "ws", "Task work")
        observations = [{"id": key, "kind": "observation", "status": "pending", "raw": raw,
                         "captured_at": "2026-11-30T09:00:00Z", "provenance": ["synthetic fixture"]}
                        for key, raw in (("obs-hinge", "The shed hinge squeaks."),
                                         ("obs-marked", "Pending separate task: sweep the porch."))]
        (root / "personal/inventory/observations.json").write_text(
            json.dumps({"schema_version": 1, "records": observations}))
        fixtures._commit(root, "Add a synthetic observation")
        self.core = Core(root, writable=True)
        revision = self.core.discover()["revision"]
        receipt = self.core.capture_input(operation_id="op-input", title="Garden plan", input_type="observation",
                                          content="Rowan Vale will repaint the gate by Friday, urgently.",
                                          coverage="full", author="Synthetic User", captured=None,
                                          tags=["garden"], expected_revision=revision)
        self.source = receipt["result"]["source_id"]
        self.source_revision = receipt["revision"]

    def capture(self, operation_id, source_id, source_revision, **extra):
        listings, logs = [], []
        original = Store._git

        def git(store, *args, **kwargs):
            if args[:2] == ("ls-tree", "-r"):
                listings.append(args)
            if args[:1] == ("log",):
                logs.append(args)
            return original(store, *args, **kwargs)

        revision = self.core.discover()["revision"]
        Store._git = git
        self.addCleanup(setattr, Store, "_git", original)
        attempt = request_metrics.Attempt("capture_task")
        token = request_metrics.CURRENT.set(attempt)
        try:
            receipt = self.core.capture_task(operation_id=operation_id, source_id=source_id,
                                             source_revision=source_revision, title="Repaint the gate",
                                             expected_revision=revision, **extra)
        finally:
            request_metrics.CURRENT.reset(token)
            Store._git = original
        return receipt, listings, logs, attempt.counts

    def test_capture_citing_an_input_does_not_list_the_tree(self):
        for operation_id, locator in (("op-task-one", None), ("op-task-two", "line 1")):
            receipt, listings, logs, counts = self.capture(operation_id, self.source, self.source_revision,
                                                           locator=locator, priority="high",
                                                           priority_evidence="urgently")
            self.assertEqual(receipt["result"]["source_id"], self.source)
            self.assertEqual(listings, [], operation_id)
            self.assertEqual(logs, [], operation_id)
            # The input's receipt comes from the state the write already loaded, not a second full load.
            self.assertEqual(counts["state_loads"], 1, operation_id)
            self.assertLessEqual(counts["git_calls"], GIT_BUDGET, operation_id)
            self.assertLessEqual(counts["blob_reads"], BLOB_BUDGET, operation_id)
        with self.assertRaisesRegex(ValueError, "already has a task at this locator"):
            self.capture("op-task-again", self.source, self.source_revision, locator="line 1")

    def test_observations_still_hold_one_task(self):
        observations = self.core.discover()["revision"]
        receipt, _, _, _ = self.capture("op-task-obs", "obs-hinge", observations)
        self.assertEqual(receipt["result"]["source_path"], "personal/inventory/observations.json")
        with self.assertRaisesRegex(ValueError, "already has a task"):
            self.capture("op-task-obs-again", "obs-hinge", observations)
        with self.assertRaisesRegex(ValueError, "already has a task"):
            self.capture("op-task-marked", "obs-marked", observations)
        with self.assertRaisesRegex(ValueError, "Unknown source"):
            self.capture("op-task-unknown", "no-such-source", observations)


if __name__ == "__main__":
    unittest.main()
