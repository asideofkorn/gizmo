"""Core 0.6.0: entity handles (DR-017 build step 1). Generic: nothing here is specific to people."""
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from core import Core
import gateway


def git(root, *args):
    subprocess.run(["git", "-C", str(root), *args], capture_output=True, check=True)


class Base(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / ".gizmo-workspace").touch()
        git(self.root, "init", "-q")
        git(self.root, "add", ".")
        git(self.root, "-c", "user.name=T", "-c", "user.email=t@example.invalid", "commit", "-qm", "seed")
        self.core = Core(self.root, writable=True)
        self.note = self.core.capture_input(
            operation_id="op-note-1", title="Dinner note", input_type="observation",
            content="Had dinner with Maya. Her daughter Lily started kindergarten.", coverage="full",
            author="User", captured="2026-11-30", tags=["friends"], expected_revision=self.rev())["result"]["source_id"]

    def rev(self):
        return self.core.discover()["revision"]

    def entity(self, op, label, **extra):
        args = dict(operation_id=op, label=label, sources=[self.note], expected_revision=self.rev())
        args.update(extra)
        return self.core.capture_entity(**args)["result"]


class HandleTests(Base):
    def test_create_and_resolve(self):
        maya = self.entity("op-e-maya", "Maya Patel", kind="person", aliases=["Maya"], keys=["email:maya@example.invalid"])
        self.assertTrue(maya["entity_id"].startswith("ent-"))
        self.assertEqual((maya["label"], maya["kind"]), ("Maya Patel", "person"))
        for query in ("Maya", "maya patel", "MAYA@example.invalid"):
            found = self.core.resolve_entity(query)
            self.assertEqual([c["entity_id"] for c in found["candidates"]], [maya["entity_id"]], query)
            self.assertEqual(found["status"], "one")
        self.assertEqual(self.core.resolve_entity("Zelda")["status"], "none")

    def test_retry_has_one_effect(self):
        first = self.core.capture_entity(operation_id="op-e-1", label="Lily", sources=[self.note],
                                         expected_revision=self.rev())
        again = self.core.capture_entity(operation_id="op-e-1", label="Lily", sources=[self.note],
                                         expected_revision=self.rev())
        self.assertEqual(first, again)
        self.assertEqual(len(self.core.resolve_entity("Lily")["candidates"]), 1)

    def test_likely_duplicate_is_recorded_not_refused(self):
        # Resolution is never required: the person or the client may not know. The new handle is created
        # and carries the open identity question instead.
        maya = self.entity("op-e-maya", "Maya Patel", aliases=["Maya"])
        second = self.entity("op-e-maya-2", "Maya")
        self.assertNotEqual(second["entity_id"], maya["entity_id"])
        self.assertEqual([p["entity_id"] for p in second["possible_same_as"]], [maya["entity_id"]])
        found = self.core.resolve_entity("Maya")
        self.assertEqual(found["status"], "several")
        flagged = {c["entity_id"]: c for c in found["candidates"]}
        self.assertEqual([p["entity_id"] for p in flagged[second["entity_id"]]["possible_same_as"]], [maya["entity_id"]])
        known = self.entity("op-e-maya-3", "Maya", distinct_from=[maya["entity_id"], second["entity_id"]])
        self.assertEqual(known["possible_same_as"], [])

    def test_same_key_is_flagged_as_a_strong_possible_match(self):
        first = self.entity("op-e-a", "Alex Rivera", keys=["email:alex@example.invalid"])
        second = self.entity("op-e-b", "A. Rivera", keys=["email:ALEX@example.invalid"])
        self.assertEqual(second["possible_same_as"], [{"entity_id": first["entity_id"], "label": "Alex Rivera",
                                                       "reasons": ["key"]}])

    def test_facts_need_no_entity_at_all(self):
        saved = self.core.capture_observation("op-o-plain", "people", "Maya", "Maya moved to Oakland.",
                                              [self.note], self.rev())
        self.assertNotIn("entities", saved["result"])
        self.assertIn("Maya moved to Oakland.",
                      [m.get("text") for m in self.core.get_context("Maya Oakland")["matches"]])

    def test_unrelated_names_are_not_blocked(self):
        self.entity("op-e-a", "Alex Rivera")
        self.entity("op-e-b", "Sam Okafor")
        self.assertEqual(self.core.resolve_entity("Sam")["status"], "one")


class LinkTests(Base):
    def test_observations_link_entities_and_relations(self):
        maya = self.entity("op-e-maya", "Maya", kind="person")["entity_id"]
        lily = self.entity("op-e-lily", "Lily", kind="person")["entity_id"]
        self.core.capture_observation("op-o-1", "people", "Lily", "Lily started kindergarten.", [self.note],
                                      self.rev(), entities=[lily, maya],
                                      relations=[{"from": lily, "type": "daughter of", "to": maya}])
        self.core.capture_observation("op-o-2", "people", "Lily", "Lily's birthday is March 3.", [self.note],
                                      self.rev(), entities=[lily])
        view = next(m for m in self.core.get_context("Maya daughter birthday")["matches"] if m.get("kind") == "entity")
        self.assertEqual(view["entity_id"], maya)
        related = {r["entity_id"]: r for r in view["related"]}
        self.assertEqual(related[lily]["type"], "daughter of")
        self.assertEqual(related[lily]["direction"], "incoming")
        self.assertIn("Lily's birthday is March 3.", [f["text"] for f in related[lily]["facts"]])

    def test_unknown_entity_or_bad_relation_is_refused(self):
        maya = self.entity("op-e-maya", "Maya")["entity_id"]
        with self.assertRaisesRegex(ValueError, "Unknown entity"):
            self.core.capture_observation("op-o-x", "people", "Maya", "x", [self.note], self.rev(),
                                          entities=["ent-0000000000000000"])
        with self.assertRaisesRegex(ValueError, "relation"):
            self.core.capture_observation("op-o-y", "people", "Maya", "x", [self.note], self.rev(),
                                          entities=[maya], relations=[{"from": maya, "to": maya}])

    def test_a_name_in_place_of_a_handle_is_explained(self):
        maya = self.entity("op-e-maya", "Maya", kind="person")["entity_id"]
        with self.assertRaisesRegex(ValueError, f"'Maya' is a name, not an entity handle.*{maya}"):
            self.core.capture_observation("op-o-n", "people", "Maya", "x", [self.note], self.rev(),
                                          entities=[maya], relations=[{"from": "Maya", "type": "friend of", "to": maya}])
        with self.assertRaisesRegex(ValueError, "'neighbour' is not an entity handle.*ent-.*capture_entity"):
            self.core.capture_observation("op-o-m", "people", "Maya", "x", [self.note], self.rev(),
                                          entities=[maya], relations=[{"from": maya, "type": "friend of", "to": "neighbour"}])
        with self.assertRaisesRegex(ValueError, "Unknown entity ent-0000000000000000"):
            self.core.capture_observation("op-o-k", "people", "Maya", "x", [self.note], self.rev(),
                                          entities=["ent-0000000000000000"])

    def test_tools_are_exposed_with_guidance(self):
        self.assertIn("if you can", gateway.DESCRIPTIONS["resolve_entity"].lower())
        self.assertNotIn("refused", gateway.DESCRIPTIONS["capture_entity"].lower())
        self.assertIn("resolve_entity", gateway.DESCRIPTIONS)
        self.assertIn("capture_entity", gateway.DESCRIPTIONS)
        self.assertIn("resolve_entity", Core(self.root).discover()["capabilities"])
        self.assertNotIn("capture_entity", Core(self.root).discover()["capabilities"])


if __name__ == "__main__":
    unittest.main()
