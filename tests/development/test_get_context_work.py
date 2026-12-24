"""get_context walks the workspace history at most once per call, and not at all without observation tasks.
Its Git calls stay fixed however many inputs are saved."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from core import Core
from evolution import Evolution
import fixtures
import read_session
import request_metrics
from store import Store
import withdrawn_support

GIT_BUDGET = 22  # Every Git subprocess one get_context starts, including the request's ref fence.
RECEIPT_CALLS = 2  # Finding a returned input's publication: one history walk and one state read.
PUBLICATION_CALLS = 3  # Finding all returned inputs' publications: a common ancestor, one walk, one state read.
SUPPORT_SOLVES = 2  # Withdrawal support solved per get_context: the stored snapshot and the reader view.
MISSING_TASK ="task-" + "0" * 64
SHED = {"predicates": {"hook": {"value_type": "string", "cardinality": "one", "temporal": False}}}


class GetContextWorkTests(unittest.TestCase):
    def workspace(self, raw):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = fixtures.synthetic_workspace(Path(temp.name) / "ws", "Context work")
        observations = [{"id": "obs-porch", "kind": "observation", "status": "pending", "raw": raw,
                         "captured_at": "2026-11-30T09:00:00Z", "provenance": ["synthetic fixture"]}]
        (root / "personal/inventory/observations.json").write_text(
            json.dumps({"schema_version": 1, "records": observations}))
        fixtures._commit(root, "Add a synthetic observation")
        return Core(root, writable=True)

    def measure(self, core, **arguments):
        logs = []
        original = Store._git

        def git(store, *args, **kwargs):
            if args[:1] == ("log",):
                logs.append(args)
            return original(store, *args, **kwargs)

        Store._git = git
        self.addCleanup(setattr, Store, "_git", original)
        attempt = request_metrics.Attempt("get_context")
        token = request_metrics.CURRENT.set(attempt)
        try:
            with read_session.scope():
                found = core.get_context(**arguments)
        finally:
            request_metrics.CURRENT.reset(token)
            Store._git = original
        return found, logs, attempt.counts

    def test_task_lookups_walk_history_at_most_once(self):
        core = self.workspace("Pending separate task: sweep the porch.")
        task_id = core.list_tasks()["matches"][0]["task_id"]
        for arguments in ({"query": "sweep porch"}, {"query": task_id}, {"query": MISSING_TASK},
                          {"query": "porch", "domain": "tasks"}):
            found, logs, counts = self.measure(core, **arguments)
            self.assertLessEqual(len(logs), 1, arguments)
            self.assertLessEqual(counts["git_calls"], GIT_BUDGET, arguments)
        found, _, _ = self.measure(core, query=task_id)
        self.assertEqual(found["matches"][0]["task_id"], task_id)
        self.assertIn("record", found["matches"][0]["evidence"])

    def test_observations_without_tasks_do_not_walk_history(self):
        core = self.workspace("The shed hinge squeaks.")
        for arguments in ({"query": "shed hinge"}, {"query": MISSING_TASK}, {"query": "hinge", "domain": "tasks"}):
            found, logs, counts = self.measure(core, **arguments)
            self.assertEqual(logs, [], arguments)
            self.assertLessEqual(counts["git_calls"], GIT_BUDGET, arguments)

    def test_input_search_reads_bodies_in_one_git_call(self):
        core = self.workspace("The shed hinge squeaks.")
        for n in range(12):
            core.capture_input(operation_id=f"note-{n}", title=f"Garden note {n}", input_type="observation",
                               content=f"Lantern bracket {n} needs oil.", author="Fixture author",
                               captured="2026-11-30", coverage="full", tags=["fixture"],
                               expected_revision=core.store.read()[0])
        # Every input body is scored, so the cost must not grow with the number of saved inputs.
        for arguments in ({"query": "teapot glaze"}, {"query": "lantern bracket", "limit": 1},
                          {"query": "teapot glaze", "domain": "inputs"}):
            found, _, counts = self.measure(core, **arguments)
            returned = sum(row.get("domain") == "inputs" for row in found["matches"])
            self.assertLessEqual(counts["git_calls"], GIT_BUDGET + RECEIPT_CALLS * returned, arguments)
        found, _, _ = self.measure(core, query="lantern bracket 7", domain="inputs")
        self.assertEqual(found["matches"][0]["title"], "Garden note 7")
        self.assertIn("Lantern bracket 7", found["matches"][0]["excerpt"])

    def test_returned_inputs_find_their_publications_together(self):
        core = self.workspace("The shed hinge squeaks.")
        published = {}
        for n in range(12):
            receipt = core.capture_input(operation_id=f"note-{n}", title=f"Garden note {n}", input_type="observation",
                                         content=f"Lantern bracket {n} needs oil.", author="Fixture author",
                                         captured="2026-11-30", coverage="full", tags=["fixture"],
                                         expected_revision=core.store.read()[0])
            published[receipt["result"]["source_id"]] = receipt["revision"]
        # Each returned input names the commit that published it; finding those must not
        # walk history and read the state once per returned input.
        for arguments in ({"query": "lantern bracket"}, {"query": "lantern bracket", "domain": "inputs"}):
            found, _, counts = self.measure(core, **arguments)
            inputs = [row for row in found["matches"] if row.get("domain") == "inputs"]
            self.assertEqual(len(inputs), 12, arguments)
            self.assertLessEqual(counts["git_calls"], GIT_BUDGET + PUBLICATION_CALLS, arguments)
            for row in inputs:
                self.assertEqual(row["revision"], published[row["source_id"]])
                self.assertEqual(row["expansion"]["revision"], published[row["source_id"]])

    def test_claim_source_checks_do_not_grow_with_the_domain(self):
        core = self.workspace("The shed hinge squeaks.")
        evolution = Evolution(core.store.root, writable=True, can_execute=True)
        evolution.bootstrap_domain("boot", "garden", SHED, "Reviewed fictional contract",
                                   evolution.discover_evolution()["revision"])

        def grow(count):
            # Each claim cites its own input, published at its own revision.
            for n in range(len(evolution.query_domain("garden", limit=100)["matches"]), count):
                saved = core.capture_input(operation_id=f"shed-{n}", title=f"Shed note {n}", input_type="observation",
                                           content=f"Trowel {n} hangs in the shed.", author="Fixture author",
                                           captured="2026-11-30", coverage="full", tags=["fixture"],
                                           expected_revision=core.store.read()[0])
                source = {"source_id": saved["result"]["source_id"], "revision": saved["revision"], "locator": "line 1"}
                evolution.capture_claim(f"claim-{n}", "garden", f"Trowel {n}", "hook", f"Hook {n}", [source],
                                        evolution.discover_evolution()["revision"])

        # Every claim's sources are checked on each search, so the cost must not grow with the claims.
        costs = []
        for count in (2, 10):
            grow(count)
            found, _, counts = self.measure(core, query="trowel")
            self.assertEqual(sum(row.get("kind") == "evolution_claim" for row in found["matches"]), count)
            self.assertTrue(all(source["availability"] == "available" for row in found["matches"]
                                if row.get("kind") == "evolution_claim" for source in row["evidence"]))
            costs.append(counts["git_calls"])
        self.assertEqual(costs[0], costs[1])

    def test_withdrawal_support_is_solved_once_per_snapshot(self):
        core = self.workspace("The shed hinge squeaks.")
        evolution = Evolution(core.store.root, writable=True, can_execute=True)
        evolution.bootstrap_domain("boot", "garden", SHED, "Reviewed fictional contract",
                                   evolution.discover_evolution()["revision"])
        note = core.capture_input(operation_id="shed-note", title="Shed note", input_type="observation",
                                  content="Trowels hang in the shed.", author="Fixture author",
                                  captured="2026-11-30", coverage="full", tags=["fixture"],
                                  expected_revision=core.store.read()[0])["result"]["source_id"]
        original = withdrawn_support._signature
        solves = []

        def signature(state, withdrawn):
            solves.append(1)
            return original(state, withdrawn)

        def grow(count):
            # Each claim cites its own saved record, so every claim's source check asks for that record's support.
            for n in range(len(evolution.query_domain("garden", limit=100)["matches"]), count):
                saved = core.capture_observation(operation_id=f"obs-{n}", domain="general", subject=f"Trowel {n}",
                                                 text=f"Trowel {n} rusts.", sources=[note],
                                                 expected_revision=core.store.read()[0])
                source = {"source_id": saved["result"]["source_id"], "revision": saved["revision"], "locator": "line 1"}
                evolution.capture_claim(f"claim-{n}", "garden", f"Trowel {n}", "hook", f"Hook {n}", [source],
                                        evolution.discover_evolution()["revision"])

        # Solving every record's support reads every record, so it must happen once per snapshot, not per claim.
        withdrawn_support._signature = signature
        self.addCleanup(setattr, withdrawn_support, "_signature", original)
        costs = []
        for count in (2, 10):
            withdrawn_support._signature = original
            grow(count)
            withdrawn_support._signature = signature
            solves.clear()
            found, _, _ = self.measure(core, query="trowel")
            self.assertEqual(sum(row.get("kind") == "evolution_claim" for row in found["matches"]), count)
            costs.append(len(solves))
        self.assertEqual(costs[0], costs[1])
        self.assertLessEqual(costs[1], SUPPORT_SOLVES)


if __name__ == "__main__":
    unittest.main()
