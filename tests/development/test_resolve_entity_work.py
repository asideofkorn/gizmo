"""resolve_entity normalizes each handle name once, so its work grows with the names it compares, not their square."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from core import Core
import entity_domain
import fixtures

HANDLES = (("Rowan Vale", ["Rowan"]), ("Wren Harbor", []), ("Ash Meadow", ["Ash"]), ("Juniper Field Office", []),
           ("Rowan Creek Library", ["Creek Library"]))


class ResolveEntityWorkTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = fixtures.synthetic_workspace(Path(temp.name) / "ws", "Entity work")
        self.core = Core(root, writable=True)
        source = self.core.capture_input(operation_id="op-note", title="Neighbours", input_type="observation",
                                         content="Met the neighbours.", coverage="full", author="Synthetic User",
                                         captured=None, tags=["neighbours"],expected_revision=self.rev())["result"]["source_id"]
        for number, (label, aliases) in enumerate(HANDLES):
            self.core.capture_entity(operation_id=f"op-entity-{number}", label=label, aliases=aliases,
                                     sources=[source], expected_revision=self.rev())
        self.names = sum(1 + len(aliases) for _, aliases in HANDLES)
        # Each possible-duplicate link compares the two handles' kinds once.
        self.links = sum(len(row.get("possible_same_as", [])) for row in self.core.store.read()[1]["entities"].values())

    def rev(self):
        return self.core.discover()["revision"]

    def resolve(self, query):
        calls = []
        original = entity_domain._norm

        def norm(text):
            calls.append(text)
            return original(text)

        entity_domain._norm = norm
        try:
            found = self.core.resolve_entity(query)
        finally:
            entity_domain._norm = original
        return found, len(calls)

    def test_each_name_is_normalized_once(self):
        found, calls = self.resolve("rowan")
        self.assertEqual([c["label"] for c in found["candidates"]], ["Rowan Vale", "Rowan Creek Library"])
        self.assertEqual([c["reasons"] for c in found["candidates"]], [["exact", "partial"], ["partial"]])
        self.assertEqual(self.links, 1)
        self.assertLessEqual(calls, self.names + 1 + 2 * self.links)

    def test_matches_are_unchanged(self):
        self.assertEqual(self.resolve("Creek Library")[0]["candidates"][0]["reasons"], ["exact", "partial"])
        self.assertEqual(self.resolve("Ash Meadow's")[0]["candidates"][0]["label"], "Ash Meadow")
        self.assertEqual(self.resolve("Harbor")[0]["candidates"][0]["reasons"], ["partial"])
        self.assertEqual(self.resolve("Nobody Here")[0]["status"], "none")


if __name__ == "__main__":
    unittest.main()
