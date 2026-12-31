"""A claim write refused for its revision says how to retry, and the retry applies (problem 08b6de776a). Fictional data."""
from tempfile import TemporaryDirectory
import unittest

from core import Core
from evolution import Evolution
from fixtures import synthetic_workspace
from store import Conflict, write_conflict


class ClaimCaptureRevisionTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(); self.addCleanup(temp.cleanup)
        root = synthetic_workspace(temp.name, "claim-capture-revision")
        core = Core(root, writable=True)
        saved = core.capture_input(operation_id="input", title="Fictional orchard note", input_type="observation",
                                   content="The fictional orchard has four pear trees and two apple trees.\n",
                                   author="Fixture source", captured="2026-12-03", coverage="full",
                                   tags=["fixture"], expected_revision=core.discover()["revision"])
        self.source = {"source_id": saved["result"]["source_id"], "revision": saved["revision"], "locator": "line 1"}
        self.evolution = Evolution(root, writable=True)
        self.start = self.evolution.discover_evolution(include_details=False)["revision"]

    def capture(self, op, subject, count, revision):
        return self.evolution.capture_claim(op, "orchard", subject, "trees", count, [self.source], revision)

    def subjects(self):
        found = self.evolution.query_domain("orchard")
        return sorted(claim["subject"] for claim in found["matches"] + found["provisional"])

    def test_a_stale_capture_says_how_to_retry_and_the_retry_applies(self):
        first = self.capture("op-pears", "pear", 4, self.start)
        with self.assertRaises(Conflict) as caught:
            self.capture("op-apples", "apple", 2, self.start)
        message = str(caught.exception)
        self.assertTrue(message.startswith("Workspace revision changed: "))
        for part in ("Nothing was changed", "separate from the one capture_input", "Each claim save returns",
                     "discover_evolution", "query_domain", "same operation_id"):
            self.assertIn(part, message)
        self.assertEqual(self.subjects(), ["pear"])
        # The revision the first save returned is the one the retry needs, under the same operation ID.
        self.capture("op-apples", "apple", 2, first["revision"])
        self.assertEqual(self.subjects(), ["apple", "pear"])

    def test_other_claim_writes_say_it_too(self):
        self.capture("op-pears", "pear", 4, self.start)
        with self.assertRaisesRegex(Conflict, "discover_evolution.*same operation_id"):
            self.evolution.nominate_domain("op-nominate", "orchard", "fixture: stale nomination", self.start)

    def refusing(self, error):
        def transact(*args):
            raise error
        self.evolution.store.transact = transact
        with self.assertRaises(Conflict) as caught:
            self.capture("op-pears", "pear", 4, self.start)
        return str(caught.exception)

    def test_a_revision_that_was_never_an_evolution_revision_is_refused_as_that(self):
        error = write_conflict("Workspace revision changed.")
        error.write_conflict, error.unknown_revision = None, True
        message = self.refusing(error)
        self.assertTrue(message.startswith("expected_revision is not an evolution revision of this workspace"))
        self.assertIn("discover_evolution", message)

    def test_other_conflicts_keep_their_own_message(self):
        for text in ("Operation ID already used for a different request.",
                     "Workspace HEAD advanced during the operation; reload and revalidate."):
            with self.subTest(text=text):
                self.assertEqual(self.refusing(write_conflict(text)), text)

    def test_the_description_names_the_evolution_revision(self):
        self.assertIn("Uses the evolution revision", Evolution.capture_claim.__doc__)


if __name__ == "__main__":
    unittest.main()
