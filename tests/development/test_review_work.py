"""Regression tests for worker publication, legacy receipts, and competing runners."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

import fixtures
from core import Core
from store import Store
from test_store import workspace
from work import Coordinator, run_once


class WorkIsolationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        workspace(self.root)
        self.source = ("ticket", "source-1", "r1", "Customer: Retrieve the old booking.")
        self.core = Core(self.root, writable=True, can_execute=True)

    def test_worker_activity_preserves_proposal_revision(self):
        with patch("core.inventory_domain.preview", return_value={"verified": True}), patch(
            "core.inventory_domain.apply_operation", return_value={"moved": True}
        ):
            yes = fixtures.approval(self.core)
            before = self.core.discover()["revision"]
            plan = self.core.propose_operation("proposal", "move", {}, before)
            worker = Coordinator(self.root, "worker")
            worker.enqueue(*self.source)
            attempt = worker.claim_work("claim", "ticket")["result"]["attempt"]
            worker.checkpoint_work("checkpoint", "ticket", attempt, "Read the source.")
            self.assertEqual(self.core.discover()["revision"], plan["revision"])
            result = self.core.execute_operation("apply", "proposal", plan["revision"], True, **yes)
            self.assertTrue(result["result"]["outcome"]["moved"])

    def test_general_writer_cannot_preempt_enqueue(self):
        before = self.core.discover()["revision"]
        self.core.record_feedback("work/enqueue/ticket", "pilot", "topic", "feedback", ["external:src"], before)
        worker = Coordinator(self.root, "worker")
        receipt = worker.enqueue(*self.source)
        self.assertEqual(receipt["result"]["status"], "ready")
        self.assertNotEqual(self.core.discover()["revision"], receipt["revision"])
        general_rev = self.core.discover()["revision"]
        self.core.record_feedback("follow-up", "pilot", "topic", "again", ["external:src"], general_rev)
        self.assertEqual(worker.list_work()["revision"], receipt["revision"])

    def test_migrates_legacy_job_and_original_receipts(self):
        # Simulate a pre-split coordinator publishing into the shared Core store.
        legacy = Coordinator.__new__(Coordinator)
        legacy.store = Store(self.root)
        legacy.worker = "worker"
        legacy.clock = lambda: 1000
        original = legacy.enqueue(*self.source)
        claimed = legacy.claim_work("claim", "ticket")
        attempt = claimed["result"]["attempt"]
        saved = legacy.checkpoint_work("checkpoint", "ticket", attempt, "Verified the reference.")

        current = Coordinator(self.root, "worker", clock=lambda: 1001)
        self.assertEqual(current.get_work_context("ticket", attempt)["checkpoint"], "Verified the reference.")
        self.assertEqual(current.enqueue(*self.source), original)
        self.assertEqual(current.claim_work("claim", "ticket"), claimed)
        self.assertEqual(current.checkpoint_work("checkpoint", "ticket", attempt, "Verified the reference."), saved)
        current.report_blocker("blocked", "ticket", attempt, "Missing metadata", "Add the date")
        self.assertEqual(current.enqueue(*self.source), original)
        self.assertEqual(self.core.discover()["revision"], saved["revision"])

    def test_two_run_once_processes_see_same_offer(self):
        workers = [Coordinator(self.root, name) for name in ("one", "two")]
        workers[0].enqueue(*self.source)
        barrier = Barrier(2)
        def compete(worker):
            original = worker.list_work
            def simultaneous():
                listed = original()
                barrier.wait(timeout=10)
                return listed
            with patch.object(worker, "list_work", side_effect=simultaneous):
                return run_once(worker)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(compete, workers))
        self.assertEqual(sum(r is None for r in results), 1)
        self.assertEqual([r["result"]["status"] for r in results if r], ["awaiting_review"])
