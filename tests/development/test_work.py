import concurrent.futures
import tempfile
import unittest
from pathlib import Path

from test_store import workspace
from work import Coordinator, Extraction, run_once


class WorkTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        workspace(self.root)
        self.now = 1000
        self.a = self.worker("alpha")
        self.b = self.worker("bravo")
        self.args = ("call-1", "fake-call", "r1", "Customer: Let us find old forms.")
        self.a.enqueue(*self.args)

    def worker(self, name):
        return Coordinator(self.root, name, clock=lambda: self.now)

    def test_interrupted_handoff_and_one_submission(self):
        first = self.a.claim_work("acquire", "call-1")["result"]["attempt"]
        self.a.checkpoint_work("progress", "call-1", first, "Found the customer statement.")
        with self.assertRaises(ValueError):
            self.b.claim_work("early", "call-1")
        self.now += 301
        second = self.b.claim_work("takeover", "call-1")["result"]["attempt"]
        self.assertGreater(second, first)
        ctx = self.b.get_work_context("call-1", second)
        self.assertEqual(ctx["checkpoint"], "Found the customer statement.")
        self.assertEqual(ctx["spec"]["version"], 1)
        result = Extraction(source_id="fake-call", revision="r1", excerpt="Let us find old forms.")
        with self.assertRaises(ValueError):
            self.a.submit_result("late", "call-1", first, result)
        with self.assertRaises(ValueError):
            self.b.submit_result("bad", "call-1", second, result.model_copy(update={"excerpt":"unsupported"}))
        receipt = self.b.submit_result("submit", "call-1", second, result)
        self.assertEqual(self.worker("bravo").submit_result("submit", "call-1", second, result), receipt)
        self.assertEqual(receipt["result"]["status"], "awaiting_review")
        self.assertFalse(self.a.list_work()["eligible"])

    def test_concurrent_claim_and_block(self):
        def claim(worker):
            try:
                return worker, worker.claim_work("claim", "call-1")["result"]["attempt"]
            except ValueError:
                return None
        with concurrent.futures.ThreadPoolExecutor() as pool:
            wins = [v for v in pool.map(claim, [self.a, self.b]) if v]
        self.assertEqual(len(wins), 1)
        worker, attempt = wins[0]
        self.assertEqual(worker.report_blocker("stop","call-1",attempt,"Missing evidence","Supply excerpt")["result"]["status"],"blocked")
        self.now += 301
        self.assertFalse(self.a.list_work()["eligible"])

    def test_runner_duplicate_trigger_and_spec_isolation(self):
        self.a.enqueue(*self.args)
        with self.assertRaises(ValueError):
            self.a.enqueue("call-1", "fake-call", "r2", "changed")
        self.a.enqueue("call-2", "another", "v3", "Customer: Show pending requests.")
        self.assertEqual(run_once(self.a)["result"]["status"], "awaiting_review")
        self.assertEqual(run_once(self.a)["result"]["status"], "awaiting_review")
        self.assertIsNone(run_once(self.a))
